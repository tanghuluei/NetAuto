from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session, selectinload

from app.api.serializers import scheduled_task_dict, scheduled_task_run_dict
from app.core.config import get_settings
from app.core.crypto import encrypt_value
from app.core.system_log import write_system_log
from app.core.db import get_db
from app.core.deps import require_admin
from app.models import (
    Collector,
    Device,
    ScheduledTask,
    ScheduledTaskDiscoverPolicy,
    ScheduledTaskRun,
    ScheduledTaskTarget,
    User,
)
from app.core.timeutil import next_cron_run
from app.models.base import utcnow
from app.schemas import DiscoverPolicyPreviewIn, ScheduledTaskIn
from app.services.concurrency import clamp_task_concurrency
from app.services.discovery_service import (
    normalize_discover_policies,
    preview_discover_policy_match,
    validate_discover_targets,
)
from app.services.scheduler_service import execute_scheduled_task
from app.services.task_history_cleanup import DEFAULT_HISTORY_RETENTION_DAYS

router = APIRouter(prefix="/scheduled-tasks", tags=["系统管理-定时任务"])


def _get_scheduled_task(db: Session, scheduled_task_id: int) -> ScheduledTask:
    scheduled_task = db.get(ScheduledTask, scheduled_task_id)
    if scheduled_task is None:
        raise HTTPException(status_code=404, detail="定时任务不存在")
    return scheduled_task


def _next_run(cron: str) -> datetime:
    try:
        return next_cron_run(cron)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=f"cron 表达式不合法: {exc}") from exc


def _validate_refs(db: Session, payload: ScheduledTaskIn) -> list[Device]:
    # 传输文件清理 / 历史任务记录清理 / 设备自动发现 / AD 域同步不面向已登记设备，无需目标设备与采集模板
    if payload.kind in (
        "transfer_cleanup",
        "history_cleanup",
        "discover",
        "ldap_sync",
    ):
        # 传输文件清理保留天数上限保持 365 天，历史任务记录清理允许最长 3650 天
        if payload.kind == "transfer_cleanup" and payload.retention_days > 365:
            raise HTTPException(
                status_code=400, detail="传输文件清理保留天数不能超过 365 天"
            )
        return []
    if payload.kind in ("collector", "inspect"):
        if not payload.collector_ids:
            raise HTTPException(status_code=400, detail="自动巡检必须至少选择一个采集模板")
        collectors = (
            db.query(Collector)
            .filter(Collector.id.in_(payload.collector_ids))
            .all()
        )
        if len(collectors) != len(set(payload.collector_ids)):
            raise HTTPException(status_code=400, detail="部分采集模板不存在")
    if not payload.device_ids:
        raise HTTPException(status_code=400, detail="请至少选择一台目标设备")
    devices = (
        db.query(Device)
        .filter(Device.id.in_(payload.device_ids))
        .order_by(Device.id)
        .all()
    )
    if len(devices) != len(set(payload.device_ids)):
        raise HTTPException(status_code=400, detail="部分目标设备不存在")
    return devices


def _prepare_discover(
    payload: ScheduledTaskIn, existing: ScheduledTask | None = None
) -> dict:
    """校验自动发现配置并加密登录密码；编辑时密码留空表示保持原值。

    扫描成功的设备会按自动发现策略逐条匹配，首个命中的启用策略决定写入设备管理的
    设备区域 / 设备类型；至少需要一条启用策略，策略列表随返回值一并交给保存逻辑。
    SSH / Telnet 的设备管理登录配置沿用扫描字段，SNMP 需单独填写设备管理登录配置；
    snmp+cli（SNMP + CLI 混合）同时保存团体名与 CLI 登录凭据，不再使用任务单独选择的登录协议 / 端口：
    设备管理按实际成功通道保存（SNMP 或 SSH 命中为 ssh + discover_ssh_port，Telnet 命中为 telnet + discover_telnet_port）。
    """
    if payload.kind != "discover":
        return {
            "discover_targets": "",
            "discover_protocol": "ssh",
            "discover_port": 22,
            "discover_ssh_port": 22,
            "discover_telnet_port": 23,
            "discover_username": "",
            "discover_password_enc": "",
            "discover_enable_password_enc": "",
            "discover_community_enc": "",
            "discover_policies": [],
            "discover_login_protocol": "ssh",
            "discover_login_port": 22,
            "discover_login_username": "",
            "discover_login_password_enc": "",
            "discover_login_enable_password_enc": "",
        }
    try:
        validate_discover_targets(payload.discover_targets)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # 策略条件、区域 / 类型、正则与厂商合法性统一由服务层校验（与执行 / 匹配测试共用）
    settings = get_settings()
    try:
        discover_policies = normalize_discover_policies(
            payload.discover_policies, settings
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    base = {
        "discover_targets": payload.discover_targets.strip(),
        "discover_protocol": payload.discover_protocol,
        "discover_port": payload.discover_port,
        "discover_policies": discover_policies,
    }
    if payload.discover_protocol == "snmp":
        # SNMP 仅使用团体名，不保存登录账号密码与特权密码
        community_enc = (
            existing.discover_community_enc
            if existing is not None and not payload.discover_community
            else encrypt_value(payload.discover_community)
        )
        if not community_enc and not payload.discover_community:
            raise HTTPException(status_code=400, detail="请输入 SNMP 团体名")
        # SNMP 扫描不携带登录凭据，设备管理登录配置需单独填写
        login_username = (payload.discover_login_username or "").strip()
        if not login_username:
            raise HTTPException(status_code=400, detail="请输入设备管理登录账号")
        login_password_enc = (
            existing.discover_login_password_enc
            if existing is not None and not payload.discover_login_password
            else encrypt_value(payload.discover_login_password)
        )
        if not login_password_enc and not payload.discover_login_password:
            raise HTTPException(status_code=400, detail="请输入设备管理登录密码")
        login_enable_password_enc = (
            existing.discover_login_enable_password_enc
            if existing is not None and not payload.discover_login_enable_password
            else encrypt_value(payload.discover_login_enable_password)
        )
        return {
            **base,
            "discover_ssh_port": payload.discover_ssh_port,
            "discover_telnet_port": payload.discover_telnet_port,
            "discover_username": "",
            "discover_password_enc": "",
            "discover_enable_password_enc": "",
            "discover_community_enc": community_enc,
            "discover_login_protocol": payload.discover_login_protocol,
            "discover_login_port": payload.discover_login_port,
            "discover_login_username": login_username,
            "discover_login_password_enc": login_password_enc,
            "discover_login_enable_password_enc": login_enable_password_enc,
        }
    if payload.discover_protocol == "snmp+cli":
        # SNMP + CLI 混合：团体名（SNMP 阶段）与登录账号 / 密码 / 可选特权密码（SSH、Telnet 阶段共用）均需配置
        community_enc = (
            existing.discover_community_enc
            if existing is not None and not payload.discover_community
            else encrypt_value(payload.discover_community)
        )
        if not community_enc and not payload.discover_community:
            raise HTTPException(status_code=400, detail="请输入 SNMP 团体名")
        username = (payload.discover_username or "").strip()
        if not username:
            raise HTTPException(status_code=400, detail="请输入自动发现登录账号")
        password_enc = (
            existing.discover_password_enc
            if existing is not None and not payload.discover_password
            else encrypt_value(payload.discover_password)
        )
        if not password_enc and not payload.discover_password:
            raise HTTPException(status_code=400, detail="请输入自动发现登录密码")
        enable_password_enc = (
            existing.discover_enable_password_enc
            if existing is not None and not payload.discover_enable_password
            else encrypt_value(payload.discover_enable_password)
        )
        # 前端切换协议时会显式提交 SNMP 端口（默认 161）；接口调用方未传 discover_port 时也按 161 保存
        snmp_port = (
            payload.discover_port
            if "discover_port" in payload.model_fields_set
            else 161
        )
        return {
            **base,
            "discover_port": snmp_port,
            "discover_ssh_port": payload.discover_ssh_port,
            "discover_telnet_port": payload.discover_telnet_port,
            "discover_username": username,
            "discover_password_enc": password_enc,
            "discover_enable_password_enc": enable_password_enc,
            "discover_community_enc": community_enc,
            # 历史兼容字段：snmp+cli 不再支持单独选择登录协议 / 端口，执行时忽略这些值；
            # 统一镜像为 SNMP 命中时的实际登录方式（ssh + discover_ssh_port），凭据与 CLI 扫描共用
            "discover_login_protocol": "ssh",
            "discover_login_port": payload.discover_ssh_port,
            "discover_login_username": username,
            "discover_login_password_enc": password_enc,
            "discover_login_enable_password_enc": enable_password_enc,
        }
    username = (payload.discover_username or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="请输入自动发现登录账号")
    password_enc = (
        existing.discover_password_enc
        if existing is not None and not payload.discover_password
        else encrypt_value(payload.discover_password)
    )
    if not password_enc and not payload.discover_password:
        raise HTTPException(status_code=400, detail="请输入自动发现登录密码")
    enable_password_enc = (
        existing.discover_enable_password_enc
        if existing is not None and not payload.discover_enable_password
        else encrypt_value(payload.discover_enable_password)
    )
    return {
        **base,
        "discover_ssh_port": payload.discover_ssh_port,
        "discover_telnet_port": payload.discover_telnet_port,
        "discover_username": username,
        "discover_password_enc": password_enc,
        "discover_enable_password_enc": enable_password_enc,
        "discover_community_enc": "",
        # SSH / Telnet 扫描凭据可直接登录设备管理，登录配置与扫描字段保持一致
        "discover_login_protocol": payload.discover_protocol,
        "discover_login_port": payload.discover_port,
        "discover_login_username": username,
        "discover_login_password_enc": password_enc,
        "discover_login_enable_password_enc": enable_password_enc,
    }


def _resolve_retention_days(payload: ScheduledTaskIn) -> int:
    """解析保留天数：历史任务记录清理未显式提交 retention_days 时默认 90 天。"""
    if (
        payload.kind == "history_cleanup"
        and "retention_days" not in payload.model_fields_set
    ):
        return DEFAULT_HISTORY_RETENTION_DAYS
    return payload.retention_days


def _save_targets(
    db: Session, scheduled_task: ScheduledTask, devices: list[Device]
) -> None:
    scheduled_task.targets.clear()
    db.flush()
    for device in devices:
        scheduled_task.targets.append(
            ScheduledTaskTarget(device_id=device.id, device_name=device.name)
        )


def _save_discover_policies(
    db: Session, scheduled_task: ScheduledTask, policies: list[dict]
) -> None:
    """整体替换任务策略并按当前列表顺序写入 sort_order，编辑与排序统一走该逻辑。"""
    scheduled_task.discover_policies.clear()
    db.flush()
    for sort_order, item in enumerate(policies):
        scheduled_task.discover_policies.append(
            ScheduledTaskDiscoverPolicy(sort_order=sort_order, **item)
        )


@router.get("")
def list_scheduled_tasks(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    # 预加载目标设备，避免定时任务数据增多后列表逐条查询产生 N+1
    query = (
        db.query(ScheduledTask)
        .options(
            selectinload(ScheduledTask.targets),
            selectinload(ScheduledTask.discover_policies),
        )
        .order_by(ScheduledTask.id.desc())
    )
    total = query.count()
    items = (
        query.offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "items": [scheduled_task_dict(item) for item in items],
        "total": total,
    }


@router.post("/discover-policies/preview")
def preview_discover_policies(
    payload: DiscoverPolicyPreviewIn,
    _: User = Depends(require_admin),
):
    """策略匹配测试：按当前（可未保存的）策略列表模拟匹配，不执行扫描、不写入设备。"""
    try:
        return preview_discover_policy_match(
            payload.policies,
            payload.host,
            payload.device_name,
            payload.vendor,
            payload.model,
            get_settings(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("")
def create_scheduled_task(
    payload: ScheduledTaskIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    devices = _validate_refs(db, payload)
    discover_data = _prepare_discover(payload)
    discover_policies = discover_data.pop("discover_policies", [])
    scheduled_task = ScheduledTask(
        name=payload.name,
        kind=payload.kind,
        collector_ids=payload.collector_ids,
        cron=payload.cron,
        enabled=payload.enabled,
        retention_days=_resolve_retention_days(payload),
        max_concurrency=clamp_task_concurrency(payload.max_concurrency),
        next_run_at=_next_run(payload.cron),
        **discover_data,
    )
    db.add(scheduled_task)
    db.flush()
    _save_targets(db, scheduled_task, devices)
    _save_discover_policies(db, scheduled_task, discover_policies)
    db.commit()
    db.refresh(scheduled_task)
    write_system_log(
        user,
        "scheduled_task.create",
        "scheduled_task",
        {
            "name": scheduled_task.name,
            "kind": scheduled_task.kind,
            "devices": len(devices),
        },
        request,
    )
    return scheduled_task_dict(scheduled_task)


@router.put("/{scheduled_task_id}")
def update_scheduled_task(
    scheduled_task_id: int,
    payload: ScheduledTaskIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    scheduled_task = _get_scheduled_task(db, scheduled_task_id)
    devices = _validate_refs(db, payload)
    discover_data = _prepare_discover(payload, scheduled_task)
    discover_policies = discover_data.pop("discover_policies", [])
    scheduled_task.name = payload.name
    scheduled_task.kind = payload.kind
    scheduled_task.collector_ids = payload.collector_ids
    if scheduled_task.cron != payload.cron:
        scheduled_task.next_run_at = _next_run(payload.cron)
    scheduled_task.cron = payload.cron
    scheduled_task.enabled = payload.enabled
    scheduled_task.retention_days = _resolve_retention_days(payload)
    scheduled_task.max_concurrency = clamp_task_concurrency(payload.max_concurrency)
    for field, value in discover_data.items():
        setattr(scheduled_task, field, value)
    _save_targets(db, scheduled_task, devices)
    _save_discover_policies(db, scheduled_task, discover_policies)
    db.commit()
    db.refresh(scheduled_task)
    write_system_log(
        user,
        "scheduled_task.update",
        "scheduled_task",
        {},
        request,
    )
    return scheduled_task_dict(scheduled_task)


@router.post("/{scheduled_task_id}/run")
def run_scheduled_task_now(
    scheduled_task_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    scheduled_task = _get_scheduled_task(db, scheduled_task_id)
    run = execute_scheduled_task(
        db, scheduled_task, trigger="manual", username=user.username
    )
    scheduled_task.last_run_at = utcnow()
    db.commit()
    write_system_log(
        user,
        "scheduled_task.run",
        "scheduled_task",
        {"run_id": run.id},
        request,
    )
    return {
        "scheduled_task": scheduled_task_dict(scheduled_task),
        "run": scheduled_task_run_dict(run),
    }


@router.get("/{scheduled_task_id}/runs")
def list_scheduled_task_runs(
    scheduled_task_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    _get_scheduled_task(db, scheduled_task_id)
    query = db.query(ScheduledTaskRun).filter(
        ScheduledTaskRun.scheduled_task_id == scheduled_task_id
    )
    total = query.count()
    runs = (
        query.order_by(ScheduledTaskRun.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [scheduled_task_run_dict(run) for run in runs], "total": total}


@router.delete("/{scheduled_task_id}")
def delete_scheduled_task(
    scheduled_task_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    scheduled_task = _get_scheduled_task(db, scheduled_task_id)
    db.delete(scheduled_task)
    db.commit()
    write_system_log(
        user, "scheduled_task.delete", "scheduled_task", {}, request
    )
    return {"ok": True}
