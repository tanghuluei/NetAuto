"""业务工单核心流程：校验、审批、预览、后台下发/重试、独立撤销与删除。

三类工单共用同一套流程，按模块区分目标资源：
- MAC 白名单 / 国际网权限：按 楼栋/位置 + 业务类型 匹配 network_devices，走 SSH/Telnet 下发
- IP-MAC 绑定：按 园区 + 业务类型 匹配 dhcp_servers，走 PowerShell DHCP 保留命令下发

下发与撤销均在后台任务（Celery / 本地线程）中执行：
- HTTP 请求只做校验、条件 UPDATE 原子占用工单状态、生成任务与目标快照并投递；
- 工单状态新增 deploying（下发中），任务/目标状态 pending / queued / running / 终态；
- 失败后重试只克隆原任务失败目标，幂等键区分 attempt，已成功目标不重复执行。
"""

from __future__ import annotations

import datetime
import ipaddress
import re
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.api.serializers import iso, network_deploy_task_dict
from app.models import (
    DhcpServer,
    InternationalRequest,
    IpBinding,
    MacWhitelist,
    NetworkDeployTarget,
    NetworkDeployTask,
    NetworkDevice,
    User,
)
from app.services.network import executor, template_dsl
from app.services.network.audit import audit
from app.services.network.config import can_view_all, deploy_confirm_enabled, initial_status
from app.services.network.deploy_task_service import (
    ACTIVE_REQUEST_STATUSES,
    DEPLOY_ALLOWED_STATUSES,
    MODULE_LABELS,
    MODULE_MODELS,
    TASK_TERMINAL_STATUSES,
    UNDO_STATUS_FAILED,
    UNDO_STATUS_NONE,
    UNDO_STATUS_UNDONE,
    UNDO_STATUS_UNDOING,
    create_deploy_task,
    dispatch_task,
    latest_deploy_task,
    latest_undo_task,
    resolve_target_devices,
    resolve_target_servers,
    target_hint,
    undo_target_specs,
)
from app.services.network.mac_utils import MAC_FORMAT_HINT, is_valid_mac, normalize_mac
from app.services.network.status_labels import (
    UNDO_STATUS_LABELS,
    request_display_status,
    request_status_label,
)

IP_PATTERN = re.compile(
    r"^((25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(25[0-5]|2[0-4]\d|[01]?\d\d?)$"
)

# 活动状态包含 deploying，避免下发中重复提交同一 MAC/IP 申请
ACTIVE_STATUSES = ACTIVE_REQUEST_STATUSES


def display_name(user: User | None) -> str:
    if user is None:
        return ""
    return user.full_name or user.username or ""


# ------------------------------------------------------------------ 序列化 ----


def device_dict(device: NetworkDevice) -> dict[str, Any]:
    return {
        "id": device.id,
        "name": device.name,
        "management_ip": device.management_ip,
        "protocol": device.protocol or "ssh",
        "ssh_port": device.ssh_port,
        "login_user": device.login_user,
        "has_password": bool(device.login_password_enc),
        "has_enable_password": bool(device.enable_password_enc),
        "device_type": device.device_type,
        "brand_model": device.brand_model,
        "location_tags": device.location_tags or [],
        "wifi_names": device.wifi_names or [],
        "description": device.description or "",
        "created_at": iso(device.created_at),
        "updated_at": iso(device.updated_at),
    }


def dhcp_server_dict(server: DhcpServer) -> dict[str, Any]:
    return {
        "id": server.id,
        "name": server.name,
        "ip": server.ip_address,
        "login_user": server.login_user,
        "has_password": bool(server.login_password_enc),
        "model": server.model,
        "biz_type": server.biz_type,
        "campus": server.campus,
        "subnets": server.subnets or [],
        "description": server.description or "",
        "created_at": iso(server.created_at),
        "updated_at": iso(server.updated_at),
    }


def template_dict(tpl) -> dict[str, Any]:
    return {
        "id": tpl.id,
        "name": tpl.name,
        "device_type": tpl.device_type,
        "business_type": tpl.business_type,
        "template_content": tpl.template_content,
        "model": tpl.model or "",
        "mac_format": tpl.mac_format or "",
        "description": tpl.description or "",
        "is_builtin": bool(tpl.is_builtin),
        "created_at": iso(tpl.created_at),
        "updated_at": iso(tpl.updated_at),
    }


def request_needs_undo(db: Session, module: str, item) -> bool:
    """判断工单是否仍有设备配置尚未撤销。

    只有实际成功下发过设备配置的工单才需要先撤销：
    - 已生效（deployed）工单；
    - 下发失败但历史下发任务中存在成功目标（部分成功）的工单；
    - 已发起撤销但尚未成功（撤销中 / 撤销失败）的工单。
    """
    undo_status = (getattr(item, "undo_status", "") or "").strip()
    if undo_status == UNDO_STATUS_UNDONE:
        return False
    if undo_status in (UNDO_STATUS_UNDOING, UNDO_STATUS_FAILED):
        return True
    if item.status == "deployed":
        return True
    if item.status != "failed":
        return False
    # 失败工单需检查所有下发任务中是否存在成功目标（重试可能只记录失败目标）
    return (
        db.query(NetworkDeployTarget.id)
        .join(NetworkDeployTask, NetworkDeployTask.id == NetworkDeployTarget.task_id)
        .filter(
            NetworkDeployTask.module == module,
            NetworkDeployTask.request_id == item.id,
            NetworkDeployTask.action == "deploy",
            NetworkDeployTarget.status == "success",
        )
        .first()
        is not None
    )


def request_can_delete(
    db: Session, module: str, item, needs_undo: bool | None = None
) -> bool:
    """只有不在执行中且不存在待撤销配置的工单才允许删除。

    needs_undo 可由列表层批量预计算后传入，避免逐行重复查询下发目标。
    """
    if item.status == "deploying":
        return False
    if (getattr(item, "undo_status", "") or "") == UNDO_STATUS_UNDOING:
        return False
    if needs_undo is None:
        needs_undo = request_needs_undo(db, module, item)
    return not needs_undo


def requests_needing_undo(db: Session, module: str, items) -> set[int]:
    """批量计算一组工单中仍需撤销设备配置的工单 ID 集合（避免列表 N+1 查询）。"""
    undoing: set[int] = set()
    failed_ids: list[int] = []
    for item in items:
        undo_status = (getattr(item, "undo_status", "") or "").strip()
        if undo_status == UNDO_STATUS_UNDONE:
            continue
        if undo_status in (UNDO_STATUS_UNDOING, UNDO_STATUS_FAILED) or item.status == "deployed":
            undoing.add(item.id)
            continue
        if item.status == "failed":
            failed_ids.append(item.id)
    if failed_ids:
        rows = (
            db.query(NetworkDeployTask.request_id)
            .join(NetworkDeployTarget, NetworkDeployTarget.task_id == NetworkDeployTask.id)
            .filter(
                NetworkDeployTask.module == module,
                NetworkDeployTask.request_id.in_(failed_ids),
                NetworkDeployTask.action == "deploy",
                NetworkDeployTarget.status == "success",
            )
            .distinct()
            .all()
        )
        undoing.update(int(row[0]) for row in rows if row[0] is not None)
    return undoing


def request_dict(
    item,
    module: str,
    db: Session | None = None,
    needs_undo: bool | None = None,
) -> dict[str, Any]:
    undo_status = getattr(item, "undo_status", "") or ""
    if needs_undo is None:
        needs_undo = request_needs_undo(db, module, item) if db is not None else False
    can_delete = (
        request_can_delete(db, module, item, needs_undo)
        if db is not None
        else (
            item.status != "deploying"
            and undo_status != UNDO_STATUS_UNDOING
            and (undo_status == UNDO_STATUS_UNDONE or not needs_undo)
        )
    )
    data: dict[str, Any] = {
        "id": item.id,
        "module": module,
        "status": item.status,
        # 中文展示状态（独立撤销状态优先），前端直接用做标签兜底与日志展示
        "status_label": request_display_status(item),
        "reason": item.reason or "",
        "applicant_id": item.applicant_id,
        "applicant_name": item.applicant_name or "",
        "approver_id": item.approver_id,
        "approver_name": item.approver_name or "",
        "approval_comment": item.approval_comment or "",
        "approved_at": iso(item.approved_at),
        "deploy_message": item.deploy_message or "",
        "deploy_log": item.deploy_log or [],
        # 独立撤销状态与删除/撤销操作提示，前端据此展示「已撤销」标签与禁用删除按钮
        "undo_status": undo_status,
        "undo_status_label": UNDO_STATUS_LABELS.get(undo_status, ""),
        "undo_task_id": getattr(item, "undo_task_id", None),
        "undone_at": iso(getattr(item, "undone_at", None)),
        "needs_undo": needs_undo,
        "can_delete": can_delete,
        "created_at": iso(item.created_at),
        "updated_at": iso(item.updated_at),
    }
    if module == "ip_binding":
        data.update(
            {
                "ip_address": item.ip_address,
                "mac_address": item.mac_address,
                "user_name": item.user_name,
                "biz_type": item.biz_type,
                "campus": item.campus,
                "scope_id": item.scope_id or "",
                "dhcp_server_id": item.dhcp_server_id,
                "dhcp_server_name": item.dhcp_server.name if item.dhcp_server else "",
            }
        )
    elif module == "international":
        data.update(
            {
                "mac_address": item.mac_address,
                "biz_type": item.biz_type,
                "locations": item.locations or [],
                "wifi_name": item.wifi_name,
            }
        )
    else:
        data.update(
            {
                "mac_address": item.mac_address,
                "user_name": item.user_name,
                "biz_type": item.biz_type,
                "locations": item.locations or [],
                "wifi_name": item.wifi_name,
            }
        )
    return data


def batch_request_dict(items, module: str, db: Session) -> list[dict[str, Any]]:
    """列表/待审批接口批量组装工单字典：一次查询补齐 `needs_undo`，消除逐行 N+1。"""
    item_list = list(items)
    if not item_list:
        return []
    needs_undo_ids = requests_needing_undo(db, module, item_list)
    return [
        request_dict(item, module, db, needs_undo=item.id in needs_undo_ids)
        for item in item_list
    ]


# -------------------------------------------------------------- 校验与目标 ----


def validate_mac(raw: str) -> str:
    value = (raw or "").strip()
    if not is_valid_mac(value):
        raise HTTPException(
            status_code=400, detail=f"MAC地址格式不正确: {value}（{MAC_FORMAT_HINT}）"
        )
    return normalize_mac(value)


def validate_required(value: str | None, label: str) -> str:
    text = (value or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail=f"{label}为必填项")
    return text


def validate_request_text(module: str, value: str | None, label: str) -> str:
    """按目标模板引擎校验用户输入文本，拒绝换行 / 控制符与 CLI 元字符等注入载荷。"""
    try:
        return template_dsl.validate_user_text(
            value,
            engine=template_dsl.engine_for_business_type(module),
            label=label,
        )
    except template_dsl.TemplateDslError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def validate_locations(db: Session, locations: list[str] | None) -> list[str]:
    items = [str(loc).strip() for loc in (locations or []) if str(loc).strip()]
    if not items:
        raise HTTPException(status_code=400, detail="请至少选择一个楼栋/位置")
    valid_tags: set[str] = set()
    for (tags,) in db.query(NetworkDevice.location_tags).all():
        if tags:
            valid_tags.update(tags)
    invalid = [loc for loc in items if loc not in valid_tags]
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"楼栋/位置 {invalid} 未在设备台账中登记, 请与设备台账楼栋标签保持一致",
        )
    return items


def validate_wifi_name(
    db: Session, wifi_name: str | None, current: str | None = None
) -> str:
    """校验 WiFi 名称：必填且必须已在设备清单中登记（与楼栋/位置标签一致）。

    current 为编辑被驳回申请时的原值：原值未变化时允许保留，避免历史工单因设备清单
    后续调整 WiFi 名称而无法再次提交。
    """
    value = validate_required(wifi_name, "WiFi名称")
    # WiFi 名称会渲染进设备 CLI 模板，提前按 CLI 安全字符集校验，避免历史脏数据到下发阶段才失败
    value = validate_request_text("mac_whitelist", value, "WiFi名称")
    if current and value == (current or "").strip():
        return value
    valid_names: set[str] = set()
    for (names,) in db.query(NetworkDevice.wifi_names).all():
        for name in names or []:
            text = str(name).strip()
            if text:
                valid_names.add(text)
    if value not in valid_names:
        raise HTTPException(
            status_code=400,
            detail=f"WiFi名称 {value} 未在设备清单中登记, 请与设备清单的 WiFi 名称保持一致",
        )
    return value


def resolve_scope(
    db: Session, ip: str, campus: str, biz_type: str | None = None
) -> tuple[DhcpServer | None, str | None]:
    """根据 IP、园区与业务类型匹配 DHCP 服务器并解析网段（Scope ID）。"""
    try:
        ip_obj = ipaddress.ip_address(ip)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"IP地址格式不正确: {ip}") from exc

    query = db.query(DhcpServer)
    if campus:
        query = query.filter(DhcpServer.campus == campus)
    if biz_type:
        query = query.filter(DhcpServer.biz_type == biz_type)
    for server in query.order_by(DhcpServer.id).all():
        for subnet in server.subnets or []:
            try:
                net = ipaddress.ip_network(subnet, strict=False)
            except ValueError:
                continue
            if ip_obj in net:
                return server, str(net.network_address)
    return None, None


def get_request_or_404(db: Session, module: str, item_id: int):
    model = MODULE_MODELS[module]
    item = db.get(model, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    return item


# -------------------------------------------------------------- 提交与编辑 ----


def create_request(db: Session, module: str, payload, user: User):
    label = MODULE_LABELS[module]
    status = initial_status(db, module)
    # 申请人姓名作为模板变量渲染，按目标引擎提前校验（渲染阶段仍会再次兜底）
    applicant = validate_request_text(module, display_name(user), "申请人")

    if module == "mac_whitelist":
        mac = validate_mac(payload.mac_address)
        user_name = validate_request_text(
            module, validate_required(payload.user_name, "使用人"), "使用人"
        )
        biz_type = validate_required(payload.biz_type, "业务类型")
        wifi_name = validate_wifi_name(db, payload.wifi_name)
        locations = validate_locations(db, payload.locations)
        reason = validate_request_text(module, payload.reason or "", "事由")
        existing = (
            db.query(MacWhitelist)
            .filter(
                MacWhitelist.mac_address == mac,
                MacWhitelist.status.in_(ACTIVE_STATUSES),
                # 已撤销工单不占用 MAC，如需重新开通可新建申请
                MacWhitelist.undo_status != UNDO_STATUS_UNDONE,
            )
            .first()
        )
        if existing:
            raise HTTPException(
                status_code=400,
                detail=f"MAC地址 {mac} 已存在状态为「{request_display_status(existing)}」的工单",
            )
        item = MacWhitelist(
            mac_address=mac,
            user_name=user_name,
            biz_type=biz_type,
            locations=locations,
            wifi_name=wifi_name,
            reason=reason,
            applicant_id=user.id,
            applicant_name=applicant,
            status=status,
        )
        summary = f"{mac} ({user_name}) @ {'/'.join(locations)}"

    elif module == "ip_binding":
        ip = (payload.ip_address or "").strip()
        if not IP_PATTERN.match(ip):
            raise HTTPException(status_code=400, detail=f"IP地址格式不正确: {ip}")
        campus = validate_required(payload.campus, "所属园区")
        biz_type = validate_required(payload.biz_type, "业务类型")
        mac = validate_mac(payload.mac_address)
        user_name = validate_request_text(
            module, validate_required(payload.user_name, "使用人"), "使用人"
        )
        reason = validate_request_text(module, payload.reason or "", "事由")
        server, scope_id = resolve_scope(db, ip, campus, biz_type)
        if server is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"IP {ip} 在园区「{campus}」+ 业务类型「{biz_type}」的DHCP服务器网段中"
                    f"未匹配到对应Scope, 请检查IP、园区与业务类型是否正确"
                ),
            )
        ip_exists = (
            db.query(IpBinding)
            .filter(
                IpBinding.ip_address == ip,
                IpBinding.status.in_(ACTIVE_STATUSES),
                IpBinding.undo_status != UNDO_STATUS_UNDONE,
            )
            .first()
        )
        if ip_exists:
            raise HTTPException(
                status_code=400,
                detail=f"IP地址 {ip} 已被绑定（MAC: {ip_exists.mac_address}, 状态: {request_display_status(ip_exists)}）",
            )
        mac_exists = (
            db.query(IpBinding)
            .filter(
                IpBinding.mac_address == mac,
                IpBinding.status.in_(ACTIVE_STATUSES),
                IpBinding.undo_status != UNDO_STATUS_UNDONE,
            )
            .first()
        )
        if mac_exists:
            raise HTTPException(
                status_code=400,
                detail=f"MAC地址 {mac} 已绑定IP {mac_exists.ip_address}（状态: {request_display_status(mac_exists)}）",
            )
        item = IpBinding(
            ip_address=ip,
            mac_address=mac,
            user_name=user_name,
            biz_type=biz_type,
            campus=campus,
            scope_id=scope_id or "",
            dhcp_server_id=server.id,
            reason=reason,
            applicant_id=user.id,
            applicant_name=applicant,
            status=status,
        )
        summary = f"{ip} <-> {mac}, 园区:{campus}, DHCP:{server.name}, Scope:{scope_id}"

    else:
        mac = validate_mac(payload.mac_address)
        biz_type = validate_required(payload.biz_type, "业务类型")
        wifi_name = validate_wifi_name(db, payload.wifi_name)
        locations = validate_locations(db, payload.locations)
        reason = validate_request_text(module, payload.reason or "", "事由")
        item = InternationalRequest(
            mac_address=mac,
            biz_type=biz_type,
            locations=locations,
            wifi_name=wifi_name,
            reason=reason,
            applicant_id=user.id,
            applicant_name=applicant,
            status=status,
        )
        summary = f"{mac} @ {'/'.join(locations)}"

    db.add(item)
    db.commit()
    db.refresh(item)
    audit(
        user,
        "submit",
        module,
        f"提交{label}申请: {summary}, 状态: {request_status_label(item.status)}",
    )
    return item


def update_request(db: Session, module: str, item, payload, user: User):
    """被 rejected 的工单可编辑，保存后按当前审批开关重新进入审批/待下发流程。"""
    label = MODULE_LABELS[module]
    if item.status != "rejected":
        raise HTTPException(status_code=400, detail="只有被驳回的申请单可以编辑")
    if user.role != "admin" and item.applicant_id != user.id:
        raise HTTPException(status_code=403, detail="只有申请人本人可以编辑被驳回的申请单")

    data = payload.model_dump(exclude_unset=True)

    if module == "mac_whitelist":
        if "mac_address" in data:
            item.mac_address = validate_mac(data["mac_address"])
        if "user_name" in data:
            item.user_name = validate_request_text(
                module, validate_required(data["user_name"], "使用人"), "使用人"
            )
        if "biz_type" in data:
            item.biz_type = validate_required(data["biz_type"], "业务类型")
        if "locations" in data:
            item.locations = validate_locations(db, data["locations"])
        if "wifi_name" in data:
            item.wifi_name = validate_wifi_name(db, data["wifi_name"], item.wifi_name)
        if "reason" in data:
            item.reason = validate_request_text(module, data["reason"] or "", "事由")
        conflict = (
            db.query(MacWhitelist)
            .filter(
                MacWhitelist.id != item.id,
                MacWhitelist.mac_address == item.mac_address,
                MacWhitelist.status.in_(ACTIVE_STATUSES),
                MacWhitelist.undo_status != UNDO_STATUS_UNDONE,
            )
            .first()
        )
        if conflict:
            raise HTTPException(
                status_code=400,
                detail=f"MAC地址 {item.mac_address} 已存在状态为「{request_display_status(conflict)}」的工单",
            )
        summary = f"{item.mac_address} ({item.user_name})"

    elif module == "ip_binding":
        ip = (data.get("ip_address") or item.ip_address).strip()
        campus = (data.get("campus") or item.campus).strip()
        biz_type = (data.get("biz_type") or item.biz_type or "").strip()
        if not IP_PATTERN.match(ip):
            raise HTTPException(status_code=400, detail=f"IP地址格式不正确: {ip}")
        if not campus:
            raise HTTPException(status_code=400, detail="所属园区为必填项")
        if not biz_type:
            raise HTTPException(status_code=400, detail="业务类型为必填项")
        mac = item.mac_address
        if "mac_address" in data:
            mac = validate_mac(data["mac_address"])
        server, scope_id = resolve_scope(db, ip, campus, biz_type)
        if server is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"IP {ip} 在园区「{campus}」+ 业务类型「{biz_type}」的DHCP服务器网段中"
                    f"未匹配到对应Scope, 请检查IP、园区与业务类型是否正确"
                ),
            )
        ip_conflict = (
            db.query(IpBinding)
            .filter(
                IpBinding.id != item.id,
                IpBinding.ip_address == ip,
                IpBinding.status.in_(ACTIVE_STATUSES),
                IpBinding.undo_status != UNDO_STATUS_UNDONE,
            )
            .first()
        )
        if ip_conflict:
            raise HTTPException(
                status_code=400,
                detail=f"IP地址 {ip} 已被其他工单绑定（MAC: {ip_conflict.mac_address}, 状态: {request_display_status(ip_conflict)}）",
            )
        mac_conflict = (
            db.query(IpBinding)
            .filter(
                IpBinding.id != item.id,
                IpBinding.mac_address == mac,
                IpBinding.status.in_(ACTIVE_STATUSES),
                IpBinding.undo_status != UNDO_STATUS_UNDONE,
            )
            .first()
        )
        if mac_conflict:
            raise HTTPException(
                status_code=400,
                detail=f"MAC地址 {mac} 已绑定其他IP {mac_conflict.ip_address}（状态: {request_display_status(mac_conflict)}）",
            )
        item.ip_address = ip
        item.mac_address = mac
        item.campus = campus
        item.biz_type = biz_type
        item.scope_id = scope_id or ""
        item.dhcp_server_id = server.id
        if "user_name" in data:
            item.user_name = validate_request_text(
                module, validate_required(data["user_name"], "使用人"), "使用人"
            )
        if "reason" in data:
            item.reason = validate_request_text(module, data["reason"] or "", "事由")
        summary = f"{ip} <-> {mac}"

    else:
        if "mac_address" in data:
            item.mac_address = validate_mac(data["mac_address"])
        if "biz_type" in data:
            item.biz_type = validate_required(data["biz_type"], "业务类型")
        if "locations" in data:
            item.locations = validate_locations(db, data["locations"])
        if "wifi_name" in data:
            item.wifi_name = validate_wifi_name(db, data["wifi_name"], item.wifi_name)
        if "reason" in data:
            item.reason = validate_request_text(module, data["reason"] or "", "事由")
        summary = f"{item.mac_address}"

    item.status = initial_status(db, module)
    item.approval_comment = ""
    item.approver_id = None
    item.approver_name = ""
    item.approved_at = None
    item.deploy_message = ""
    item.deploy_log = []
    db.commit()
    db.refresh(item)
    audit(user, "update", module, f"编辑被驳回的{label}申请: {summary}, 重新提交审批")
    return item


# ------------------------------------------------------------------ 审批 ----


def approve_request(db: Session, module: str, item, approved: bool, comment: str | None, user: User):
    label = MODULE_LABELS[module]
    if item.status != "pending":
        raise HTTPException(status_code=400, detail="该记录不在待审批状态")

    new_status = "approved" if approved else "rejected"
    action = "approve" if approved else "reject"
    action_text = "审批通过" if approved else "审批驳回"
    model = MODULE_MODELS[module]
    # 条件 UPDATE 原子抢占待审批记录：并发审批/重复提交只有一个请求成功
    claimed = (
        db.query(model)
        .filter(model.id == item.id, model.status == "pending")
        .update(
            {
                model.status: new_status,
                model.approver_id: user.id,
                model.approver_name: display_name(user),
                model.approval_comment: comment or "",
                model.approved_at: datetime.datetime.now(datetime.timezone.utc),
            },
            synchronize_session=False,
        )
    )
    if claimed != 1:
        db.rollback()
        raise HTTPException(status_code=400, detail="该记录已不在待审批状态，请刷新后重试")
    db.commit()
    db.refresh(item)
    audit(
        user,
        action,
        module,
        f"{label}{action_text}: {_summary(item, module)}, 意见: {comment or '无'}",
    )
    return item


def _summary(item, module: str) -> str:
    if module == "ip_binding":
        return f"{item.ip_address} <-> {item.mac_address}"
    return item.mac_address


# -------------------------------------------------------------- 预览与下发 ----


def _undo_retry_source(db: Session, module: str, item):
    """撤销失败时定位最近一次撤销任务，仅重试其中失败的目标。"""
    if (getattr(item, "undo_status", "") or "") != UNDO_STATUS_FAILED:
        return None
    candidate = latest_undo_task(db, module, item.id)
    if candidate is not None and any(t.status == "failed" for t in candidate.targets):
        return candidate
    return None


def _undo_target_objects(db: Session, module: str, item) -> list:
    """按撤销目标快照加载当前设备 / DHCP 服务器对象，用于撤销命令预览。"""
    specs = undo_target_specs(
        db, module, item, retry_from=_undo_retry_source(db, module, item)
    )
    if module == "ip_binding":
        servers = []
        for spec in specs:
            server = db.get(DhcpServer, spec["target_id"])
            if server is not None:
                servers.append(server)
        if not servers:
            raise HTTPException(status_code=400, detail="可撤销的DHCP服务器不存在或已被删除")
        return servers
    devices = []
    for spec in specs:
        device = db.get(NetworkDevice, spec["target_id"])
        if device is not None:
            devices.append(device)
    if not devices:
        raise HTTPException(status_code=400, detail="可撤销的网络设备不存在或已被删除")
    return devices


def preview_request(
    db: Session, module: str, item_id: int, action: str = "deploy"
) -> dict[str, Any]:
    """预览下发或撤销命令；action=deploy 下发预览，action=undo 独立撤销预览。"""
    if action not in ("deploy", "undo"):
        raise HTTPException(status_code=400, detail="不支持的操作类型")
    item = get_request_or_404(db, module, item_id)
    action_label = "撤销" if action == "undo" else "下发"
    if action == "undo":
        undo_status = (item.undo_status or "").strip()
        if item.status == "deploying":
            raise HTTPException(status_code=400, detail="该工单正在下发中, 无法执行撤销")
        if undo_status == UNDO_STATUS_UNDOING:
            raise HTTPException(status_code=400, detail="该工单正在撤销中, 请等待撤销完成")
        if undo_status == UNDO_STATUS_UNDONE:
            raise HTTPException(status_code=400, detail="该工单已完成撤销, 无需重复撤销")
        if not request_needs_undo(db, module, item):
            raise HTTPException(status_code=400, detail="该工单未成功下发设备配置, 无需撤销")

    if module == "ip_binding":
        servers = (
            _undo_target_objects(db, module, item)
            if action == "undo"
            else resolve_target_servers(item, db)
        )
        if not servers:
            raise HTTPException(
                status_code=400,
                detail=f"{target_hint(item, module)} 未匹配到DHCP服务器, 请检查设备清单(DHCP服务器)配置",
            )
        templates = executor.match_templates(db, "ip_binding", action)
        if not templates:
            raise HTTPException(
                status_code=400,
                detail=f"未匹配到可{action_label}的命令模板(申请类型=IP-MAC绑定 + 命令类型={action_label}), 请在命令模板中配置",
            )
        grouped_commands = []
        for server in servers:
            matched = [
                tpl
                for tpl in templates
                if not (tpl.model or "").strip() or tpl.model == (server.model or "")
            ]
            if not matched:
                continue
            commands = []
            for tpl in matched:
                # 预览只返回脱敏后的 command，绝不暴露含密码的 exec_command
                try:
                    rendered_list = executor.render_dhcp_commands(item, server, tpl)
                except template_dsl.TemplateDslError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail=f"命令模板渲染失败（安全校验未通过）：{exc}",
                    ) from exc
                for rendered in rendered_list:
                    commands.append(
                        {
                            "template_name": rendered["template_name"],
                            "command": rendered["command"],
                        }
                    )
            grouped_commands.append(
                {
                    "device_id": server.id,
                    "device_name": server.name,
                    "management_ip": server.ip_address,
                    "commands": commands,
                }
            )
        if not grouped_commands:
            raise HTTPException(
                status_code=400,
                detail="已匹配到DHCP服务器, 但命令模板设备型号与服务器型号不匹配, 未匹配到可执行命令",
            )
        primary = servers[0]
        return {
            "module": module,
            "item": request_dict(item, module, db),
            "dhcp_config": {
                "server_name": primary.name,
                "server_address": primary.ip_address,
                "server_user": primary.login_user,
                "campus": primary.campus,
                "scope_id": item.scope_id,
                "server_count": len(servers),
            },
            "commands": grouped_commands,
        }

    target_devices = (
        _undo_target_objects(db, module, item)
        if action == "undo"
        else resolve_target_devices(item, db)
    )
    if not target_devices:
        raise HTTPException(
            status_code=400,
            detail=f"{target_hint(item, module)} 未匹配到任何设备, 请检查设备清单的楼栋标签与业务类型配置",
        )
    try:
        if module == "mac_whitelist":
            commands = executor.render_commands_for_mac(item, target_devices, db, action)
            model_label = "MAC白名单"
        else:
            commands = executor.render_commands_for_intl(item, target_devices, db, action)
            model_label = "国际网权限"
    except template_dsl.TemplateDslError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"命令模板渲染失败（安全校验未通过）：{exc}",
        ) from exc

    if not commands or all(not item_commands["commands"] for item_commands in commands):
        templates = executor.match_templates(db, module, action)
        if not templates:
            raise HTTPException(
                status_code=400,
                detail=f"未匹配到可{action_label}的命令模板(申请类型={model_label} + 命令类型={action_label}), 请在命令模板中配置",
            )
        model_set = {tpl.model for tpl in templates if (tpl.model or "").strip()}
        brand_set = {device.brand_model for device in target_devices if device.brand_model}
        raise HTTPException(
            status_code=400,
            detail=(
                f"命令模板设备型号({', '.join(sorted(model_set)) or '-'})与匹配设备型号"
                f"({', '.join(sorted(brand_set)) or '-'})不一致, 请核对命令模板的'设备型号'与设备清单的'品牌型号'"
            ),
        )

    return {
        "module": module,
        "item": request_dict(item, module, db),
        "action": action,
        "target_devices": [
            {
                "id": device.id,
                "name": device.name,
                "management_ip": device.management_ip,
                "device_type": device.device_type,
                "brand_model": device.brand_model,
            }
            for device in target_devices
        ],
        "commands": commands,
    }


def do_deploy(
    db: Session, module: str, item_id: int, user: User, *, retry_only: bool = False
) -> dict[str, Any]:
    """提交下发任务：条件 UPDATE 原子占用工单状态，生成任务快照并投递后台执行。

    - approved：按当前工单解析全部目标；
    - failed：若最近一次下发任务存在失败目标，仅克隆失败目标重试（已成功目标不重复执行）；
    - 工单状态在事务内先变为 deploying，并发点击/审批自动下发只有一个能成功。
    """
    label = MODULE_LABELS[module]
    item = get_request_or_404(db, module, item_id)
    if retry_only and item.status != "failed":
        raise HTTPException(status_code=400, detail="记录不存在或状态非下发失败")
    undo_status = (item.undo_status or "").strip()
    if undo_status:
        # 工单一旦进入撤销流程（撤销中 / 已撤销 / 撤销失败）均不允许重新下发
        raise HTTPException(
            status_code=400,
            detail="该工单已执行撤销流程，不允许重新下发；如需重新开通请新建申请",
        )
    if item.status not in DEPLOY_ALLOWED_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"当前状态「{request_display_status(item)}」不允许下发（仅待下发或下发失败状态）",
        )

    retry_from = None
    if item.status == "failed":
        candidate = latest_deploy_task(db, module, item.id)
        if candidate is not None and any(t.status == "failed" for t in candidate.targets):
            retry_from = candidate

    model = MODULE_MODELS[module]
    # 原子占用工单状态：approved/failed -> deploying，同时要求未进入撤销流程，防止与撤销并发
    claimed = (
        db.query(model)
        .filter(
            model.id == item_id,
            model.status.in_(DEPLOY_ALLOWED_STATUSES),
            model.undo_status == UNDO_STATUS_NONE,
        )
        .update(
            {model.status: "deploying", model.deploy_message: ""},
            synchronize_session=False,
        )
    )
    if claimed != 1:
        db.rollback()
        raise HTTPException(status_code=400, detail="工单状态已变化，请刷新后重试")
    try:
        task = create_deploy_task(
            db, module, item, user, action="deploy", retry_from=retry_from
        )
        db.commit()
    except Exception:
        # 目标解析失败或任务创建失败时回滚工单状态，保持原状态可再次操作
        db.rollback()
        raise

    db.refresh(item)
    retry_note = f"（仅重试失败目标，第 {task.attempt} 次尝试）" if retry_from else ""
    audit(
        user,
        "deploy",
        module,
        f"{label}下发任务 #{task.id} 已提交{retry_note}: {_summary(item, module)}",
    )
    task = dispatch_task(db, task)
    db.refresh(item)
    if task is not None and task.status in ("failed", "partial") and item.status != "deploying":
        message = task.message or "下发任务派发失败"
        return {
            "message": message,
            "status": "failed",
            "task_id": task.id,
            "task": network_deploy_task_dict(task, with_targets=True),
            "results": [],
        }
    message = "已提交下发任务" + retry_note
    if task is not None and task.status == "success":
        message = task.message or "下发成功"
    return {
        "message": message,
        "status": item.status,
        "task_id": task.id if task is not None else None,
        "task": network_deploy_task_dict(task, with_targets=True) if task is not None else None,
        "results": [],
    }


def retry_deploy(db: Session, module: str, item_id: int, user: User) -> dict[str, Any]:
    """重试下发失败工单：只重试最近一次任务的失败目标。"""
    return do_deploy(db, module, item_id, user, retry_only=True)


# ------------------------------------------------------------------ 撤销 ----


def undo_request(db: Session, module: str, item_id: int, user: User) -> dict[str, Any]:
    """独立撤销工单：提交后台撤销任务，成功后工单才允许删除。

    仅实际成功下发过设备配置的工单可执行撤销；撤销成功后工单保持原状态并由
    undo_status=undone 标记，不允许再次下发，只能查看日志或删除。
    """
    label = MODULE_LABELS[module]
    item = get_request_or_404(db, module, item_id)
    undo_status = (item.undo_status or "").strip()
    if item.status == "deploying":
        raise HTTPException(
            status_code=400, detail="该工单正在下发中, 请等待下发完成后再执行撤销"
        )
    if undo_status == UNDO_STATUS_UNDOING:
        raise HTTPException(status_code=400, detail="该工单正在撤销中, 请等待撤销完成")
    if undo_status == UNDO_STATUS_UNDONE:
        raise HTTPException(status_code=400, detail="该工单已完成撤销, 无需重复操作")
    if not request_needs_undo(db, module, item):
        raise HTTPException(status_code=400, detail="该工单未成功下发设备配置, 无需撤销")

    retry_from = _undo_retry_source(db, module, item)
    model = MODULE_MODELS[module]
    # 原子占用撤销状态，防止并发重复提交撤销任务
    claimed = (
        db.query(model)
        .filter(
            model.id == item_id,
            model.undo_status.in_(("", UNDO_STATUS_FAILED)),
            model.status != "deploying",
        )
        .update(
            {model.undo_status: UNDO_STATUS_UNDOING, model.undo_task_id: None},
            synchronize_session=False,
        )
    )
    if claimed != 1:
        db.rollback()
        raise HTTPException(status_code=400, detail="工单状态已变化，请刷新后重试")
    try:
        task = create_deploy_task(
            db, module, item, user, action="undo", retry_from=retry_from
        )
        db.query(model).filter(model.id == item_id).update(
            {model.undo_task_id: task.id}, synchronize_session=False
        )
        db.commit()
    except Exception:
        # 目标解析失败或任务创建失败时回滚撤销状态，保持原状态可再次操作
        db.rollback()
        raise

    db.refresh(item)
    retry_note = f"（仅重试失败目标，第 {task.attempt} 次尝试）" if retry_from else ""
    audit(
        user,
        "undo",
        module,
        f"{label}撤销任务 #{task.id} 已提交{retry_note}: {_summary(item, module)}",
    )
    task = dispatch_task(db, task)
    db.refresh(item)
    if (
        task is not None
        and task.status in ("failed", "partial")
        and (item.undo_status or "") != UNDO_STATUS_UNDOING
    ):
        return {
            "message": task.message or "撤销任务派发失败",
            "status": item.undo_status or item.status,
            "undo_status": item.undo_status or "",
            "task_id": task.id,
            "task": network_deploy_task_dict(task, with_targets=True),
            "results": [],
        }
    message = "已提交撤销任务" + retry_note
    if task is not None and task.status == "success":
        message = task.message or "撤销成功"
    return {
        "message": message,
        "status": item.undo_status or item.status,
        "undo_status": item.undo_status or "",
        "task_id": task.id if task is not None else None,
        "task": network_deploy_task_dict(task, with_targets=True) if task is not None else None,
        "results": [],
    }


# ------------------------------------------------------------------ 删除 ----


def delete_request(db: Session, module: str, item_id: int, user: User) -> dict[str, Any]:
    """删除工单：不自动触发撤销，必须先成功执行独立撤销后才允许删除。"""
    label = MODULE_LABELS[module]
    item = get_request_or_404(db, module, item_id)
    if item.status == "deploying":
        raise HTTPException(
            status_code=400, detail="该工单正在下发中, 请等待下发完成后再删除"
        )
    if (item.undo_status or "") == UNDO_STATUS_UNDOING:
        raise HTTPException(
            status_code=400, detail="该工单正在撤销中, 请等待撤销完成后再删除"
        )
    if request_needs_undo(db, module, item):
        raise HTTPException(
            status_code=400, detail="该工单尚未完成撤销, 请先执行撤销并等待成功后再删除"
        )
    summary = _summary(item, module)
    db.delete(item)
    db.commit()
    audit(user, "delete", module, f"删除{label}工单: {summary}")
    return {"message": "删除成功", "undo_task_id": None}


def batch_delete_requests(db: Session, module: str, ids: list[int], user: User) -> dict[str, Any]:
    label = MODULE_LABELS[module]
    model = MODULE_MODELS[module]
    items = db.query(model).filter(model.id.in_(ids)).all() if ids else []
    if any(item.status == "deploying" for item in items):
        raise HTTPException(
            status_code=400, detail="选中工单中包含正在下发中的工单, 请等待下发完成后再删除"
        )
    if any((item.undo_status or "") == UNDO_STATUS_UNDOING for item in items):
        raise HTTPException(
            status_code=400, detail="选中工单中包含正在撤销中的工单, 请等待撤销完成后再删除"
        )
    if any(request_needs_undo(db, module, item) for item in items):
        raise HTTPException(
            status_code=400, detail="选中工单中包含尚未完成撤销的工单, 请先逐条完成撤销"
        )
    summaries: list[str] = []
    for item in items:
        summaries.append(_summary(item, module))
        db.delete(item)
    db.commit()
    detail = (
        f"批量删除{label}工单 {len(summaries)} 条: "
        f"{', '.join(summaries[:10])}{'...' if len(summaries) > 10 else ''}"
    )
    audit(user, "delete", module, detail)
    return {
        "message": f"已删除 {len(summaries)} 条",
        "deleted": len(summaries),
        "undo_task_ids": [],
    }


def can_view_request(user: User, item) -> bool:
    return can_view_all(user) or item.applicant_id == user.id


def auto_deploy_response(db: Session, module: str, item, user: User) -> dict[str, Any]:
    """审批/下发确认关闭时，提交或审批通过后自动提交后台下发任务。"""
    if item.status == "approved" and not deploy_confirm_enabled(db, module):
        try:
            result = do_deploy(db, module, item.id, user)
            status = result.get("status", item.status)
            task_id = result.get("task_id")
            if status == "failed":
                return {
                    "auto_deployed": False,
                    "deploy_status": "failed",
                    "status": status,
                    "task_id": task_id,
                    "message": f"已提交, 但自动下发失败: {result.get('message') or ''}",
                }
            suffix = f"(任务 #{task_id})" if task_id else ""
            return {
                "auto_deployed": True,
                "deploy_status": status,
                "status": status,
                "task_id": task_id,
                "message": f"审批流程已关闭, 已自动提交下发任务{suffix}",
            }
        except HTTPException as exc:
            return {
                "auto_deployed": False,
                "deploy_status": "failed",
                "status": item.status,
                "message": f"已提交, 但自动下发失败: {exc.detail}",
            }
        except Exception as exc:  # noqa: BLE001 - 自动下发失败不能影响工单提交结果
            return {
                "auto_deployed": False,
                "deploy_status": "failed",
                "status": item.status,
                "message": f"已提交, 但自动下发失败({type(exc).__name__}): {exc}",
            }
    return {}
