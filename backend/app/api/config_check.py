"""配置检查：检查规则的增删改查，以及按规则对一批设备执行检查。"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.api.serializers import config_check_rule_dict, config_check_run_dict
from app.core.db import get_db
from app.core.deps import get_current_user, get_or_404, require_admin
from app.core.system_log import write_system_log
from app.models import (
    ConfigCheckItem,
    ConfigCheckRule,
    ConfigCheckRun,
    ConfigCheckStep,
    Device,
    User,
)
from app.schemas import ConfigCheckRuleIn, ConfigCheckRuleUpdate, ConfigCheckRunIn
from app.services.config_check_service import (
    create_config_check_run,
    normalize_block_check,
    normalize_steps,
)
from app.services.task_runner import dispatch_config_check

router = APIRouter(prefix="/config-check", tags=["网络自动化-配置检查"])


def _get_rule(db: Session, rule_id: int) -> ConfigCheckRule:
    return get_or_404(db, ConfigCheckRule, rule_id, "检查规则不存在")


def _ensure_name_unique(db: Session, name: str, exclude_id: int | None = None) -> None:
    query = db.query(ConfigCheckRule).filter(ConfigCheckRule.name == name)
    if exclude_id is not None:
        query = query.filter(ConfigCheckRule.id != exclude_id)
    if query.first() is not None:
        raise HTTPException(status_code=409, detail="检查规则名称已存在")


def _apply_steps(db: Session, rule: ConfigCheckRule, steps: list[dict]) -> None:
    """整体替换规则的步骤；先清空旧步骤再写入，保持前端顺序。"""
    rule.steps.clear()
    db.flush()
    for step_index, step in enumerate(steps, start=1):
        step_row = ConfigCheckStep(
            rule_id=rule.id,
            step_no=step_index,
            relation=step["relation"],
            expression=step.get("expression", ""),
            remark=step["remark"],
        )
        rule.steps.append(step_row)
        for order, item in enumerate(step["items"]):
            step_row.items.append(
                ConfigCheckItem(content=item["content"], mode=item["mode"], sort_order=order)
            )


@router.get("/rules")
def list_rules(_: User = Depends(get_current_user), db: Session = Depends(get_db)):
    items = db.query(ConfigCheckRule).order_by(ConfigCheckRule.id.desc()).all()
    return {"items": [config_check_rule_dict(rule) for rule in items], "total": len(items)}


@router.get("/rules/{rule_id}")
def get_rule(
    rule_id: int, _: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    return config_check_rule_dict(_get_rule(db, rule_id))


@router.post("/rules")
def create_rule(
    payload: ConfigCheckRuleIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="规则名称不能为空")
    _ensure_name_unique(db, name)
    try:
        steps = normalize_steps(payload.steps)
        block = normalize_block_check(
            payload.check_type,
            payload.block_start_content,
            payload.block_start_mode,
            payload.block_end_content,
            payload.block_end_mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rule = ConfigCheckRule(
        name=name,
        description=payload.description or "",
        created_by=user.username,
        **block,
    )
    db.add(rule)
    db.flush()
    _apply_steps(db, rule, steps)
    db.commit()
    db.refresh(rule)
    write_system_log(
        user,
        "config_check.rule_create",
        "config_check_rule",
        {
            "name": rule.name,
            "check_type": rule.check_type,
            "steps": len(steps),
            "items": sum(len(s["items"]) for s in steps),
        },
        request,
    )
    return config_check_rule_dict(rule)


@router.put("/rules/{rule_id}")
def update_rule(
    rule_id: int,
    payload: ConfigCheckRuleUpdate,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    rule = _get_rule(db, rule_id)
    if payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="规则名称不能为空")
        _ensure_name_unique(db, name, exclude_id=rule.id)
        rule.name = name
    if payload.description is not None:
        rule.description = payload.description
    # 部分更新：未传入的块相关字段沿用当前规则的值再统一校验
    if any(
        value is not None
        for value in (
            payload.check_type,
            payload.block_start_content,
            payload.block_start_mode,
            payload.block_end_content,
            payload.block_end_mode,
        )
    ):
        try:
            block = normalize_block_check(
                payload.check_type
                if payload.check_type is not None
                else (rule.check_type or "text"),
                payload.block_start_content
                if payload.block_start_content is not None
                else (rule.block_start_content or ""),
                payload.block_start_mode
                if payload.block_start_mode is not None
                else (rule.block_start_mode or "regex"),
                payload.block_end_content
                if payload.block_end_content is not None
                else (rule.block_end_content or ""),
                payload.block_end_mode
                if payload.block_end_mode is not None
                else (rule.block_end_mode or "regex"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rule.check_type = block["check_type"]
        rule.block_start_content = block["block_start_content"]
        rule.block_start_mode = block["block_start_mode"]
        rule.block_end_content = block["block_end_content"]
        rule.block_end_mode = block["block_end_mode"]
    if payload.steps is not None:
        try:
            steps = normalize_steps(payload.steps)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _apply_steps(db, rule, steps)
    db.commit()
    db.refresh(rule)
    write_system_log(
        user, "config_check.rule_update", "config_check_rule", {"name": rule.name}, request
    )
    return config_check_rule_dict(rule)


@router.delete("/rules/{rule_id}")
def delete_rule(
    rule_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    rule = _get_rule(db, rule_id)
    name = rule.name
    db.delete(rule)
    db.commit()
    write_system_log(
        user, "config_check.rule_delete", "config_check_rule", {"name": name}, request
    )
    return {"message": "已删除检查规则"}


@router.post("/runs")
def create_run(
    payload: ConfigCheckRunIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    rule = _get_rule(db, payload.rule_id)
    if not rule.steps:
        raise HTTPException(status_code=400, detail="检查规则未配置检查步骤，无法执行")
    if (rule.check_type or "text") == "block" and not (rule.block_start_content or "").strip():
        raise HTTPException(status_code=400, detail="配置块检查规则未配置起始条件，无法执行")
    device_ids = list(dict.fromkeys(payload.device_ids or []))
    if not device_ids:
        raise HTTPException(status_code=400, detail="请选择至少一台目标设备")
    existing = {row[0] for row in db.query(Device.id).filter(Device.id.in_(device_ids)).all()}
    missing = [device_id for device_id in device_ids if device_id not in existing]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"以下设备不存在或已被删除: {', '.join(str(i) for i in missing)}",
        )

    run = create_config_check_run(db, rule, device_ids, payload.source, user.username)
    dispatch = dispatch_config_check(run.id)
    write_system_log(
        user,
        "config_check.run",
        "config_check_run",
        {"rule": rule.name, "devices": len(device_ids), "source": payload.source},
        request,
    )
    data = config_check_run_dict(run)
    data["dispatch"] = dispatch
    return data


@router.get("/runs")
def list_runs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=500),
    status: str = Query(default=""),
    keyword: str = Query(default=""),
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(ConfigCheckRun)
    if status:
        query = query.filter(ConfigCheckRun.status == status)
    text = keyword.strip()
    if text:
        query = query.filter(
            or_(
                ConfigCheckRun.rule_name.like(f"%{text}%"),
                ConfigCheckRun.created_by.like(f"%{text}%"),
            )
        )
    total = query.count()
    items = (
        query.order_by(ConfigCheckRun.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "items": [config_check_run_dict(run) for run in items],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/runs/{run_id}")
def get_run(
    run_id: int, _: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    run = get_or_404(db, ConfigCheckRun, run_id, "检查记录不存在")
    return config_check_run_dict(run, with_results=True)


@router.delete("/runs/{run_id}")
def delete_run(
    run_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    run = get_or_404(db, ConfigCheckRun, run_id, "检查记录不存在")
    if run.status in ("pending", "running"):
        raise HTTPException(status_code=400, detail="检查正在执行中，暂不能删除")
    db.delete(run)
    db.commit()
    write_system_log(
        user, "config_check.run_delete", "config_check_run", {"rule": run.rule_name}, request
    )
    return {"message": "已删除检查记录"}
