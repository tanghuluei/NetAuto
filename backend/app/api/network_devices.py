"""业务工单基础资料接口：网络设备、DHCP 服务器、命令模板。"""

import ipaddress

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.crypto import encrypt_value
from app.core.db import get_db
from app.core.deps import get_current_user, require_admin
from app.models import CommandTemplate, DhcpServer, NetworkDevice, User
from app.schemas_network import (
    CommandTemplatePayload,
    CommandTemplateUpdate,
    DhcpServerPayload,
    DhcpServerUpdate,
    NetworkDevicePayload,
    NetworkDeviceUpdate,
)
from app.services.network import template_dsl
from app.services.network.audit import audit
from app.services.network.workflow import (
    device_dict,
    dhcp_server_dict,
    template_dict,
)


def _clean_list(value: list[str] | None) -> list[str]:
    return [str(item).strip() for item in (value or []) if str(item).strip()]


def _clean_wifi_names(value: list[str] | None) -> list[str]:
    """清洗设备 WiFi 名称列表：去首尾空格、去空值、按原顺序去重并限制单个名称长度。"""
    names: list[str] = []
    seen: set[str] = set()
    for item in value or []:
        text = str(item).strip()
        if not text or text in seen:
            continue
        if len(text) > 128:
            raise HTTPException(status_code=400, detail="WiFi名称长度不能超过 128 个字符")
        try:
            template_dsl.validate_user_text(text, engine="cli", label="WiFi名称")
        except template_dsl.TemplateDslError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        seen.add(text)
        names.append(text)
    return names


def _validate_subnets(subnets: list[str]) -> list[str]:
    items = _clean_list(subnets)
    if not items:
        raise HTTPException(status_code=400, detail="网段掩码为必填项(如 192.168.1.0/24)")
    for subnet in items:
        try:
            ipaddress.ip_network(subnet, strict=False)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"网段格式不正确: {subnet}(应为 192.168.1.0/24 形式)",
            ) from exc
    return items


router = APIRouter(prefix="/network", tags=["业务工单-基础资料"])


# ---------------------------------------------------------------- 网络设备 ----


@router.get("/devices")
def list_devices(
    keyword: str = "",
    device_type: str = "",
    location: str = "",
    wifi_name: str = "",
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = db.query(NetworkDevice)
    if keyword:
        query = query.filter(
            NetworkDevice.name.contains(keyword)
            | NetworkDevice.management_ip.contains(keyword)
        )
    if device_type:
        query = query.filter(NetworkDevice.device_type == device_type)
    if location:
        query = query.filter(NetworkDevice.location_tags.contains(location))
    devices = query.order_by(NetworkDevice.id.desc()).all()
    if wifi_name:
        # 设备可维护多个 WiFi 名称，按精确名称筛选列表；在 Python 中过滤以兼容 SQLite / PostgreSQL JSON 列表
        target_wifi = wifi_name.strip()
        devices = [
            device
            for device in devices
            if any(str(name).strip() == target_wifi for name in (device.wifi_names or []))
        ]
    return [device_dict(device) for device in devices]


@router.get("/devices/locations")
def list_locations(
    db: Session = Depends(get_db), _: User = Depends(get_current_user)
):
    tags: set[str] = set()
    for (location_tags,) in db.query(NetworkDevice.location_tags).all():
        if location_tags:
            tags.update(location_tags)
    return sorted(tags)


@router.get("/devices/wifi-names")
def list_wifi_names(
    db: Session = Depends(get_db), _: User = Depends(get_current_user)
):
    """工单申请 WiFi 名称下拉选项：汇总设备清单中已填写的全部 WiFi 名称（去重排序）。"""
    names: set[str] = set()
    for (wifi_names,) in db.query(NetworkDevice.wifi_names).all():
        for name in wifi_names or []:
            text = str(name).strip()
            if text:
                names.add(text)
    return sorted(names)


@router.get("/devices/business-types")
def list_device_business_types(
    db: Session = Depends(get_db), _: User = Depends(get_current_user)
):
    rows = (
        db.query(NetworkDevice.device_type)
        .filter(NetworkDevice.device_type.isnot(None))
        .distinct()
        .all()
    )
    return {"business_types": sorted({row[0] for row in rows if row[0] and row[0].strip()})}


@router.post("/devices")
def create_device(
    payload: NetworkDevicePayload,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    tags = _clean_list(payload.location_tags)
    if not tags:
        raise HTTPException(
            status_code=400,
            detail="楼栋/位置标签为必填项, 请至少填写一个(业务下发将按该标签关联设备)",
        )
    device_type = (payload.device_type or "").strip()
    if not device_type:
        raise HTTPException(status_code=400, detail="业务类型为必填项")
    brand_model = (payload.brand_model or "").strip()
    if not brand_model:
        raise HTTPException(status_code=400, detail="设备型号为必填项")
    management_ip = (payload.management_ip or "").strip()
    if not management_ip:
        raise HTTPException(status_code=400, detail="管理IP为必填项")
    if db.query(NetworkDevice).filter(NetworkDevice.management_ip == management_ip).first():
        raise HTTPException(status_code=400, detail=f"管理IP {management_ip} 已存在")

    device = NetworkDevice(
        name=payload.name.strip(),
        management_ip=management_ip,
        protocol=payload.protocol or "ssh",
        ssh_port=payload.ssh_port,
        login_user=payload.login_user or "",
        login_password_enc=encrypt_value(payload.login_password),
        enable_password_enc=encrypt_value(payload.enable_password),
        device_type=device_type,
        brand_model=brand_model,
        location_tags=tags,
        wifi_names=_clean_wifi_names(payload.wifi_names),
        description=payload.description or "",
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    audit(
        user,
        "create",
        "network_device",
        f"创建网络设备: {device.name} ({device.management_ip})",
    )
    return {"id": device.id, "message": "设备创建成功"}


@router.put("/devices/{device_id}")
def update_device(
    device_id: int,
    payload: NetworkDeviceUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    device = db.get(NetworkDevice, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    data = payload.model_dump(exclude_unset=True)

    if "name" in data:
        device.name = (data["name"] or "").strip()
    if "management_ip" in data:
        management_ip = (data["management_ip"] or "").strip()
        if not management_ip:
            raise HTTPException(status_code=400, detail="管理IP为必填项")
        conflict = (
            db.query(NetworkDevice)
            .filter(
                NetworkDevice.id != device.id,
                NetworkDevice.management_ip == management_ip,
            )
            .first()
        )
        if conflict:
            raise HTTPException(status_code=400, detail=f"管理IP {management_ip} 已存在")
        device.management_ip = management_ip
    if "protocol" in data and data["protocol"]:
        device.protocol = data["protocol"]
    if "ssh_port" in data and data["ssh_port"] is not None:
        device.ssh_port = int(data["ssh_port"])
    if "login_user" in data:
        device.login_user = data["login_user"] or ""
    if data.get("login_password"):
        device.login_password_enc = encrypt_value(data["login_password"])
    if data.get("enable_password"):
        device.enable_password_enc = encrypt_value(data["enable_password"])
    if "device_type" in data:
        device.device_type = (data["device_type"] or "").strip()
        if not device.device_type:
            raise HTTPException(status_code=400, detail="业务类型为必填项")
    if "brand_model" in data:
        device.brand_model = (data["brand_model"] or "").strip()
        if not device.brand_model:
            raise HTTPException(status_code=400, detail="设备型号为必填项")
    if "location_tags" in data:
        tags = _clean_list(data.get("location_tags"))
        if not tags:
            raise HTTPException(status_code=400, detail="楼栋/位置标签为必填项, 请至少填写一个")
        device.location_tags = tags
    if "wifi_names" in data:
        device.wifi_names = _clean_wifi_names(data.get("wifi_names"))
    if "description" in data:
        device.description = data["description"] or ""

    db.commit()
    db.refresh(device)
    audit(
        user,
        "update",
        "network_device",
        f"更新网络设备: {device.name} ({device.management_ip})",
    )
    return {"message": "设备更新成功"}


@router.delete("/devices/{device_id}")
def delete_device(
    device_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    device = db.get(NetworkDevice, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    name, ip = device.name, device.management_ip
    db.delete(device)
    db.commit()
    audit(user, "delete", "network_device", f"删除网络设备: {name} ({ip})")
    return {"message": "设备删除成功"}


# ---------------------------------------------------------------- DHCP 服务器 ----


@router.get("/dhcp-servers")
def list_dhcp_servers(
    keyword: str = "",
    campus: str = "",
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = db.query(DhcpServer)
    if keyword:
        query = query.filter(
            DhcpServer.name.contains(keyword) | DhcpServer.ip_address.contains(keyword)
        )
    if campus:
        query = query.filter(DhcpServer.campus == campus)
    servers = query.order_by(DhcpServer.id.desc()).all()
    return [dhcp_server_dict(server) for server in servers]


@router.get("/dhcp-servers/campuses")
def list_campuses(
    db: Session = Depends(get_db), _: User = Depends(get_current_user)
):
    rows = (
        db.query(DhcpServer.campus)
        .filter(DhcpServer.campus.isnot(None))
        .distinct()
        .all()
    )
    return {"campuses": sorted({row[0] for row in rows if row[0]})}


@router.get("/dhcp-servers/business-types")
def list_dhcp_business_types(
    db: Session = Depends(get_db), _: User = Depends(get_current_user)
):
    rows = (
        db.query(DhcpServer.biz_type)
        .filter(DhcpServer.biz_type.isnot(None))
        .distinct()
        .all()
    )
    return {"business_types": sorted({row[0] for row in rows if row[0] and row[0].strip()})}


@router.post("/dhcp-servers")
def create_dhcp_server(
    payload: DhcpServerPayload,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    name = (payload.name or "").strip()
    ip = (payload.ip or "").strip()
    campus = (payload.campus or "").strip()
    model = (payload.model or "").strip()
    biz_type = (payload.biz_type or "").strip()
    subnets = _validate_subnets(payload.subnets)
    if not name or not ip:
        raise HTTPException(status_code=400, detail="名称和IP为必填项")
    if not campus:
        raise HTTPException(status_code=400, detail="所属园区为必填项")
    if not model:
        raise HTTPException(status_code=400, detail="设备型号为必填项")
    if not biz_type:
        raise HTTPException(status_code=400, detail="业务类型为必填项(用于IP绑定申请单按 园区+业务类型 匹配)")
    if db.query(DhcpServer).filter(DhcpServer.name == name).first():
        raise HTTPException(status_code=400, detail=f"名称 {name} 已存在")

    server = DhcpServer(
        name=name,
        ip_address=ip,
        login_user=payload.login_user or "",
        login_password_enc=encrypt_value(payload.login_password),
        model=model,
        biz_type=biz_type,
        campus=campus,
        subnets=subnets,
        description=payload.description or "",
    )
    db.add(server)
    db.commit()
    db.refresh(server)
    audit(
        user,
        "create",
        "dhcp_server",
        f"新增DHCP服务器: {name}({ip}) 园区:{campus} 网段:{','.join(subnets)}",
    )
    return {"id": server.id, "message": "DHCP服务器添加成功"}


@router.put("/dhcp-servers/{server_id}")
def update_dhcp_server(
    server_id: int,
    payload: DhcpServerUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    server = db.get(DhcpServer, server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="DHCP服务器不存在")
    data = payload.model_dump(exclude_unset=True)

    if "name" in data:
        name = (data["name"] or "").strip()
        conflict = (
            db.query(DhcpServer)
            .filter(DhcpServer.id != server.id, DhcpServer.name == name)
            .first()
        )
        if conflict:
            raise HTTPException(status_code=400, detail=f"名称 {name} 已存在")
        server.name = name
    if "ip" in data:
        server.ip_address = (data["ip"] or "").strip()
    if "login_user" in data:
        server.login_user = data["login_user"] or ""
    if data.get("login_password"):
        server.login_password_enc = encrypt_value(data["login_password"])
    if "model" in data:
        server.model = (data["model"] or "").strip()
    if "biz_type" in data:
        server.biz_type = (data["biz_type"] or "").strip()
    if "campus" in data:
        server.campus = (data["campus"] or "").strip()
    if "subnets" in data:
        server.subnets = _validate_subnets(data.get("subnets"))
    if "description" in data:
        server.description = data["description"] or ""

    db.commit()
    db.refresh(server)
    audit(
        user,
        "update",
        "dhcp_server",
        f"更新DHCP服务器: {server.name}({server.ip_address})",
    )
    return {"message": "DHCP服务器更新成功"}


@router.delete("/dhcp-servers/{server_id}")
def delete_dhcp_server(
    server_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    server = db.get(DhcpServer, server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="DHCP服务器不存在")
    name, ip = server.name, server.ip_address
    db.delete(server)
    db.commit()
    audit(user, "delete", "dhcp_server", f"删除DHCP服务器: {name}({ip})")
    return {"message": "DHCP服务器删除成功"}


# ---------------------------------------------------------------- 命令模板 ----

VALID_COMMAND_TYPES = {"deploy": "下发", "undo": "撤销"}
VALID_BUSINESS_TYPES = {"mac_whitelist", "ip_binding", "international"}
NETWORK_MAC_FORMATS = {"xxxx.xxxx.xxxx", "xxxx-xxxx-xxxx"}


def _validate_template_content(content: str | None, business_type: str) -> str:
    """保存命令模板前执行 DSL 语法与变量范围校验，拒绝旧版单花括号和非法占位符。"""
    text = content or ""
    try:
        template_dsl.validate_command_template(text, business_type)
    except template_dsl.TemplateDslError as exc:
        raise HTTPException(status_code=400, detail=f"模板内容校验失败：{exc}") from exc
    return text


def _normalize_mac_format(business_type: str, mac_format: str) -> str:
    # IP-MAC 绑定（DHCP）固定使用 12 位无分隔格式；网络设备仅支持思科/华为两种格式
    if business_type == "ip_binding":
        return "xxxxxxxxxxxx"
    if mac_format not in NETWORK_MAC_FORMATS:
        raise HTTPException(
            status_code=400,
            detail="MAC白名单/国际网权限的MAC格式仅支持: xxxx.xxxx.xxxx(思科) / xxxx-xxxx-xxxx(华为)",
        )
    return mac_format


@router.get("/command-templates")
def list_command_templates(
    device_type: str = "",
    business_type: str = "",
    q: str = "",
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = db.query(CommandTemplate)
    if device_type:
        query = query.filter(CommandTemplate.device_type == device_type)
    if business_type:
        query = query.filter(CommandTemplate.business_type == business_type)
    if q:
        term = f"%{q}%"
        query = query.filter(
            CommandTemplate.name.ilike(term)
            | CommandTemplate.description.ilike(term)
            | CommandTemplate.model.ilike(term)
        )
    templates = query.order_by(CommandTemplate.id.desc()).all()
    return [template_dict(template) for template in templates]


@router.post("/command-templates")
def create_command_template(
    payload: CommandTemplatePayload,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    if payload.device_type not in VALID_COMMAND_TYPES:
        raise HTTPException(status_code=400, detail="命令类型仅支持: 下发(deploy) / 撤销(undo)")
    if payload.business_type not in VALID_BUSINESS_TYPES:
        raise HTTPException(status_code=400, detail="申请类型仅支持: MAC白名单 / IP-MAC绑定 / 国际网权限")
    model = (payload.model or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="设备型号为必填项(需与设备清单的品牌型号/DHCP服务器型号一致)")
    mac_format = _normalize_mac_format(payload.business_type, payload.mac_format or "")
    template_content = _validate_template_content(
        payload.template_content, payload.business_type
    )
    template = CommandTemplate(
        name=payload.name.strip(),
        device_type=payload.device_type,
        business_type=payload.business_type,
        template_content=template_content,
        model=model,
        mac_format=mac_format,
        description=payload.description or "",
    )
    db.add(template)
    db.commit()
    db.refresh(template)
    audit(user, "create", "command_template", f"创建命令模板: {template.name}")
    return {"id": template.id, "message": "模板创建成功"}


@router.put("/command-templates/{template_id}")
def update_command_template(
    template_id: int,
    payload: CommandTemplateUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    template = db.get(CommandTemplate, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="模板不存在")
    data = payload.model_dump(exclude_unset=True)

    if "device_type" in data and data["device_type"] not in VALID_COMMAND_TYPES:
        raise HTTPException(status_code=400, detail="命令类型仅支持: 下发(deploy) / 撤销(undo)")
    if "business_type" in data and data["business_type"] not in VALID_BUSINESS_TYPES:
        raise HTTPException(status_code=400, detail="申请类型仅支持: MAC白名单 / IP-MAC绑定 / 国际网权限")
    if "model" in data:
        data["model"] = (data["model"] or "").strip()
        if not data["model"]:
            raise HTTPException(status_code=400, detail="设备型号为必填项")
    if "business_type" in data or "mac_format" in data:
        effective_biz = data.get("business_type", template.business_type)
        effective_fmt = data.get("mac_format", template.mac_format or "")
        data["mac_format"] = _normalize_mac_format(effective_biz, effective_fmt)
    effective_biz = data.get("business_type", template.business_type)
    effective_content = data.get("template_content", template.template_content)
    data["template_content"] = _validate_template_content(
        effective_content, effective_biz
    )

    for key, value in data.items():
        setattr(template, key, value)
    db.commit()
    db.refresh(template)
    audit(user, "update", "command_template", f"更新命令模板: {template.name}")
    return {"message": "模板更新成功"}


@router.delete("/command-templates/{template_id}")
def delete_command_template(
    template_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    template = db.get(CommandTemplate, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="模板不存在")
    name = template.name
    db.delete(template)
    db.commit()
    audit(user, "delete", "command_template", f"删除命令模板: {name}")
    return {"message": "模板删除成功"}
