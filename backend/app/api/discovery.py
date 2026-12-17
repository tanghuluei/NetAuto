from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.devices import _validate_device_classification
from app.api.serializers import discovered_device_dict
from app.core.crypto import encrypt_value
from app.core.db import get_db
from app.core.deps import get_current_user, require_admin
from app.core.system_log import write_system_log
from app.drivers import DriverError, get_vendor_meta, mock_enabled
from app.models import Device, DiscoveredDevice, User
from app.schemas import DiscoveredDeviceBatchAddIn

router = APIRouter(prefix="/discovered-devices", tags=["网络自动化-设备自动发现"])


@router.get("")
def list_discovered_devices(
    q: str = "",
    vendor: str = "",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(DiscoveredDevice)
    if q.strip():
        term = f"%{q.strip()}%"
        query = query.filter(
            or_(
                DiscoveredDevice.name.ilike(term),
                DiscoveredDevice.host.ilike(term),
                DiscoveredDevice.model.ilike(term),
            )
        )
    if vendor:
        query = query.filter(DiscoveredDevice.vendor == vendor)
    total = query.count()
    items = (
        query.order_by(DiscoveredDevice.discovered_at.desc(), DiscoveredDevice.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    hosts = {item.host for item in items}
    existing_hosts = (
        {row[0] for row in db.query(Device.host).filter(Device.host.in_(hosts)).all()}
        if hosts
        else set()
    )
    return {
        "items": [
            discovered_device_dict(item, existing=item.host in existing_hosts)
            for item in items
        ],
        "total": total,
    }


@router.delete("/{discovered_id}")
def delete_discovered_device(
    discovered_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    discovered = db.get(DiscoveredDevice, discovered_id)
    if discovered is None:
        raise HTTPException(status_code=404, detail="自动发现记录不存在")
    host = discovered.host
    db.delete(discovered)
    db.commit()
    write_system_log(
        user,
        "discovery.delete",
        "discovered_device",
        {"host": host},
        request,
    )
    return {"ok": True}


@router.post("/batch-add")
def batch_add_discovered_devices(
    payload: DiscoveredDeviceBatchAddIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """将勾选的自动发现设备批量加入设备管理；逐条校验，失败项保留在自动发现列表。"""
    if not payload.items:
        raise HTTPException(status_code=400, detail="请至少选择一台自动发现设备")
    existing_names = {row[0] for row in db.query(Device.name).all()}
    existing_hosts = {row[0] for row in db.query(Device.host).all()}
    added = 0
    errors: list[dict] = []
    for item in payload.items:
        discovered = db.get(DiscoveredDevice, item.id)
        if discovered is None:
            errors.append({"id": item.id, "host": "", "name": "", "message": "自动发现记录不存在"})
            continue
        # 设备名称与型号统一取自自动发现结果，不允许在加入时修改
        name = (discovered.name or "").strip() or discovered.host
        host = discovered.host
        if name in existing_names:
            errors.append({"id": item.id, "host": host, "name": name, "message": "设备名称已存在"})
            continue
        if host in existing_hosts:
            errors.append({"id": item.id, "host": host, "name": name, "message": "管理地址已存在"})
            continue
        # 厂商不在弹窗中填写，统一沿用自动发现结果；缺失时该条设备无法加入
        vendor = (discovered.vendor or "").strip()
        if not vendor:
            errors.append({
                "id": item.id,
                "host": host,
                "name": name,
                "message": "发现结果缺少设备厂商，无法加入",
            })
            continue
        try:
            get_vendor_meta(vendor)
            if vendor == "mock" and not mock_enabled():
                raise DriverError("Mock 驱动未启用，请选择真实厂商")
            region, device_type = _validate_device_classification(
                item.region, item.device_type
            )
        except (DriverError, HTTPException) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            errors.append({
                "id": item.id,
                "host": host,
                "name": name,
                "message": str(detail),
            })
            continue
        # 设备管理当前仅支持 SSH / Telnet：SNMP 发现结果按弹窗设置的协议与端口加入（默认 ssh / 22），其余沿用发现结果
        is_snmp = (discovered.protocol or "").lower() == "snmp"
        device_protocol = item.protocol if is_snmp else (discovered.protocol or "ssh")
        device_port = item.port if is_snmp else (discovered.port or 22)
        if is_snmp:
            # SNMP 发现仅获取设备信息，加入设备管理时由用户补充登录账号、密码与特权密码
            username = (item.username or "").strip()
            if not username or not item.password:
                errors.append({
                    "id": item.id,
                    "host": host,
                    "name": name,
                    "message": "SNMP 发现的设备请填写登录账号和密码",
                })
                continue
            password_enc = encrypt_value(item.password)
            enable_password_enc = encrypt_value(item.enable_password or "")
        else:
            username = discovered.username or ""
            password_enc = discovered.password_enc or encrypt_value("")
            enable_password_enc = discovered.enable_password_enc or encrypt_value("")
        description = (
            f"自动发现任务：{discovered.task_name}" if discovered.task_name else "自动发现"
        )
        if is_snmp:
            description += "（SNMP 发现）"
        device = Device(
            name=name,
            host=host,
            port=device_port,
            vendor=vendor,
            region=region,
            device_type=device_type,
            protocol=device_protocol,
            source="discovery",
            username=username,
            password_enc=password_enc,
            enable_password_enc=enable_password_enc,
            model=discovered.model or "",
            description=description,
        )
        db.add(device)
        try:
            db.flush()
            db.delete(discovered)
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            errors.append({
                "id": item.id,
                "host": host,
                "name": name,
                "message": f"保存失败：{exc.orig}",
            })
            continue
        added += 1
        existing_names.add(name)
        existing_hosts.add(host)

    failed = len(errors)
    write_system_log(
        user,
        "discovery.batch_add",
        "device",
        {"added": added, "failed": failed},
        request,
    )
    return {"added": added, "failed": failed, "errors": errors}
