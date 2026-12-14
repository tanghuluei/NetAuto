"""业务工单核心流程：校验、序列化、目标解析、审批、下发、撤销、删除。

三类工单共用同一套流程，仅字段与目标资源不同：
- MAC 白名单 / 国际网权限：按 楼栋/位置 + 业务类型 匹配 network_devices，走 SSH 下发
- IP-MAC 绑定：按 园区 + 业务类型 匹配 dhcp_servers，走 PowerShell DHCP 保留下发
"""

from __future__ import annotations

import datetime
import ipaddress
import re
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.api.serializers import iso
from app.models import (
    DhcpServer,
    InternationalRequest,
    IpBinding,
    MacWhitelist,
    NetworkDevice,
    User,
)
from app.services.network import executor
from app.services.network.audit import audit
from app.services.network.config import can_view_all, deploy_confirm_enabled, initial_status
from app.services.network.mac_utils import MAC_FORMAT_HINT, is_valid_mac, normalize_mac

IP_PATTERN = re.compile(
    r"^((25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(25[0-5]|2[0-4]\d|[01]?\d\d?)$"
)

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

ACTIVE_STATUSES = ("pending", "approved", "deployed")
ALLOWED_DEPLOY_STATUSES = ("approved", "failed")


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


def request_dict(item, module: str) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": item.id,
        "module": module,
        "status": item.status,
        "reason": item.reason or "",
        "applicant_id": item.applicant_id,
        "applicant_name": item.applicant_name or "",
        "approver_id": item.approver_id,
        "approver_name": item.approver_name or "",
        "approval_comment": item.approval_comment or "",
        "approved_at": iso(item.approved_at),
        "deploy_log": item.deploy_log or [],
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


# -------------------------------------------------------------- 校验与解析 ----


def validate_mac(raw: str) -> str:
    value = (raw or "").strip()
    if not is_valid_mac(value):
        raise HTTPException(
            status_code=400, detail=f"MAC地址格式不正确: {value}。{MAC_FORMAT_HINT}"
        )
    return normalize_mac(value)


def validate_required(value: str | None, label: str) -> str:
    text = (value or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail=f"{label}为必填项")
    return text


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


def resolve_scope(
    db: Session, ip: str, campus: str, biz_type: str | None = None
) -> tuple[DhcpServer | None, str | None]:
    """根据 IP、园区与业务类型匹配 DHCP 服务器与网段（Scope ID）。"""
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


def resolve_target_devices(item, db: Session) -> list[NetworkDevice]:
    """按 楼栋/位置 + 业务类型 匹配网络设备（并集去重）。"""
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
    applicant = display_name(user)

    if module == "mac_whitelist":
        mac = validate_mac(payload.mac_address)
        user_name = validate_required(payload.user_name, "使用人")
        biz_type = validate_required(payload.biz_type, "业务类型")
        wifi_name = validate_required(payload.wifi_name, "WiFi名称")
        locations = validate_locations(db, payload.locations)
        existing = (
            db.query(MacWhitelist)
            .filter(
                MacWhitelist.mac_address == mac,
                MacWhitelist.status.in_(ACTIVE_STATUSES),
            )
            .first()
        )
        if existing:
            raise HTTPException(
                status_code=400,
                detail=f"MAC地址 {mac} 已存在且状态为 {existing.status}",
            )
        item = MacWhitelist(
            mac_address=mac,
            user_name=user_name,
            biz_type=biz_type,
            locations=locations,
            wifi_name=wifi_name,
            reason=payload.reason or "",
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
        user_name = validate_required(payload.user_name, "使用人")
        server, scope_id = resolve_scope(db, ip, campus, biz_type)
        if server is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"IP {ip} 在园区「{campus}」+ 业务类型「{biz_type}」的DHCP服务器网段中"
                    f"未匹配到对应Scope, 请检查IP、园区或业务类型是否正确"
                ),
            )
        ip_exists = (
            db.query(IpBinding)
            .filter(IpBinding.ip_address == ip, IpBinding.status.in_(ACTIVE_STATUSES))
            .first()
        )
        if ip_exists:
            raise HTTPException(
                status_code=400,
                detail=f"IP地址 {ip} 已被绑定（MAC: {ip_exists.mac_address}, 状态: {ip_exists.status}）",
            )
        mac_exists = (
            db.query(IpBinding)
            .filter(IpBinding.mac_address == mac, IpBinding.status.in_(ACTIVE_STATUSES))
            .first()
        )
        if mac_exists:
            raise HTTPException(
                status_code=400,
                detail=f"MAC地址 {mac} 已绑定IP {mac_exists.ip_address}（状态: {mac_exists.status}）",
            )
        item = IpBinding(
            ip_address=ip,
            mac_address=mac,
            user_name=user_name,
            biz_type=biz_type,
            campus=campus,
            scope_id=scope_id or "",
            dhcp_server_id=server.id,
            reason=payload.reason or "",
            applicant_id=user.id,
            applicant_name=applicant,
            status=status,
        )
        summary = f"{ip} <-> {mac}, 园区:{campus}, DHCP:{server.name}, Scope:{scope_id}"

    else:
        mac = validate_mac(payload.mac_address)
        biz_type = validate_required(payload.biz_type, "业务类型")
        wifi_name = validate_required(payload.wifi_name, "WiFi名称")
        locations = validate_locations(db, payload.locations)
        item = InternationalRequest(
            mac_address=mac,
            biz_type=biz_type,
            locations=locations,
            wifi_name=wifi_name,
            reason=payload.reason or "",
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
        item.id,
        f"提交{label}申请: {summary}, 状态: {item.status}",
    )
    return item


def update_request(db: Session, module: str, item, payload, user: User):
    """仅 rejected 工单可编辑；保存后重新进入审批/待下发流程。"""
    label = MODULE_LABELS[module]
    if item.status != "rejected":
        raise HTTPException(status_code=400, detail="仅被驳回的申请单可以编辑")
    if user.role != "admin" and item.applicant_id != user.id:
        raise HTTPException(status_code=403, detail="仅申请人本人可以编辑被驳回的申请单")

    data = payload.model_dump(exclude_unset=True)

    if module == "mac_whitelist":
        if "mac_address" in data:
            item.mac_address = validate_mac(data["mac_address"])
        if "user_name" in data:
            item.user_name = validate_required(data["user_name"], "使用人")
        if "biz_type" in data:
            item.biz_type = validate_required(data["biz_type"], "业务类型")
        if "locations" in data:
            item.locations = validate_locations(db, data["locations"])
        if "wifi_name" in data:
            item.wifi_name = validate_required(data["wifi_name"], "WiFi名称")
        if "reason" in data:
            item.reason = data["reason"] or ""
        conflict = (
            db.query(MacWhitelist)
            .filter(
                MacWhitelist.id != item.id,
                MacWhitelist.mac_address == item.mac_address,
                MacWhitelist.status.in_(ACTIVE_STATUSES),
            )
            .first()
        )
        if conflict:
            raise HTTPException(
                status_code=400,
                detail=f"MAC地址 {item.mac_address} 已存在且状态为 {conflict.status}",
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
                    f"未匹配到对应Scope, 请检查IP、园区或业务类型是否正确"
                ),
            )
        ip_conflict = (
            db.query(IpBinding)
            .filter(
                IpBinding.id != item.id,
                IpBinding.ip_address == ip,
                IpBinding.status.in_(ACTIVE_STATUSES),
            )
            .first()
        )
        if ip_conflict:
            raise HTTPException(
                status_code=400,
                detail=f"IP地址 {ip} 已被其他工单绑定（MAC: {ip_conflict.mac_address}, 状态: {ip_conflict.status}）",
            )
        mac_conflict = (
            db.query(IpBinding)
            .filter(
                IpBinding.id != item.id,
                IpBinding.mac_address == mac,
                IpBinding.status.in_(ACTIVE_STATUSES),
            )
            .first()
        )
        if mac_conflict:
            raise HTTPException(
                status_code=400,
                detail=f"MAC地址 {mac} 已绑定其他IP {mac_conflict.ip_address}（状态: {mac_conflict.status}）",
            )
        item.ip_address = ip
        item.mac_address = mac
        item.campus = campus
        item.biz_type = biz_type
        item.scope_id = scope_id or ""
        item.dhcp_server_id = server.id
        if "user_name" in data:
            item.user_name = validate_required(data["user_name"], "使用人")
        if "reason" in data:
            item.reason = data["reason"] or ""
        summary = f"{ip} <-> {mac}"

    else:
        if "mac_address" in data:
            item.mac_address = validate_mac(data["mac_address"])
        if "biz_type" in data:
            item.biz_type = validate_required(data["biz_type"], "业务类型")
        if "locations" in data:
            item.locations = validate_locations(db, data["locations"])
        if "wifi_name" in data:
            item.wifi_name = validate_required(data["wifi_name"], "WiFi名称")
        if "reason" in data:
            item.reason = data["reason"] or ""
        summary = f"{item.mac_address}"

    item.status = initial_status(db, module)
    item.approval_comment = ""
    item.approver_id = None
    item.approver_name = ""
    item.approved_at = None
    db.commit()
    db.refresh(item)
    audit(user, "update", module, item.id, f"编辑被驳回的{label}申请: {summary}, 重新提交审批")
    return item


# ------------------------------------------------------------------ 审批 ----


def approve_request(db: Session, module: str, item, approved: bool, comment: str | None, user: User):
    label = MODULE_LABELS[module]
    if item.status != "pending":
        raise HTTPException(status_code=400, detail="该记录不在待审批状态")

    if approved:
        item.status = "approved"
        action = "approve"
        action_text = "审批通过"
    else:
        item.status = "rejected"
        action = "reject"
        action_text = "审批驳回"

    item.approver_id = user.id
    item.approver_name = display_name(user)
    item.approval_comment = comment or ""
    item.approved_at = datetime.datetime.now(datetime.timezone.utc)
    db.commit()
    db.refresh(item)
    audit(
        user,
        action,
        module,
        item.id,
        f"{label}{action_text}: {_summary(item, module)}, 意见: {comment or '无'}",
    )
    return item


def _summary(item, module: str) -> str:
    if module == "ip_binding":
        return f"{item.ip_address} <-> {item.mac_address}"
    return item.mac_address


# -------------------------------------------------------------- 预览与下发 ----


def preview_request(db: Session, module: str, item_id: int) -> dict[str, Any]:
    item = get_request_or_404(db, module, item_id)

    if module == "ip_binding":
        servers = resolve_target_servers(item, db)
        if not servers:
            raise HTTPException(
                status_code=400,
                detail=f"{target_hint(item, module)} 未匹配到DHCP服务器, 请检查设备清单(DHCP服务器)配置",
            )
        templates = executor.match_templates(db, "ip_binding", "deploy")
        if not templates:
            raise HTTPException(
                status_code=400,
                detail="未匹配到可下发的命令模板(申请类型=IP-MAC绑定 + 命令类型=下发), 请检查命令模板配置",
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
                # 预览只返回脱敏后的 command，绝不能暴露含明文密码的 exec_command
                for rendered in executor.render_dhcp_commands(item, server, tpl):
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
                detail="已匹配到DHCP服务器, 但服务器设备型号与命令模板的设备型号不匹配, 未匹配到可执行命令",
            )
        primary = servers[0]
        return {
            "module": module,
            "item": request_dict(item, module),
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

    target_devices = resolve_target_devices(item, db)
    if not target_devices:
        raise HTTPException(
            status_code=400,
            detail=f"{target_hint(item, module)} 未匹配到任何设备, 请检查设备清单的楼栋标签与业务类型配置",
        )
    if module == "mac_whitelist":
        commands = executor.render_commands_for_mac(item, target_devices, db)
        model_label = "MAC白名单"
    else:
        commands = executor.render_commands_for_intl(item, target_devices, db)
        model_label = "国际网权限"

    if not commands or all(not item_commands["commands"] for item_commands in commands):
        templates = executor.match_templates(db, module, "deploy")
        if not templates:
            raise HTTPException(
                status_code=400,
                detail=f"未匹配到可下发的命令模板(申请类型={model_label} + 命令类型=下发), 请检查命令模板配置",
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
        "item": request_dict(item, module),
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


def do_deploy(db: Session, module: str, item_id: int, user: User) -> dict[str, Any]:
    label = MODULE_LABELS[module]
    item = get_request_or_404(db, module, item_id)
    if item.status not in ALLOWED_DEPLOY_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"当前状态 {item.status} 不可下发（需为待下发或下发失败状态）",
        )

    if module == "ip_binding":
        targets = resolve_target_servers(item, db)
        if not targets:
            raise HTTPException(
                status_code=400,
                detail=f"{target_hint(item, module)} 未匹配到DHCP服务器, 请检查设备清单(DHCP服务器)配置",
            )
        results = executor.execute_dhcp_deployment(
            item, targets, db, operator=display_name(user)
        )
        detail = f"IP绑定下发(DHCP保留@{','.join(server.name for server in targets)}): {item.ip_address} <-> {item.mac_address}"
    else:
        targets = resolve_target_devices(item, db)
        if not targets:
            raise HTTPException(status_code=400, detail="未找到目标设备")
        results = executor.execute_deployment(
            item, targets, module, db, operator=display_name(user)
        )
        detail = f"{label}下发: {_summary(item, module)}"

    # 空结果防御：无任何执行结果时视为下发失败，杜绝假"已生效"
    all_success = bool(results) and all(result["status"] == "success" for result in results)
    item.status = "deployed" if all_success else "failed"
    item.deploy_log = results
    db.commit()
    db.refresh(item)
    audit(user, "deploy", module, item.id, f"{detail}, 结果: {item.status}")
    return {"message": "下发完成", "status": item.status, "results": results}


def _execute_undo(db: Session, module: str, item, user: User) -> str:
    """删除已生效工单时下发撤销类命令（尽力而为，结果记系统日志 / 下发日志）。"""
    try:
        if module == "ip_binding":
            targets = resolve_target_servers(item, db)
            if not targets:
                return "撤销下发结果: 未匹配到DHCP服务器, 跳过撤销"
            results = executor.execute_dhcp_deployment(
                item, targets, db, operator=display_name(user), command_type="undo"
            )
        else:
            targets = resolve_target_devices(item, db)
            if not targets:
                return "撤销下发结果: 未匹配到设备, 跳过撤销"
            results = executor.execute_deployment(
                item, targets, module, db, operator=display_name(user), command_type="undo"
            )
        ok = bool(results) and all(result["status"] == "success" for result in results)
        note = f"撤销下发结果: {'成功' if ok else '失败'}({len(results)}条)"
        audit(user, "undo", module, item.id, f"{_summary(item, module)} {note}")
        return note
    except Exception as exc:
        return f"撤销下发结果: 异常({type(exc).__name__}: {exc})"


def delete_request(db: Session, module: str, item_id: int, user: User) -> dict[str, Any]:
    label = MODULE_LABELS[module]
    item = get_request_or_404(db, module, item_id)
    summary = _summary(item, module)
    undo_note = ""
    if item.status == "deployed":
        undo_note = _execute_undo(db, module, item, user)
    db.delete(item)
    db.commit()
    suffix = f" {undo_note}" if undo_note else ""
    audit(user, "delete", module, item_id, f"删除{label}工单: {summary}{suffix}")
    message = "删除成功" + (f" ({undo_note})" if undo_note else "")
    return {"message": message}


def batch_delete_requests(db: Session, module: str, ids: list[int], user: User) -> dict[str, Any]:
    label = MODULE_LABELS[module]
    model = MODULE_MODELS[module]
    items = db.query(model).filter(model.id.in_(ids)).all() if ids else []
    summaries: list[str] = []
    undo_notes: list[str] = []
    for item in items:
        summaries.append(_summary(item, module))
        if item.status == "deployed":
            undo_notes.append(f"{_summary(item, module)}: {_execute_undo(db, module, item, user)}")
        db.delete(item)
    db.commit()
    detail = (
        f"批量删除{label}工单 {len(summaries)} 条: "
        f"{', '.join(summaries[:10])}{'...' if len(summaries) > 10 else ''}"
    )
    if undo_notes:
        detail += "; 撤销下发: " + "; ".join(undo_notes[:5])
    audit(user, "delete", module, "", detail)
    message = f"已删除 {len(summaries)} 条"
    if undo_notes:
        message += f"({len(undo_notes)} 条已生效工单触发撤销下发)"
    return {"message": message, "deleted": len(summaries)}


def can_view_request(user: User, item) -> bool:
    return can_view_all(user) or item.applicant_id == user.id


def auto_deploy_response(db: Session, module: str, item, user: User) -> dict[str, Any]:
    """审批/下发确认关闭时，提交或审批后立即下发。"""
    if item.status == "approved" and not deploy_confirm_enabled(db, module):
        try:
            result = do_deploy(db, module, item.id, user)
            return {
                "auto_deployed": True,
                "deploy_status": result["status"],
                "status": result["status"],
                "message": f"审批已关闭, 已自动下发({result['status']})",
            }
        except HTTPException as exc:
            return {
                "auto_deployed": False,
                "deploy_status": "failed",
                "status": item.status,
                "message": f"已提交, 但自动下发失败: {exc.detail}",
            }
    return {}
