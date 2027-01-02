"""业务工单数据导出：设备 / DHCP 台账导入导出与三类工单 Excel 导出的业务逻辑。

路由层负责文件解析与 StreamingResponse；本模块负责逐行业务校验与数据组装。
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

from sqlalchemy.orm import Session

from app.core.crypto import encrypt_value
from app.core.timeutil import format_local
from app.models import (
    DhcpServer,
    InternationalRequest,
    IpBinding,
    MacWhitelist,
    NetworkDevice,
    User,
)
from app.services.network.audit import audit
from app.services.network.status_labels import request_display_status
from app.services.network.workflow import IP_PATTERN

SPLIT_PATTERN = re.compile(r"[,;；、]")


def _value(row: dict[str, Any], *keys: str, default: str = "") -> str:
    for key in keys:
        if key in row and row[key] is not None:
            text = str(row[key]).strip()
            if text:
                return text
    return default


def _split_list(raw: str) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in SPLIT_PATTERN.split(raw) if part.strip()]


def _result(success: int, errors: list[dict[str, Any]]) -> dict[str, Any]:
    return {"success_count": success, "error_count": len(errors), "errors": errors}


# ------------------------------------------------------------------ 网络设备 ----


def import_devices(rows: list[dict[str, Any]], db: Session, user: User) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    success = 0
    seen_ips: set[str] = set()
    for index, row in enumerate(rows, start=2):
        row_errors: list[str] = []
        name = _value(row, "设备名称", "name")
        ip = _value(row, "管理IP", "management_ip")
        device_type = _value(row, "业务类型", "设备类型", "device_type")
        login_user = _value(row, "登录账号", "login_user")
        password = _value(row, "登录密码", "login_password")
        enable_password = _value(row, "特权密码", "enable_password")
        brand = _value(row, "品牌型号", "brand_model")
        protocol = (_value(row, "协议", "protocol", default="ssh") or "ssh").strip().lower()

        if not name:
            row_errors.append("设备名称为空")
        if not ip:
            row_errors.append("管理IP为空")
        if not device_type:
            row_errors.append("业务类型为空")
        # 登录账号 / 登录密码 / 特权密码均为可选项，支持无凭据设备
        if password == "******":
            row_errors.append("登录密码为脱敏值, 请填写真实密码后再导入")
        if enable_password == "******":
            row_errors.append("特权密码为脱敏值, 请填写真实密码后再导入")
        if not brand:
            row_errors.append("品牌型号为空")
        if protocol not in ("ssh", "telnet"):
            row_errors.append("协议只能是 ssh 或 telnet")
        if ip and (ip in seen_ips or db.query(NetworkDevice).filter(NetworkDevice.management_ip == ip).first()):
            row_errors.append(f"管理IP {ip} 已存在")
        default_port = "23" if protocol == "telnet" else "22"
        try:
            ssh_port = int(
                _value(row, "端口", "SSH端口", "port", "ssh_port", default=default_port)
                or default_port
            )
            if ssh_port < 1 or ssh_port > 65535:
                raise ValueError
        except ValueError:
            row_errors.append("端口必须是 1-65535 的整数")
            ssh_port = int(default_port)

        if row_errors:
            errors.append({"row": index, "errors": row_errors, "data": row})
            continue

        db.add(
            NetworkDevice(
                name=name,
                management_ip=ip,
                protocol=protocol,
                ssh_port=ssh_port,
                login_user=login_user,
                login_password_enc=encrypt_value(password),
                enable_password_enc=encrypt_value(enable_password),
                device_type=device_type,
                brand_model=brand,
                location_tags=_split_list(_value(row, "位置标签", "楼栋/位置", "location_tags")),
                wifi_names=[
                    part.strip()[:128]
                    for part in _split_list(
                        _value(row, "WiFi名称", "WIFI名称", "wifi_names", "wifi_name")
                    )
                    if part.strip()
                ],
                description=_value(row, "描述", "备注", "description"),
            )
        )
        seen_ips.add(ip)
        success += 1

    if success:
        db.commit()
        audit(user, "import", "network_device", f"导入网络设备: 成功{success}条, 失败{len(errors)}条")
    return _result(success, errors)


def export_devices(db: Session, keyword: str | None, device_type: str | None, user: User):
    query = db.query(NetworkDevice)
    if keyword:
        query = query.filter(
            NetworkDevice.name.contains(keyword) | NetworkDevice.management_ip.contains(keyword)
        )
    if device_type:
        query = query.filter(NetworkDevice.device_type == device_type)
    devices = query.order_by(NetworkDevice.id).all()
    headers = [
        "设备名称",
        "管理IP",
        "协议",
        "端口",
        "登录账号",
        "登录密码",
        "特权密码",
        "业务类型",
        "品牌型号",
        "楼栋/位置",
        "WiFi名称",
        "备注",
    ]
    rows = [
        [
            device.name,
            device.management_ip,
            device.protocol or "ssh",
            device.ssh_port,
            device.login_user,
            "******" if device.login_password_enc else "",
            "******" if device.enable_password_enc else "",
            device.device_type,
            device.brand_model or "",
            ",".join(device.location_tags or []),
            ",".join(device.wifi_names or []),
            device.description or "",
        ]
        for device in devices
    ]
    audit(user, "export", "network_device", "导出网络设备清单")
    return "网络设备清单", headers, rows


# ---------------------------------------------------------------- DHCP 服务器 ----


def import_dhcp_servers(rows: list[dict[str, Any]], db: Session, user: User) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    success = 0
    seen_names: set[str] = set()
    for index, row in enumerate(rows, start=2):
        row_errors: list[str] = []
        name = _value(row, "名称", "name")
        ip = _value(row, "IP地址", "ip")
        login_user = _value(row, "登录账号", "login_user")
        password = _value(row, "登录密码", "login_password")
        model = _value(row, "设备型号", "model")
        biz_type = _value(row, "业务类型", "biz_type")
        campus = _value(row, "所属园区", "campus")
        subnets = _split_list(_value(row, "网段掩码", "subnets"))

        if not name:
            row_errors.append("名称为空")
        if not IP_PATTERN.match(ip):
            row_errors.append(f"IP地址格式不正确: {ip}")
        if not login_user:
            row_errors.append("登录账号为空")
        if not password:
            row_errors.append("登录密码为空")
        elif password == "******":
            row_errors.append("登录密码为脱敏值, 请填写真实密码后再导入")
        if not model:
            row_errors.append("设备型号为空")
        if not biz_type:
            row_errors.append("业务类型为空")
        if not campus:
            row_errors.append("所属园区为空")
        if not subnets:
            row_errors.append("网段掩码为空(至少填一个, 如 192.168.1.0/24)")
        for subnet in subnets:
            try:
                ipaddress.ip_network(subnet, strict=False)
            except ValueError:
                row_errors.append(f"网段格式不正确: {subnet}(应如 192.168.1.0/24)")
        if name and (name in seen_names or db.query(DhcpServer).filter(DhcpServer.name == name).first()):
            row_errors.append(f"名称 {name} 已存在")

        if row_errors:
            errors.append({"row": index, "errors": row_errors, "data": row})
            continue

        db.add(
            DhcpServer(
                name=name,
                ip_address=ip,
                login_user=login_user,
                login_password_enc=encrypt_value(password),
                model=model,
                biz_type=biz_type,
                campus=campus,
                subnets=subnets,
                description=_value(row, "备注", "description"),
            )
        )
        seen_names.add(name)
        success += 1

    if success:
        db.commit()
        audit(user, "import", "dhcp_server", f"导入DHCP服务器: 成功{success}条, 失败{len(errors)}条")
    return _result(success, errors)


def export_dhcp_servers(db: Session, user: User):
    servers = db.query(DhcpServer).order_by(DhcpServer.id).all()
    headers = ["ID", "名称", "IP地址", "登录账号", "登录密码", "设备型号", "业务类型", "所属园区", "网段掩码", "备注"]
    rows = [
        [
            server.id,
            server.name,
            server.ip_address,
            server.login_user,
            "******" if server.login_password_enc else "",
            server.model or "",
            server.biz_type or "",
            server.campus or "",
            ",".join(server.subnets or []),
            server.description or "",
        ]
        for server in servers
    ]
    audit(user, "export", "dhcp_server", "导出DHCP服务器清单")
    return "DHCP服务器清单", headers, rows


# ---------------------------------------------------------------- MAC 白名单 ----


def export_mac_whitelist(
    db: Session, status: str | None, keyword: str | None, user: User
):
    query = db.query(MacWhitelist)
    if status:
        query = query.filter(MacWhitelist.status == status)
    if keyword:
        query = query.filter(
            MacWhitelist.mac_address.contains(keyword)
            | MacWhitelist.user_name.contains(keyword)
        )
    items = query.order_by(MacWhitelist.id).all()
    headers = ["ID", "MAC地址", "使用人", "业务类型", "楼栋/位置", "WiFi名称", "事由", "状态", "申请人", "提交时间"]
    rows = [
        [
            item.id,
            item.mac_address,
            item.user_name,
            item.biz_type or "",
            ",".join(item.locations or []),
            item.wifi_name or "",
            item.reason or "",
            # 导出状态统一为中文（含已撤销 / 撤销失败等独立撤销状态）
            request_display_status(item),
            item.applicant_name or "",
            format_local(item.created_at, "%Y-%m-%d %H:%M:%S %z"),
        ]
        for item in items
    ]
    audit(user, "export", "mac_whitelist", "导出MAC白名单")
    return "MAC白名单", headers, rows


# ---------------------------------------------------------------- IP-MAC 绑定 ----


def export_ip_bindings(
    db: Session, status: str | None, keyword: str | None, user: User
):
    query = db.query(IpBinding)
    if status:
        query = query.filter(IpBinding.status == status)
    if keyword:
        query = query.filter(
            IpBinding.ip_address.contains(keyword)
            | IpBinding.mac_address.contains(keyword)
            | IpBinding.user_name.contains(keyword)
        )
    items = query.order_by(IpBinding.id).all()
    headers = ["ID", "IP地址", "MAC地址", "使用人", "业务类型", "所属园区", "Scope ID", "DHCP服务器", "事由", "状态", "提交时间"]
    rows = [
        [
            item.id,
            item.ip_address,
            item.mac_address,
            item.user_name,
            item.biz_type or "",
            item.campus or "",
            item.scope_id or "",
            item.dhcp_server.name if item.dhcp_server else "",
            item.reason or "",
            request_display_status(item),
            format_local(item.created_at, "%Y-%m-%d %H:%M:%S %z"),
        ]
        for item in items
    ]
    audit(user, "export", "ip_binding", "导出IP-MAC绑定")
    return "IP-MAC绑定", headers, rows


# ---------------------------------------------------------------- 国际网权限 ----


def export_international(
    db: Session, status: str | None, keyword: str | None, user: User
):
    query = db.query(InternationalRequest)
    if status:
        query = query.filter(InternationalRequest.status == status)
    if keyword:
        query = query.filter(
            InternationalRequest.mac_address.contains(keyword)
            | InternationalRequest.reason.contains(keyword)
        )
    items = query.order_by(InternationalRequest.id).all()
    headers = ["ID", "MAC地址", "业务类型", "楼栋/位置", "WiFi名称", "事由", "状态", "申请人", "提交时间"]
    rows = [
        [
            item.id,
            item.mac_address,
            item.biz_type or "",
            ",".join(item.locations or []),
            item.wifi_name or "",
            item.reason or "",
            request_display_status(item),
            item.applicant_name or "",
            format_local(item.created_at, "%Y-%m-%d %H:%M:%S %z"),
        ]
        for item in items
    ]
    audit(user, "export", "international", "导出国际网权限申请")
    return "国际网权限", headers, rows
