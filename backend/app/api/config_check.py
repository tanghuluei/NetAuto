"""配置检查：检查规则的增删改查，以及按规则对一批设备执行检查。"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import or_
from sqlalchemy.orm import Session, selectinload

from app.api.serializers import config_check_rule_dict, config_check_run_dict
from app.core.db import get_db
from app.core.deps import get_current_user, get_or_404, require_admin
from app.core.system_log import write_system_log
from app.models import (
    ConfigCheckBranch,
    ConfigCheckItem,
    ConfigCheckResult,
    ConfigCheckRule,
    ConfigCheckRun,
    ConfigCheckStep,
    Device,
    User,
)
from app.schemas import ConfigCheckRuleIn, ConfigCheckRuleUpdate, ConfigCheckRunIn
from app.services.concurrency import clamp_task_concurrency
from app.services.config_check_service import (
    create_config_check_run,
    legacy_block_branch,
    normalize_block_check,
    normalize_branches,
    normalize_steps,
    rule_branches,
    rule_steps,
)
from app.services.task_runner import dispatch_config_check

router = APIRouter(prefix="/config-check", tags=["配置管理-配置检查"])


def _get_rule(db: Session, rule_id: int) -> ConfigCheckRule:
    return get_or_404(db, ConfigCheckRule, rule_id, "检查规则不存在")


def _ensure_name_unique(db: Session, name: str, exclude_id: int | None = None) -> None:
    query = db.query(ConfigCheckRule).filter(ConfigCheckRule.name == name)
    if exclude_id is not None:
        query = query.filter(ConfigCheckRule.id != exclude_id)
    if query.first() is not None:
        raise HTTPException(status_code=409, detail="检查规则名称已存在")


def _apply_rule_checks(
    db: Session,
    rule: ConfigCheckRule,
    steps: list[dict],
    branches: list[dict],
) -> None:
    """整体替换规则的整份配置步骤与配置块分支；先清空旧数据再按前端顺序写入。"""
    # 先删步骤再删分支，避免旧步骤仍关联到即将删除的分支
    db.query(ConfigCheckStep).filter(ConfigCheckStep.rule_id == rule.id).delete(
        synchronize_session=False
    )
    db.query(ConfigCheckBranch).filter(ConfigCheckBranch.rule_id == rule.id).delete(
        synchronize_session=False
    )
    db.flush()
    db.expire(rule, ["steps", "branches"])

    step_no = 0
    for step in steps:
        step_no += 1
        step_row = ConfigCheckStep(
            rule_id=rule.id,
            step_no=step_no,
            relation=step["relation"],
            expression=step.get("expression", ""),
            remark=step["remark"],
        )
        db.add(step_row)
        db.flush()
        for order, item in enumerate(step["items"]):
            db.add(
                ConfigCheckItem(
                    step_id=step_row.id,
                    content=item["content"],
                    mode=item["mode"],
                    sort_order=order,
                )
            )

    # 配置块检查：分支直接包含检查项，复用单条内部步骤承载组合表达式与检查项
    for branch_index, branch in enumerate(branches):
        branch_row = ConfigCheckBranch(
            rule_id=rule.id,
            sort_order=branch_index,
            condition_content=branch["condition_content"],
            condition_mode=branch["condition_mode"],
            remark=branch["remark"],
        )
        db.add(branch_row)
        db.flush()
        step_no += 1
        step_row = ConfigCheckStep(
            rule_id=rule.id,
            branch_id=branch_row.id,
            step_no=step_no,
            relation="and",
            expression=branch.get("expression", ""),
            remark="",
        )
        db.add(step_row)
        db.flush()
        for order, item in enumerate(branch["items"]):
            db.add(
                ConfigCheckItem(
                    step_id=step_row.id,
                    content=item["content"],
                    mode=item["mode"],
                    sort_order=order,
                )
            )


def _validate_rule_checks(
    block: dict[str, str], has_steps: bool, has_branches: bool
) -> None:
    """校验统一规则两部分配置的一致性：至少配置一部分，块条件与分支需成对出现。"""
    has_block_start = bool(block["block_start_content"].strip())
    if has_branches and not has_block_start:
        raise ValueError("配置了配置块分支时必须填写配置块起始条件")
    if has_block_start and not has_branches:
        raise ValueError("配置了配置块起始条件时请至少配置一个分支判断")
    if not has_steps and not has_branches:
        raise ValueError("请至少配置整份配置步骤或配置块分支")


def _existing_branches(rule: ConfigCheckRule) -> list[dict]:
    """把已有分支转回持久化结构，供只更新整份配置步骤时保留原分支。"""
    branches: list[dict] = []
    for branch in rule_branches(rule):
        branches.append(
            {
                "condition_content": branch["condition"]["content"],
                "condition_mode": branch["condition"]["mode"],
                "remark": branch["remark"],
                "expression": branch["expression"],
                "items": [
                    {"content": item["content"], "mode": item["mode"]}
                    for item in branch["items"]
                ],
            }
        )
    return branches


def _resolve_create_checks(payload: ConfigCheckRuleIn) -> tuple[list[dict], list[dict]]:
    """按规则类型解析新建请求的整份配置步骤 / 配置块分支（兼容旧客户端）。"""
    if payload.check_type == "block":
        if payload.branches:
            return [], normalize_branches(payload.branches)
        if not payload.steps:
            raise ValueError("请至少配置一个配置块分支判断")
        # 旧客户端按原逻辑提交规则级步骤：包装成默认分支，判断条件 .* 命中所有块
        return [], [legacy_block_branch(normalize_steps(payload.steps))]
    if payload.check_type == "text":
        return normalize_steps(payload.steps), []
    steps = normalize_steps(payload.steps) if payload.steps else []
    branches = normalize_branches(payload.branches) if payload.branches else []
    if not steps and not branches:
        raise ValueError("请至少配置整份配置步骤或配置块分支")
    return steps, branches


def _resolve_update_checks(
    rule: ConfigCheckRule, payload: ConfigCheckRuleUpdate
) -> tuple[list[dict], list[dict]] | None:
    """解析更新请求的检查内容；未提交检查内容时返回 None 表示不改动。

    统一规则只提交步骤或分支其中一部分时，另一部分沿用规则现有配置。
    """
    new_type = (
        payload.check_type
        if payload.check_type is not None
        else (rule.check_type or "unified")
    )
    checks_provided = payload.steps is not None or payload.branches is not None
    if not checks_provided:
        if new_type in ("text", "block") and new_type != (rule.check_type or "unified"):
            raise ValueError("切换检查类型时请同时提交对应的检查步骤或分支判断")
        return None
    if new_type == "block":
        if payload.branches:
            return [], normalize_branches(payload.branches)
        if payload.steps:
            # 兼容旧客户端：把规则级步骤包装成默认分支
            return [], [legacy_block_branch(normalize_steps(payload.steps))]
        raise ValueError("请至少配置一个配置块分支判断")
    if new_type == "text":
        return normalize_steps(payload.steps or []), []
    if payload.steps is not None:
        steps = normalize_steps(payload.steps) if payload.steps else []
    else:
        steps = rule_steps(rule)
    if payload.branches is not None:
        branches = normalize_branches(payload.branches) if payload.branches else []
    else:
        branches = _existing_branches(rule)
    if not steps and not branches:
        raise ValueError("请至少配置整份配置步骤或配置块分支")
    return steps, branches


@router.get("/rules")
def list_rules(_: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # 预加载步骤、分支与检查项，避免规则增多后列表逐条查询产生 N+1
    items = (
        db.query(ConfigCheckRule)
        .options(
            selectinload(ConfigCheckRule.steps).selectinload(ConfigCheckStep.items),
            selectinload(ConfigCheckRule.branches)
            .selectinload(ConfigCheckBranch.steps)
            .selectinload(ConfigCheckStep.items),
        )
        .order_by(ConfigCheckRule.id.desc())
        .all()
    )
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
        block = normalize_block_check(
            payload.check_type,
            payload.block_start_content,
            payload.block_start_mode,
            payload.block_end_content,
            payload.block_end_mode,
        )
        steps, branches = _resolve_create_checks(payload)
        _validate_rule_checks(block, bool(steps), bool(branches))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rule = ConfigCheckRule(
        name=name,
        created_by=user.username,
        **block,
    )
    db.add(rule)
    db.flush()
    _apply_rule_checks(db, rule, steps, branches)
    db.commit()
    db.refresh(rule)
    item_count = sum(len(step["items"]) for step in steps) + sum(
        len(branch["items"]) for branch in branches
    )
    write_system_log(
        user,
        "config_check.rule_create",
        "config_check_rule",
        {
            "name": rule.name,
            "check_type": rule.check_type,
            "branches": len(branches),
            "steps": len(steps),
            "items": item_count,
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
    # 部分更新：未传入的块相关字段沿用当前规则的值再统一校验
    block_fields_provided = any(
        value is not None
        for value in (
            payload.check_type,
            payload.block_start_content,
            payload.block_start_mode,
            payload.block_end_content,
            payload.block_end_mode,
        )
    )
    block: dict[str, str] | None = None
    checks: tuple[list[dict], list[dict]] | None = None
    try:
        if block_fields_provided:
            block = normalize_block_check(
                payload.check_type
                if payload.check_type is not None
                else (rule.check_type or "unified"),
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
        checks = _resolve_update_checks(rule, payload)
        if block is not None or checks is not None:
            final_block = block or {
                "block_start_content": rule.block_start_content or "",
            }
            if checks is not None:
                final_has_steps = bool(checks[0])
                final_has_branches = bool(checks[1])
            else:
                final_has_steps = any(
                    getattr(step, "branch_id", None) is None
                    for step in rule.steps or []
                )
                final_has_branches = bool(rule.branches)
            _validate_rule_checks(
                final_block, final_has_steps, final_has_branches
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if block is not None:
        rule.check_type = block["check_type"]
        rule.block_start_content = block["block_start_content"]
        rule.block_start_mode = block["block_start_mode"]
        rule.block_end_content = block["block_end_content"]
        rule.block_end_mode = block["block_end_mode"]
    if checks is not None:
        steps, branches = checks
        _apply_rule_checks(db, rule, steps, branches)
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


def _validate_run_payload(
    db: Session, payload: ConfigCheckRunIn
) -> tuple[ConfigCheckRule, list[int], list[Device]]:
    """校验检查规则可执行与目标设备存在，创建 / 编辑重新执行共用。"""
    rule = _get_rule(db, payload.rule_id)
    has_steps = any(step.branch_id is None for step in rule.steps or [])
    has_branches = bool(rule.branches)
    has_block_start = bool((rule.block_start_content or "").strip())
    if has_branches and not has_block_start:
        raise HTTPException(
            status_code=400, detail="配置块检查规则未配置起始条件，无法执行"
        )
    if has_block_start and not has_branches:
        raise HTTPException(
            status_code=400, detail="配置块检查规则未配置分支判断，无法执行"
        )
    if not has_steps and not has_branches:
        raise HTTPException(
            status_code=400, detail="检查规则未配置检查步骤或配置块分支，无法执行"
        )
    device_ids = list(dict.fromkeys(payload.device_ids or []))
    if not device_ids:
        raise HTTPException(status_code=400, detail="请选择至少一台目标设备")
    devices = (
        db.query(Device).filter(Device.id.in_(device_ids)).order_by(Device.id).all()
    )
    existing = {device.id for device in devices}
    missing = [device_id for device_id in device_ids if device_id not in existing]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"以下设备不存在或已被删除: {', '.join(str(i) for i in missing)}",
        )
    return rule, device_ids, devices


@router.post("/runs")
def create_run(
    payload: ConfigCheckRunIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    rule, device_ids, _ = _validate_run_payload(db, payload)
    run = create_config_check_run(
        db,
        rule,
        device_ids,
        payload.source,
        user.username,
        max_concurrency=payload.max_concurrency,
    )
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


@router.put("/runs/{run_id}")
def update_run(
    run_id: int,
    payload: ConfigCheckRunIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """编辑检查记录并重新执行：覆盖规则、设备与来源后重置结果重新派发。"""
    run = get_or_404(db, ConfigCheckRun, run_id, "检查记录不存在")
    if run.status in ("pending", "running"):
        raise HTTPException(
            status_code=400, detail="任务正在执行中，不允许编辑；请等待执行结束。"
        )
    rule, device_ids, devices = _validate_run_payload(db, payload)
    db.query(ConfigCheckResult).filter(ConfigCheckResult.run_id == run.id).delete(
        synchronize_session=False
    )
    db.flush()
    db.expire(run, ["results"])
    run.rule_id = rule.id
    run.rule_name = rule.name
    run.device_ids = device_ids
    run.source = payload.source
    run.max_concurrency = clamp_task_concurrency(payload.max_concurrency)
    run.status = "pending"
    run.total = len(devices)
    run.passed = 0
    run.failed = 0
    run.message = ""
    run.started_at = None
    run.finished_at = None
    run.heartbeat_at = None
    for device in devices:
        db.add(
            ConfigCheckResult(
                run_id=run.id,
                device_id=device.id,
                device_name=device.name,
                status="pending",
            )
        )
    db.commit()
    db.refresh(run)
    write_system_log(
        user,
        "config_check.run_edit",
        "config_check_run",
        {"rule": rule.name, "devices": len(device_ids), "source": payload.source},
        request,
    )
    dispatch_config_check(run.id)
    return config_check_run_dict(run, with_results=True)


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
