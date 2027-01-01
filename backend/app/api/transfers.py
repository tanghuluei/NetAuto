import json
import os
import shutil
import uuid

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.api.serializers import transfer_job_dict
from app.core.db import get_db
from app.core.deps import get_or_404, require_admin
from app.core.system_log import write_system_log
from app.models import TransferJob, TransferTarget, User
from app.schemas import TransferIn
from app.services.concurrency import clamp_task_concurrency
from app.services.task_runner import dispatch_transfer
from app.services.transfer_service import (
    create_transfer_job,
    transfer_root,
    update_transfer_job,
)

# 传输作业仅管理员可访问；所有管理员共享全部作业与目标文件下载权限，created_by 仅用于审计记录
from app.core.pagination import paginate
router = APIRouter(prefix="/transfers", tags=["配置管理-文件传输"])

PROTOCOLS = ("ftp", "scp", "sftp", "tftp")
DIRECTIONS = ("upload", "download")


def _parse_device_ids(raw: str) -> list[int]:
    """支持 JSON 数组或逗号分隔的设备 ID；浏览器上传时统一走表单。"""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [int(item) for item in parsed]
    except (ValueError, TypeError):
        pass
    result: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if part:
            result.append(int(part))
    return result


def _collect_upload_paths(files: list[UploadFile]) -> tuple[object, list[str]]:
    """把浏览器上传的临时文件写入 _incoming，返回临时目录与文件路径列表。"""
    incoming_dir = transfer_root() / "_incoming" / uuid.uuid4().hex
    incoming_dir.mkdir(parents=True, exist_ok=True)
    used_names: set[str] = set()
    upload_paths: list[str] = []
    for upload in files:
        original = os.path.basename(upload.filename or "")
        if not original:
            continue
        stem, ext = os.path.splitext(original)
        candidate = original
        index = 2
        while candidate in used_names:
            candidate = f"{stem} ({index}){ext}"
            index += 1
        used_names.add(candidate)
        destination = incoming_dir / candidate
        with destination.open("wb") as handle:
            shutil.copyfileobj(upload.file, handle)
        upload_paths.append(str(destination))
    if not upload_paths:
        shutil.rmtree(incoming_dir, ignore_errors=True)
        return None, []
    return incoming_dir, upload_paths


@router.get("")
def list_transfers(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    status: str = "",
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(TransferJob)
    if q:
        term = f"%{q}%"
        query = query.filter(
            TransferJob.name.ilike(term)
            | TransferJob.remote_path.ilike(term)
            | TransferJob.created_by.ilike(term)
        )
    if status:
        query = query.filter(TransferJob.status == status)
    total = query.count()
    items = paginate(query.order_by(TransferJob.created_at.desc(), TransferJob.id.desc()), page, page_size).all()
    return {"items": [transfer_job_dict(j) for j in items], "total": total}


@router.post("")
def create_transfer(
    request: Request,
    name: str = Form(""),
    protocol: str = Form("sftp"),
    direction: str = Form("upload"),
    device_ids: str = Form(""),
    remote_path: str = Form(""),
    port: str = Form(""),
    concurrency: int = Form(5),
    username: str = Form(""),
    password: str = Form(""),
    files: list[UploadFile] | None = File(default=None),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    files = files or []
    if protocol not in PROTOCOLS:
        raise HTTPException(status_code=400, detail="不支持的传输协议")
    if direction not in DIRECTIONS:
        raise HTTPException(status_code=400, detail="不支持的传输方向")

    try:
        ids = _parse_device_ids(device_ids)
        port_value = int(port) if str(port).strip() else None
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="设备或端口参数格式错误") from None

    incoming_dir = None
    upload_paths: list[str] = []
    if direction == "upload":
        if not files:
            raise HTTPException(status_code=400, detail="请选择要上传的文件")
        # 浏览器上传的文件先落入临时目录，创建作业后由服务移动到作业目录
        incoming_dir, upload_paths = _collect_upload_paths(files)
        if not upload_paths:
            raise HTTPException(status_code=400, detail="上传文件为空")

    payload = TransferIn(
        name=name,
        protocol=protocol,
        direction=direction,
        device_ids=ids,
        remote_path=remote_path,
        port=port_value,
        concurrency=clamp_task_concurrency(concurrency, default=5),
        username=username,
        password=password,
    )
    try:
        job = create_transfer_job(
            db, payload, user.username, upload_paths=upload_paths
        )
    except ValueError as exc:
        if incoming_dir is not None:
            shutil.rmtree(incoming_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        # 服务成功时文件已移动到作业目录，这里只清理空的临时目录
        if incoming_dir is not None:
            shutil.rmtree(incoming_dir, ignore_errors=True)

    write_system_log(
        user,
        "transfer.create",
        "transfer",
        {
            "protocol": job.protocol,
            "direction": job.direction,
            "remote_path": job.remote_path,
            "devices": len(payload.device_ids),
            "files": len(upload_paths),
        },
        request,
    )
    dispatch_transfer(job.id)
    return transfer_job_dict(job, with_targets=True)


@router.get("/{job_id}")
def get_transfer(
    job_id: int,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    job = get_or_404(db, TransferJob, job_id, "传输记录不存在")
    return transfer_job_dict(job, with_targets=True)


@router.put("/{job_id}")
def update_transfer(
    job_id: int,
    request: Request,
    name: str = Form(""),
    protocol: str = Form("sftp"),
    direction: str = Form("upload"),
    device_ids: str = Form(""),
    remote_path: str = Form(""),
    port: str = Form(""),
    concurrency: int = Form(5),
    username: str = Form(""),
    password: str = Form(""),
    files: list[UploadFile] | None = File(default=None),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """编辑传输作业并重新执行；上传作业未重新选择文件时沿用原文件。"""
    job = get_or_404(db, TransferJob, job_id, "传输记录不存在")
    if job.status in ("pending", "running"):
        raise HTTPException(
            status_code=400,
            detail="任务正在执行中，不允许编辑；请等待执行结束。",
        )
    if protocol not in PROTOCOLS:
        raise HTTPException(status_code=400, detail="不支持的传输协议")
    if direction not in DIRECTIONS:
        raise HTTPException(status_code=400, detail="不支持的传输方向")
    try:
        ids = _parse_device_ids(device_ids)
        port_value = int(port) if str(port).strip() else None
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="设备或端口参数格式错误") from None

    files = files or []
    incoming_dir = None
    upload_paths: list[str] = []
    if direction == "upload" and files:
        incoming_dir, upload_paths = _collect_upload_paths(files)
        if not upload_paths:
            raise HTTPException(status_code=400, detail="上传文件为空")

    payload = TransferIn(
        name=name,
        protocol=protocol,
        direction=direction,
        device_ids=ids,
        remote_path=remote_path,
        port=port_value,
        concurrency=clamp_task_concurrency(concurrency, default=5),
        username=username,
        password=password,
    )
    try:
        job = update_transfer_job(
            db, job, payload, user.username, upload_paths=upload_paths or None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        if incoming_dir is not None:
            shutil.rmtree(incoming_dir, ignore_errors=True)

    write_system_log(
        user,
        "transfer.edit",
        "transfer",
        {
            "protocol": job.protocol,
            "direction": job.direction,
            "remote_path": job.remote_path,
            "devices": len(payload.device_ids),
            "files": len(upload_paths),
        },
        request,
    )
    dispatch_transfer(job.id)
    return transfer_job_dict(job, with_targets=True)


@router.delete("/{job_id}")
def delete_transfer(
    job_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    job = get_or_404(db, TransferJob, job_id, "传输记录不存在")
    if job.status in ("pending", "running"):
        raise HTTPException(status_code=400, detail="正在传输中的记录暂不能删除")
    name = job.name
    root = transfer_root() / str(job.id)
    db.delete(job)
    db.commit()
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    write_system_log(user, "transfer.delete", "transfer", {"name": name}, request)
    return {"message": "已删除传输记录"}


@router.get("/{job_id}/targets/{target_id}/download")
def download_target_file(
    job_id: int,
    target_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """前端自动下载下载方向的目标文件；仅允许读取传输根目录内的文件。"""
    job = get_or_404(db, TransferJob, job_id, "传输记录不存在")
    target = db.get(TransferTarget, target_id)
    if target is None or target.job_id != job.id:
        raise HTTPException(status_code=404, detail="传输记录不存在")
    path = target.local_path or ""
    if not path or not os.path.isfile(path):
        raise HTTPException(
            status_code=404, detail="本地文件不存在，可能尚未下载完成或已超期自动清理"
        )
    # 防目录穿越：local_path 由服务端生成，这里再校验必须位于传输根目录内
    root = os.path.realpath(str(transfer_root()))
    resolved = os.path.realpath(path)
    try:
        within_root = os.path.commonpath([root, resolved]) == root
    except ValueError:
        within_root = False
    if not within_root:
        raise HTTPException(status_code=404, detail="本地文件不存在")
    write_system_log(
        user,
        "transfer.download",
        "transfer_target",
        {"job_id": job_id, "file": target.file_name},
        request,
    )
    return FileResponse(path, filename=target.file_name or os.path.basename(path))

