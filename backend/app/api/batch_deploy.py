from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.api.serializers import batch_deploy_dict
from app.core.db import get_db
from app.core.deps import get_current_user, get_or_404, require_operator
from app.core.guard import scan_dangerous
from app.core.log_setup import read_log
from app.core.system_log import write_system_log
from app.models import (
    BatchDeployTarget,
    BatchDeployTask,
    ConfigTemplate,
    TemplateVersion,
    User,
)
from app.schemas import BatchDeployIn, ConfigCheckIn, RenderIn
from app.services.batch_deploy_service import (
    cancel_task,
    create_batch_deploy,
    resolve_devices,
    retry_failed,
)
from app.services.settings_service import get_runtime_settings
from app.services.task_runner import dispatch_batch_deploy
from app.services.template_service import TemplateRenderError, render_template

router = APIRouter(prefix="/batch-deploy", tags=["网络自动化-批量下发"])


def _get_task(db: Session, task_id: int) -> BatchDeployTask:
    return get_or_404(db, BatchDeployTask, task_id, "下发记录不存在")


@router.post("/preview")
def preview(
    payload: RenderIn,
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not payload.version_id:
        raise HTTPException(status_code=400, detail="请选择模板版本")
    version = db.get(TemplateVersion, payload.version_id)
    if version is None:
        raise HTTPException(status_code=404, detail="模板版本不存在")
    try:
        rendered = render_template(
            version.body, payload.variables, version.variables_schema
        )
    except TemplateRenderError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"rendered": rendered}


@router.post("/check")
def check_batch_deploy(
    payload: ConfigCheckIn,
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    runtime = get_runtime_settings(db)
    raw_config = (payload.raw_config or "").strip()
    rendered = raw_config
    if not raw_config:
        if payload.template_id:
            template = db.get(ConfigTemplate, payload.template_id)
            if template is None:
                raise HTTPException(status_code=404, detail="配置模板不存在")
            rendered = (template.generated_config or "").strip()
            if not rendered:
                raise HTTPException(
                    status_code=400,
                    detail="该模板尚未生成配置，请先到配置生成页面生成配置",
                )
        elif payload.version_id:
            version = db.get(TemplateVersion, payload.version_id)
            if version is None:
                raise HTTPException(status_code=404, detail="模板版本不存在")
            try:
                rendered = render_template(version.body, payload.variables, None)
            except TemplateRenderError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        else:
            raise HTTPException(status_code=400, detail="请选择模板或填写原始配置")
    if not runtime.danger_check_enabled:
        return {"enabled": False, "rendered": rendered, "findings": []}
    return {
        "enabled": True,
        "rendered": rendered,
        "findings": scan_dangerous(rendered),
    }


@router.post("")
def create_batch_deploy_api(
    payload: BatchDeployIn,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    try:
        task = create_batch_deploy(db, payload, user.username)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        user,
        "batch_deploy.create",
        "batch_deploy",
        task.id,
        {"name": task.name, "total": task.total},
        request,
    )
    # 创建即执行，不再有「等待开始」中间态
    dispatch_batch_deploy(task.id)
    db.refresh(task)
    return batch_deploy_dict(task, with_targets=True)


@router.get("")
def list_batch_deploy(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    status: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(BatchDeployTask)
    if status:
        query = query.filter(BatchDeployTask.status == status)
    total = query.count()
    items = (
        query.order_by(BatchDeployTask.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [batch_deploy_dict(t) for t in items], "total": total}


@router.get("/{task_id}")
def get_batch_deploy(
    task_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return batch_deploy_dict(_get_task(db, task_id), with_targets=True)


@router.get("/{task_id}/targets/{target_id}/log")
def download_target_log(
    task_id: int,
    target_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _get_task(db, task_id)
    target = db.get(BatchDeployTarget, target_id)
    if target is None or target.task_id != task.id:
        raise HTTPException(status_code=404, detail="目标设备执行记录不存在")
    content = read_log(getattr(target, "log_path", "") or "") or target.log or ""
    filename = f"batch_deploy_{task.id}_target_{target.id}.log"
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.put("/{task_id}")
def update_batch_deploy(
    task_id: int,
    payload: BatchDeployIn,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    task = _get_task(db, task_id)
    if task.status in ("running", "queued"):
        raise HTTPException(
            status_code=400,
            detail="任务正在执行中，不允许编辑；请等待执行结束或先取消任务。",
        )
    raw_config = (payload.raw_config or "").strip()
    if raw_config:
        task.mode = "raw"
        task.raw_config = raw_config
        task.variables = {}
        task.template_version_id = None
    elif getattr(payload, "template_id", None):
        template = db.get(ConfigTemplate, payload.template_id)
        if template is None:
            raise HTTPException(status_code=404, detail="配置模板不存在")
        generated = (template.generated_config or "").strip()
        if not generated:
            raise HTTPException(
                status_code=400,
                detail="该模板尚未生成配置，请先到配置生成页面生成配置",
            )
        version = template.versions[0] if template.versions else None
        if version is None:
            raise HTTPException(status_code=400, detail="模板还没有内容，请先到配置生成维护")
        task.mode = "template"
        task.raw_config = generated
        task.variables = {}
        task.template_version_id = version.id
    elif payload.version_id:
        version = db.get(TemplateVersion, payload.version_id)
        if version is None:
            raise HTTPException(status_code=404, detail="模板版本不存在")
        task.mode = "template"
        task.raw_config = ""
        task.variables = payload.variables or {}
        task.template_version_id = version.id
    else:
        raise HTTPException(status_code=400, detail="请选择配置模板，或填写原始配置内容")
    task.name = payload.name
    task.max_concurrency = payload.max_concurrency
    task.stop_on_error = payload.stop_on_error
    try:
        devices = resolve_devices(db, payload.device_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.query(BatchDeployTarget).filter(
        BatchDeployTarget.task_id == task.id
    ).delete(synchronize_session=False)
    for device in devices:
        db.add(
            BatchDeployTarget(
                task_id=task.id,
                device_id=device.id,
                device_name=device.name,
                status="pending",
            )
        )
    task.total = len(devices)
    task.succeeded = 0
    task.failed = 0
    task.skipped = 0
    task.status = "pending"
    task.started_at = None
    task.finished_at = None
    task.message = ""
    db.commit()
    db.refresh(task)
    write_system_log(
        user, "batch_deploy.edit", "batch_deploy", task_id, {"name": task.name}, request
    )
    # 编辑后直接重新执行
    dispatch_batch_deploy(task.id)
    return batch_deploy_dict(task, with_targets=True)


@router.post("/{task_id}/cancel")
def cancel_batch_deploy(
    task_id: int,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    task = _get_task(db, task_id)
    task = cancel_task(db, task)
    write_system_log(user, "batch_deploy.cancel", "batch_deploy", task_id, {}, request)
    return batch_deploy_dict(task, with_targets=True)


@router.post("/{task_id}/retry")
def retry_batch_deploy(
    task_id: int,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    task = _get_task(db, task_id)
    try:
        task = retry_failed(db, task)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    dispatch_batch_deploy(task.id)
    write_system_log(user, "batch_deploy.retry", "batch_deploy", task_id, {}, request)
    return batch_deploy_dict(task)
