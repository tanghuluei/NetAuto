"""业务工单后台下发/撤销任务服务。

职责：
- 生成下发任务与目标快照（支持仅重试失败目标，按 attempt 生成唯一幂等键）；
- 后台执行任务：原子抢占任务/目标、刷新心跳、物理端点锁 + 全局并发槽位内执行设备操作；
- 汇总目标结果并回写工单状态（deployed / failed）、deploy_message 与 deploy_log；
- 为僵尸任务回收与历史清理提供统一的汇总/同步入口。
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.serializers import iso
from app.core.db import SessionLocal
from app.core.log_setup import append_log, network_deploy_log_relpath, write_log
from app.core.system_log import write_system_log
from app.models import (
    DhcpServer,
    InternationalRequest,
    IpBinding,
    MacWhitelist,
    NetworkDeployTarget,
    NetworkDeployTask,
    NetworkDevice,
)
from app.models.base import utcnow
from app.services.concurrency import global_concurrency_slot
from app.services.locks import endpoint_key
from app.services.network import executor
from app.services.task_heartbeat import TaskHeartbeat

logger = logging.getLogger(__name__)

MODULE_MODELS = {
    "mac_whitelist": MacWhitelist,
    "ip_binding": IpBinding,
    "international": InternationalRequest,
}

MODULE_LABELS = {
    "mac_whitelist": "MAC白名单",
    "ip_binding": "IP-MAC绑定",
    "international": "国际网权限",
}

# 工单活动状态（含下发中），用于重复申请校验（已撤销工单不占用 MAC/IP，可重新申请）
ACTIVE_REQUEST_STATUSES = ("pending", "approved", "deploying", "deployed")
# 允许发起下发/重试的工单状态
DEPLOY_ALLOWED_STATUSES = ("approved", "failed")
# 撤销状态：空=未撤销/无需撤销, undoing=撤销中, undone=已撤销, undo_failed=撤销失败
UNDO_STATUS_NONE = ""
UNDO_STATUS_UNDOING = "undoing"
UNDO_STATUS_UNDONE = "undone"
UNDO_STATUS_FAILED = "undo_failed"
# 任务终态
TASK_TERMINAL_STATUSES = ("success", "partial", "failed", "cancelled")
# 单任务目标并发上限：设备操作本身有全局并发槽位与端点锁保护，这里限制单任务线程数
TARGET_MAX_CONCURRENCY = 4


# -------------------------------------------------------------- 目标解析 ----


def resolve_target_devices(item, db: Session) -> list[NetworkDevice]:
    """按 楼栋/位置 + 业务类型 匹配网络设备，按 ID 去重排序。"""
    locations = item.locations or []
    matched = [
        device
        for device in db.query(NetworkDevice).order_by(NetworkDevice.id).all()
        if device.location_tags and any(loc in device.location_tags for loc in locations)
    ]
    biz_type = (getattr(item, "biz_type", "") or "").strip()
    if biz_type:
        matched = [device for device in matched if (device.device_type or "") == biz_type]
    return matched


def resolve_target_servers(item, db: Session) -> list[DhcpServer]:
    """按 园区 + 业务类型 匹配 DHCP 服务器。"""
    servers = (
        db.query(DhcpServer)
        .filter(DhcpServer.campus == item.campus)
        .order_by(DhcpServer.id)
        .all()
    )
    biz_type = (getattr(item, "biz_type", "") or "").strip()
    if biz_type:
        servers = [server for server in servers if (server.biz_type or "") == biz_type]
    return servers


def target_hint(item, module: str) -> str:
    if module == "ip_binding":
        hint = f"园区「{item.campus}」"
        if item.biz_type:
            hint += f" + 业务类型「{item.biz_type}」"
        return hint
    hint = f"位置 {'/'.join(item.locations or [])}"
    if item.biz_type:
        hint += f" + 业务类型 {item.biz_type}"
    return hint


def _device_port(device: NetworkDevice) -> int:
    protocol = (getattr(device, "protocol", "") or "ssh").lower()
    default_port = 23 if protocol == "telnet" else 22
    return int(getattr(device, "ssh_port", 0) or default_port)


def snapshot_request(item, module: str) -> dict:
    """保存工单字段快照：模板渲染与删除后撤销均依赖该快照，不随后续修改/删除变化。"""
    return {
        "id": item.id,
        "module": module,
        "mac_address": getattr(item, "mac_address", "") or "",
        "user_name": getattr(item, "user_name", "") or "",
        "applicant_name": getattr(item, "applicant_name", "") or "",
        "biz_type": getattr(item, "biz_type", "") or "",
        "locations": list(getattr(item, "locations", None) or []),
        "wifi_name": getattr(item, "wifi_name", "") or "",
        "reason": getattr(item, "reason", "") or "",
        "ip_address": getattr(item, "ip_address", "") or "",
        "campus": getattr(item, "campus", "") or "",
        "scope_id": getattr(item, "scope_id", "") or "",
    }


def _network_target_spec(device: NetworkDevice) -> dict:
    protocol = (getattr(device, "protocol", "") or "ssh").lower()
    port = _device_port(device)
    return {
        "target_type": "network_device",
        "target_id": device.id,
        "target_name": device.name,
        "target_ip": device.management_ip,
        "target_port": port,
        "protocol": protocol,
        "brand_model": device.brand_model or "",
        "endpoint_key": endpoint_key(device.management_ip, port),
    }


def _dhcp_target_spec(server: DhcpServer) -> dict:
    return {
        "target_type": "dhcp_server",
        "target_id": server.id,
        "target_name": server.name,
        "target_ip": server.ip_address,
        "target_port": None,
        "protocol": "powershell",
        "brand_model": server.model or "",
        "endpoint_key": endpoint_key(server.ip_address, None),
    }


def latest_task(
    db: Session, module: str, request_id: int, action: str
) -> NetworkDeployTask | None:
    """返回工单最近一次指定动作（deploy / undo）的任务。"""
    return (
        db.query(NetworkDeployTask)
        .filter(
            NetworkDeployTask.module == module,
            NetworkDeployTask.request_id == request_id,
            NetworkDeployTask.action == action,
        )
        .order_by(NetworkDeployTask.id.desc())
        .first()
    )


def latest_deploy_task(db: Session, module: str, request_id: int) -> NetworkDeployTask | None:
    """返回工单最近一次下发任务（用于失败重试时只克隆失败目标）。"""
    return latest_task(db, module, request_id, "deploy")


def latest_undo_task(db: Session, module: str, request_id: int) -> NetworkDeployTask | None:
    """返回工单最近一次撤销任务（用于撤销失败重试时只克隆失败目标）。"""
    return latest_task(db, module, request_id, "undo")


def _target_spec_from_row(target: NetworkDeployTarget) -> dict:
    """从任务目标快照恢复创建任务所需的目标规格。"""
    return {
        "target_type": target.target_type,
        "target_id": target.target_id,
        "target_name": target.target_name,
        "target_ip": target.target_ip,
        "target_port": target.target_port,
        "protocol": target.protocol,
        "brand_model": target.brand_model,
        "endpoint_key": target.endpoint_key,
        "attempt_count": target.attempt_count or 0,
    }


def _dedupe_target_specs(rows: list[NetworkDeployTarget]) -> list[dict]:
    """同一物理端点只保留最后一条记录，避免多次下发/重试生成重复撤销目标。"""
    dedup: dict[str, dict] = {}
    for row in rows:
        key = row.endpoint_key or f"{row.target_type}:{row.target_id}"
        dedup[key] = _target_spec_from_row(row)
    return list(dedup.values())


def undo_target_specs(
    db: Session, module: str, item, retry_from: NetworkDeployTask | None = None
) -> list[dict]:
    """解析撤销任务目标：优先只撤销历史上成功下发的目标，兼容无任务记录的历史工单。

    - 撤销重试：只克隆最近一次撤销任务的失败目标；
    - 首次撤销：汇总所有下发任务中 status=success 的目标（部分成功工单只撤销成功部分）；
    - 历史已生效但无任务记录：回退按当前设备清单解析全部目标。
    """
    if retry_from is not None:
        failed_targets = sorted(
            [t for t in retry_from.targets if t.status == "failed"],
            key=lambda t: t.id,
        )
        if not failed_targets:
            raise HTTPException(status_code=400, detail="原撤销任务没有失败目标可重试")
        return [_target_spec_from_row(t) for t in failed_targets]

    rows = (
        db.query(NetworkDeployTarget)
        .join(NetworkDeployTask, NetworkDeployTask.id == NetworkDeployTarget.task_id)
        .filter(
            NetworkDeployTask.module == module,
            NetworkDeployTask.request_id == item.id,
            NetworkDeployTask.action == "deploy",
            NetworkDeployTarget.status == "success",
        )
        .order_by(NetworkDeployTarget.id)
        .all()
    )
    if rows:
        return _dedupe_target_specs(rows)

    # 兼容历史已生效工单（下发任务记录已被清理或旧版本数据）
    if module == "ip_binding":
        servers = resolve_target_servers(item, db)
        if not servers:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{target_hint(item, module)} 未匹配到可撤销的DHCP服务器, "
                    f"请检查设备清单(DHCP服务器)配置"
                ),
            )
        return [_dhcp_target_spec(server) for server in servers]
    devices = resolve_target_devices(item, db)
    if not devices:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{target_hint(item, module)} 未匹配到任何可撤销设备, "
                f"请检查设备清单的楼栋标签与业务类型配置"
            ),
        )
    return [_network_target_spec(device) for device in devices]


def create_deploy_task(
    db: Session,
    module: str,
    item,
    user,
    *,
    action: str = "deploy",
    retry_from: NetworkDeployTask | None = None,
) -> NetworkDeployTask:
    """创建下发/撤销任务与目标快照（仅 flush，由调用方与工单状态更新一起提交）。

    retry_from 不为空时只克隆原任务中的失败目标，已成功目标不重复执行。
    幂等键按 动作+模块+工单+attempt 生成，唯一约束防止同一尝试重复创建任务。
    """
    max_attempt = (
        db.query(func.max(NetworkDeployTask.attempt))
        .filter(
            NetworkDeployTask.module == module,
            NetworkDeployTask.request_id == item.id,
            NetworkDeployTask.action == action,
        )
        .scalar()
        or 0
    )
    attempt = int(max_attempt) + 1
    idempotency_key = f"{action}:{module}:{item.id}:attempt:{attempt}"
    parent_task_id = None
    target_specs: list[dict]

    if retry_from is not None:
        failed_targets = sorted(
            [t for t in retry_from.targets if t.status == "failed"],
            key=lambda t: t.id,
        )
        if not failed_targets:
            raise HTTPException(status_code=400, detail="原下发任务没有失败目标可重试")
        parent_task_id = retry_from.id
        target_specs = [
            {
                "target_type": t.target_type,
                "target_id": t.target_id,
                "target_name": t.target_name,
                "target_ip": t.target_ip,
                "target_port": t.target_port,
                "protocol": t.protocol,
                "brand_model": t.brand_model,
                "endpoint_key": t.endpoint_key,
                "attempt_count": t.attempt_count or 0,
            }
            for t in failed_targets
        ]
    elif action == "undo":
        # 独立撤销任务：只撤销成功下发过的目标，失败重试仅克隆上次撤销失败目标
        target_specs = undo_target_specs(db, module, item, retry_from=retry_from)
    elif module == "ip_binding":
        servers = resolve_target_servers(item, db)
        if not servers:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{target_hint(item, module)} 未匹配到DHCP服务器, "
                    f"请检查设备清单(DHCP服务器)配置"
                ),
            )
        target_specs = [_dhcp_target_spec(server) for server in servers]
    else:
        devices = resolve_target_devices(item, db)
        if not devices:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{target_hint(item, module)} 未匹配到任何设备, "
                    f"请检查设备清单的楼栋标签与业务类型配置"
                ),
            )
        target_specs = [_network_target_spec(device) for device in devices]

    task = NetworkDeployTask(
        module=module,
        request_id=item.id,
        action=action,
        status="pending",
        idempotency_key=idempotency_key,
        parent_task_id=parent_task_id,
        attempt=attempt,
        total=len(target_specs),
        succeeded=0,
        failed=0,
        skipped=0,
        created_by=getattr(user, "username", "") or "",
        operator_id=getattr(user, "id", None),
        request_snapshot=snapshot_request(item, module),
        message="",
    )
    db.add(task)
    db.flush()
    for spec in target_specs:
        db.add(
            NetworkDeployTarget(
                task_id=task.id,
                status="pending",
                attempt_count=int(spec.get("attempt_count") or 0),
                target_type=spec["target_type"],
                target_id=spec["target_id"],
                target_name=spec["target_name"],
                target_ip=spec["target_ip"],
                target_port=spec["target_port"],
                protocol=spec["protocol"],
                brand_model=spec["brand_model"],
                endpoint_key=spec["endpoint_key"],
            )
        )
    db.flush()
    db.refresh(task)
    return task


def dispatch_task(db: Session, task: NetworkDeployTask) -> NetworkDeployTask:
    """投递后台任务；派发失败时把目标与任务标记失败并同步工单状态。"""
    from app.services.task_runner import dispatch_network_deploy

    try:
        dispatch_network_deploy(task.id)
    except Exception as exc:
        message = f"后台任务派发失败（{type(exc).__name__}）：{exc}"
        now = utcnow()
        db.query(NetworkDeployTarget).filter(
            NetworkDeployTarget.task_id == task.id,
            NetworkDeployTarget.status.in_(("pending", "running")),
        ).update(
            {"status": "failed", "message": message, "finished_at": now},
            synchronize_session=False,
        )
        db.commit()
        refresh_task_counts(db, task.id)
    db.expire_all()
    return db.get(NetworkDeployTask, task.id)


# -------------------------------------------------------------- 结果汇总 ----


def flatten_target_results(targets: list[NetworkDeployTarget]) -> list[dict]:
    """把任务目标结果展开为前端下发日志弹窗使用的逐命令结果列表。"""
    logs: list[dict] = []
    for target in sorted(targets, key=lambda t: t.id):
        details = target.result_details or []
        if details:
            for detail in details:
                logs.append(
                    {
                        "device_id": target.target_id,
                        "device_name": target.target_name or target.target_ip or "-",
                        "template_name": detail.get("template_name") or "-",
                        "status": detail.get("status") or target.status,
                        "message": detail.get("message") or target.message or "",
                        "command": detail.get("command") or target.command or "",
                        "timestamp": detail.get("timestamp") or iso(target.finished_at),
                    }
                )
        else:
            logs.append(
                {
                    "device_id": target.target_id,
                    "device_name": target.target_name or target.target_ip or "-",
                    "template_name": "-",
                    "status": target.status,
                    "message": target.message or "",
                    "command": target.command or "",
                    "timestamp": iso(target.finished_at),
                }
            )
    return logs


def compose_task_message(
    action: str,
    status: str,
    targets: list[NetworkDeployTarget],
    succeeded: int,
    failed: int,
) -> str:
    """生成任务级结果/失败原因说明，包含具体失败目标与原因。"""
    action_label = "撤销" if action == "undo" else "下发"
    if status == "success":
        return f"{action_label}成功：{succeeded}/{len(targets)} 个目标执行成功"
    failures = [t for t in targets if t.status == "failed"]
    parts: list[str] = []
    for target in failures[:5]:
        name = target.target_name or target.target_ip or f"#{target.target_id}"
        message = " ".join((target.message or "未知错误").split())
        parts.append(f"{name}: {message[:300]}")
    if len(failures) > 5:
        parts.append(f"等共 {len(failures)} 个目标失败")
    fail_text = "；".join(parts) or "未知原因"
    if status == "partial":
        return (
            f"{action_label}部分成功：成功 {succeeded} 个，失败 {failed} 个。"
            f"失败原因：{fail_text}"
        )
    return f"{action_label}失败：{fail_text}"


def sync_request_from_task(db: Session, task_id: int, commit: bool = True) -> bool:
    """任务完成后回写工单状态、失败原因与执行日志。

    - 下发任务：仅当工单仍处于 deploying 时回写 deployed / failed；
    - 撤销任务：仅当工单仍处于 undoing 且指向本次任务时回写 undone / undo_failed，
      成功撤销后保留工单状态不变，由独立 undo_status 标识已撤销。
    """
    task = db.get(NetworkDeployTask, task_id)
    if task is None:
        return False
    # 避免读取到 update(synchronize_session=False) 之前缓存的旧状态
    db.expire(task)
    task = db.get(NetworkDeployTask, task_id)
    if task is None or task.request_id is None:
        return False
    if task.status not in TASK_TERMINAL_STATUSES:
        return False
    model = MODULE_MODELS.get(task.module)
    if model is None:
        return False
    item = db.get(model, task.request_id)
    if item is None:
        return False
    targets = (
        db.query(NetworkDeployTarget)
        .filter(NetworkDeployTarget.task_id == task_id)
        .order_by(NetworkDeployTarget.id)
        .populate_existing()
        .all()
    )
    logs = flatten_target_results(targets)
    if task.action == "undo":
        undo_success = task.status == "success"
        # 撤销重试保留之前失败尝试的日志，便于在日志弹窗查看完整撤销过程
        if task.attempt > 1 and isinstance(item.deploy_log, list) and item.deploy_log:
            logs = [*item.deploy_log, *logs]
        values = {
            model.undo_status: (
                UNDO_STATUS_UNDONE if undo_success else UNDO_STATUS_FAILED
            ),
            model.undo_task_id: task.id,
            model.undone_at: utcnow() if undo_success else None,
            model.deploy_message: task.message or "",
            model.deploy_log: logs,
        }
        updated = (
            db.query(model)
            .filter(
                model.id == task.request_id,
                model.undo_status == UNDO_STATUS_UNDOING,
                model.undo_task_id == task.id,
            )
            .update(values, synchronize_session=False)
        )
        if commit:
            db.commit()
        return updated == 1

    if task.action != "deploy":
        return False
    new_status = "deployed" if task.status == "success" else "failed"
    updated = (
        db.query(model)
        .filter(model.id == task.request_id, model.status == "deploying")
        .update(
            {
                model.status: new_status,
                model.deploy_message: task.message or "",
                model.deploy_log: logs,
            },
            synchronize_session=False,
        )
    )
    if commit:
        db.commit()
    return updated == 1


def refresh_task_counts(db: Session, task_id: int, commit: bool = True) -> None:
    """按目标状态聚合刷新任务计数、终态、结果说明并同步工单状态。

    commit=False 供僵尸任务回收在统一事务中调用，由调用方提交。
    """
    rows = (
        db.query(NetworkDeployTarget.status, func.count(NetworkDeployTarget.id))
        .filter(NetworkDeployTarget.task_id == task_id)
        .group_by(NetworkDeployTarget.status)
        .all()
    )
    if not rows:
        return
    counts = {status: int(count or 0) for status, count in rows}
    succeeded = counts.get("success", 0)
    failed = counts.get("failed", 0)
    skipped = counts.get("skipped", 0)
    pending = counts.get("pending", 0)
    running = counts.get("running", 0)

    task = db.get(NetworkDeployTask, task_id)
    if task is None:
        return
    previous_status = task.status
    values: dict = {
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "total": sum(counts.values()),
    }
    completed = pending == 0 and running == 0
    new_status = previous_status
    if completed:
        if failed > 0 and succeeded > 0:
            new_status = "partial"
        elif failed > 0:
            new_status = "failed"
        elif succeeded > 0:
            new_status = "success"
        else:
            new_status = "failed"
        targets = (
            db.query(NetworkDeployTarget)
            .filter(NetworkDeployTarget.task_id == task_id)
            .order_by(NetworkDeployTarget.id)
            .populate_existing()
            .all()
        )
        values["status"] = new_status
        values["message"] = compose_task_message(
            task.action, new_status, targets, succeeded, failed
        )
        values["finished_at"] = func.coalesce(NetworkDeployTask.finished_at, utcnow())

    db.query(NetworkDeployTask).filter(NetworkDeployTask.id == task_id).update(
        values, synchronize_session=False
    )
    if commit:
        db.commit()
    else:
        db.flush()
    # 清除会话中旧的任务状态缓存（即使 expire_on_commit=False），确保同步工单时读到最新终态
    db.expire(task)
    if completed:
        sync_request_from_task(db, task_id, commit=commit)
        # 撤销任务在后台独立执行，完成时补写系统审计日志
        if (
            task.action == "undo"
            and previous_status not in TASK_TERMINAL_STATUSES
            and new_status in TASK_TERMINAL_STATUSES
        ):
            write_system_log(
                None,
                "network.undo",
                task.module,
                {
                    "message": f"撤销任务 #{task.id} {values.get('message', '')}",
                    "task_id": task.id,
                    "request_id": task.request_id,
                },
            )


# -------------------------------------------------------------- 后台执行 ----


def _mark_target_failed(db: Session, target_id: int, message: str) -> None:
    now = utcnow()
    db.query(NetworkDeployTarget).filter(
        NetworkDeployTarget.id == target_id,
        NetworkDeployTarget.status.in_(("pending", "running")),
    ).update(
        {"status": "failed", "message": message[:4000], "finished_at": now},
        synchronize_session=False,
    )
    db.commit()


def execute_target(target_id: int) -> None:
    """执行单个目标：原子抢占目标、持有心跳、调用执行器并回写目标结果。"""
    db = SessionLocal()
    target: NetworkDeployTarget | None = None
    task_id_value: int | None = None
    claimed = False
    heartbeat: TaskHeartbeat | None = None
    try:
        target = db.get(NetworkDeployTarget, target_id)
        if target is None:
            return
        task_id_value = target.task_id
        task = db.get(NetworkDeployTask, target.task_id)
        if task is None:
            _mark_target_failed(db, target_id, "下发任务不存在或已删除")
            return
        if task.status in TASK_TERMINAL_STATUSES:
            # 任务已被回收/结束，未执行的目标不再访问设备
            db.query(NetworkDeployTarget).filter(
                NetworkDeployTarget.id == target_id,
                NetworkDeployTarget.status == "pending",
            ).update(
                {
                    "status": "failed",
                    "message": "任务已结束或已超时回收，目标未执行",
                    "finished_at": utcnow(),
                },
                synchronize_session=False,
            )
            db.commit()
            return

        log_path = network_deploy_log_relpath(
            task.id, target_id, task.started_at or utcnow()
        )
        # 原子抢占目标：仅 pending -> running 成功的一方允许访问设备
        claimed = (
            db.query(NetworkDeployTarget)
            .filter(
                NetworkDeployTarget.id == target_id,
                NetworkDeployTarget.status == "pending",
            )
            .update(
                {
                    NetworkDeployTarget.status: "running",
                    NetworkDeployTarget.started_at: utcnow(),
                    NetworkDeployTarget.attempt_count: NetworkDeployTarget.attempt_count + 1,
                    NetworkDeployTarget.log_path: log_path,
                    NetworkDeployTarget.message: "",
                },
                synchronize_session=False,
            )
            == 1
        )
        db.commit()
        if not claimed:
            return
        db.refresh(target)
        heartbeat = TaskHeartbeat(NetworkDeployTarget, target_id)
        heartbeat.start()
        write_log(log_path, "", append=False)

        module = task.module
        action = "deploy" if task.action == "deploy" else "undo"
        operator = task.created_by or ""
        snapshot = task.request_snapshot or {}
        item = SimpleNamespace(**snapshot)

        if target.target_type == "dhcp_server":
            server = db.get(DhcpServer, target.target_id)
            if server is None:
                raise RuntimeError("目标DHCP服务器不存在或已被删除")
            result = executor.execute_dhcp_target(
                item,
                server,
                db,
                operator=operator,
                command_type=action,
                log_path=log_path,
            )
        else:
            device = db.get(NetworkDevice, target.target_id)
            if device is None:
                raise RuntimeError("目标网络设备不存在或已被删除")
            result = executor.execute_network_target(
                item,
                module,
                device,
                db,
                operator=operator,
                command_type=action,
                log_path=log_path,
            )

        db.query(NetworkDeployTarget).filter(NetworkDeployTarget.id == target_id).update(
            {
                "status": result.get("status", "failed"),
                "message": (result.get("message") or "")[:4000],
                "command": result.get("command") or "",
                "result_details": result.get("details") or [],
                "finished_at": utcnow(),
            },
            synchronize_session=False,
        )
        db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        detail = f"执行异常（{type(exc).__name__}）：{exc}"
        if claimed and target is not None:
            try:
                if target.log_path:
                    append_log(target.log_path, f"执行失败：{detail}")
                _mark_target_failed(db, target_id, detail)
            except Exception:
                db.rollback()
                logger.exception("回写业务工单目标失败状态失败: target=%s", target_id)
        elif target is not None:
            try:
                db.query(NetworkDeployTarget).filter(
                    NetworkDeployTarget.id == target_id,
                    NetworkDeployTarget.status == "pending",
                ).update(
                    {
                        "status": "failed",
                        "message": detail[:4000],
                        "finished_at": utcnow(),
                    },
                    synchronize_session=False,
                )
                db.commit()
            except Exception:
                db.rollback()
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        if task_id_value is not None:
            try:
                refresh_task_counts(db, task_id_value)
            except Exception:
                db.rollback()
                logger.exception("刷新业务工单下发任务状态失败: task=%s", task_id_value)
        db.close()


def _execute_target_with_global_slot(target_id: int) -> None:
    """在进程内全局并发槽位内执行单个目标，限制所有业务同时操作设备的并发数。"""
    with global_concurrency_slot():
        execute_target(target_id)


def run_network_deploy(task_id: int) -> None:
    """后台执行下发/撤销任务：原子抢占任务后并发执行所有待处理目标。"""
    db = SessionLocal()
    heartbeat: TaskHeartbeat | None = None
    try:
        task = db.get(NetworkDeployTask, task_id)
        if task is None:
            return
        # 原子抢占任务：pending/queued -> running；重复派发不会重置状态与开始时间
        claimed = (
            db.query(NetworkDeployTask)
            .filter(
                NetworkDeployTask.id == task_id,
                NetworkDeployTask.status.in_(("pending", "queued")),
            )
            .update(
                {
                    NetworkDeployTask.status: "running",
                    NetworkDeployTask.started_at: func.coalesce(
                        NetworkDeployTask.started_at, utcnow()
                    ),
                },
                synchronize_session=False,
            )
            == 1
        )
        db.commit()
        db.refresh(task)
        if not claimed:
            return
        heartbeat = TaskHeartbeat(NetworkDeployTask, task_id)
        heartbeat.start()

        target_ids = [
            row[0]
            for row in db.query(NetworkDeployTarget.id)
            .filter(
                NetworkDeployTarget.task_id == task_id,
                NetworkDeployTarget.status == "pending",
            )
            .order_by(NetworkDeployTarget.id)
            .all()
        ]
        if not target_ids:
            refresh_task_counts(db, task_id)
            return

        workers = min(TARGET_MAX_CONCURRENCY, len(target_ids))
        with ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix="network-deploy-" + str(task_id),
        ) as pool:
            futures = [
                pool.submit(_execute_target_with_global_slot, tid)
                for tid in target_ids
            ]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    logger.exception(
                        "业务工单下发目标线程异常: task=%s", task_id
                    )
        refresh_task_counts(db, task_id)
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        db.close()
