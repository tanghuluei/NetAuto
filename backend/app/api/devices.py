import csv
import io
from datetime import datetime

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.serializers import backup_dict, device_dict
from app.core.system_log import write_system_log
from app.core.crypto import decrypt_value, encrypt_value
from app.core.db import get_db
from app.core.deps import get_current_user, require_operator
from app.core.guard import scan_dangerous
from app.drivers import DriverError, get_vendor_meta, mock_enabled, vendor_list
from app.models import Device, User
from app.schemas import CommandCheckIn, DeviceIn, DeviceUpdate, ExecIn
from app.services.backup_service import create_backup
from app.services.device_service import exec_commands, fetch_config, test_device
from app.services.settings_service import get_runtime_settings

router = APIRouter(prefix="/devices", tags=["网络自动化-设备管理"])

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_BASE_HEADERS = [
    "设备名称",
    "管理地址",
    "端口",
    "厂商",
    "协议",
    "账号",
]
_PASSWORD_HEADERS = ["密码", "特权密码"]
_TAIL_HEADERS = ["型号", "序列号", "描述"]

_HEADER_ALIASES = {
    "设备名称": "name",
    "name": "name",
    "管理地址": "host",
    "地址": "host",
    "host": "host",
    "ip": "host",
    "端口": "port",
    "port": "port",
    "厂商": "vendor",
    "vendor": "vendor",
    "协议": "protocol",
    "protocol": "protocol",
    "账号": "username",
    "用户名": "username",
    "username": "username",
    "登录账号": "username",
    "密码": "password",
    "登录密码": "password",
    "password": "password",
    "特权密码": "enable_password",
    "enable密码": "enable_password",
    "enablepassword": "enable_password",
    "enable_password": "enable_password",
    "型号": "model",
    "model": "model",
    "序列号": "serial",
    "sn": "serial",
    "serial": "serial",
    "描述": "description",
    "备注": "description",
    "description": "description",
}


def _norm_header(value) -> str:
    return str(value or "").strip().lower().replace(" ", "").replace("_", "")


def _export_headers(include_password: bool) -> list[str]:
    headers = list(_BASE_HEADERS)
    if include_password:
        headers.extend(_PASSWORD_HEADERS)
    headers.extend(_TAIL_HEADERS)
    return headers


def _device_row(device: Device, include_password: bool) -> list:
    row = [
        device.name,
        device.host,
        device.port,
        device.vendor,
        device.protocol,
        device.username,
    ]
    if include_password:
        row.extend(
            [
                decrypt_value(device.password_enc),
                decrypt_value(device.enable_password_enc),
            ]
        )
    row.extend([device.model, device.serial, device.description])
    return row


def _filtered_device_query(
    db: Session,
    q: str = "",
    vendor: str = "",
    status: str = "",
    ids: str = "",
):
    query = db.query(Device)
    if q:
        term = f"%{q}%"
        query = query.filter(
            or_(
                Device.name.ilike(term),
                Device.host.ilike(term),
            )
        )
    if vendor:
        query = query.filter(Device.vendor == vendor)
    if status:
        query = query.filter(Device.status == status)
    if ids:
        id_list = [int(item) for item in ids.split(",") if item.strip().isdigit()]
        query = query.filter(Device.id.in_(id_list or [-1]))
    return query


def _csv_response(headers: list[str], rows: list[list], filename: str) -> Response:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(headers)
    writer.writerows(rows)
    content = buffer.getvalue().encode("utf-8-sig")
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _xlsx_response(headers: list[str], rows: list[list], filename: str) -> Response:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "设备"
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in rows:
        sheet.append(row)
    sheet.freeze_panes = "A2"
    for index, header in enumerate(headers, start=1):
        width = max(len(str(header)) * 2 + 2, 12)
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = width
    buffer = io.BytesIO()
    workbook.save(buffer)
    return Response(
        content=buffer.getvalue(),
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _read_import_rows(filename: str, content: bytes) -> list[list]:
    ext = (filename or "").lower().rsplit(".", 1)[-1]
    is_xlsx = ext in ("xlsx", "xlsm") or content[:2] == b"PK"
    if is_xlsx:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        sheet = workbook.active
        rows = [
            ["" if value is None else value for value in row]
            for row in sheet.iter_rows(values_only=True)
        ]
        workbook.close()
        return rows
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("gbk", errors="replace")
    return [list(row) for row in csv.reader(io.StringIO(text))]


def _cell(row: list, index: int | None, default="") -> str:
    if index is None or index >= len(row):
        return default
    value = row[index]
    if value is None:
        return default
    return str(value).strip()


def _get_device(db: Session, device_id: int) -> Device:
    device = db.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    return device


@router.get("/vendors")
def list_vendors(_: User = Depends(get_current_user)):
    return vendor_list()


@router.get("/export")
def export_devices(
    request: Request,
    format: str = Query("xlsx", alias="format"),
    q: str = "",
    vendor: str = "",
    status: str = "",
    ids: str = "",
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    devices = (
        _filtered_device_query(db, q, vendor, status, ids)
        .order_by(Device.id.asc())
        .all()
    )
    # 明文密码只允许管理员导出
    include_password = user.role == "admin"
    headers = _export_headers(include_password)
    rows = [_device_row(device, include_password) for device in devices]
    suffix = datetime.now().strftime("%Y%m%d_%H%M%S")
    media = (format or "xlsx").lower()
    if media == "csv":
        response = _csv_response(headers, rows, f"devices_{suffix}.csv")
    else:
        response = _xlsx_response(headers, rows, f"devices_{suffix}.xlsx")
    write_system_log(
        user,
        "device.export",
        "device",
        "",
        {
            "count": len(devices),
            "format": "csv" if media == "csv" else "xlsx",
            "include_password": include_password,
        },
        request,
    )
    return response


@router.get("/import-template")
def download_import_template(
    user: User = Depends(require_operator),
):
    headers = _export_headers(user.role == "admin")
    return _xlsx_response(headers, [], "device_import_template.xlsx")


@router.post("/import")
async def import_devices(
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")
    try:
        rows = _read_import_rows(file.filename or "", content)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无法解析导入文件: {exc}") from exc
    if not rows:
        raise HTTPException(status_code=400, detail="导入文件没有内容")

    header_map: dict[str, int] = {}
    for index, header in enumerate(rows[0]):
        key = _HEADER_ALIASES.get(_norm_header(header))
        if key and key not in header_map:
            header_map[key] = index
    for required, label in (("name", "设备名称"), ("host", "管理地址"), ("vendor", "厂商")):
        if required not in header_map:
            raise HTTPException(status_code=400, detail=f"导入文件缺少必填列：{label}")

    existing_names = {row[0] for row in db.query(Device.name).all()}
    seen_hosts = {row[0] for row in db.query(Device.host).all()}

    total = 0
    success = 0
    skipped = 0
    failed = 0
    errors: list[dict] = []

    for offset, row in enumerate(rows[1:], start=2):
        if not any(str(value).strip() for value in row):
            continue
        total += 1

        name = _cell(row, header_map.get("name"))
        host = _cell(row, header_map.get("host"))
        vendor = _cell(row, header_map.get("vendor"))

        if not name or not host or not vendor:
            failed += 1
            errors.append({"row": offset, "name": name, "host": host, "message": "设备名称、管理地址、厂商不能为空"})
            continue
        if name in existing_names:
            skipped += 1
            errors.append({"row": offset, "name": name, "host": host, "message": "同名设备已存在，已跳过"})
            continue
        if host in seen_hosts:
            skipped += 1
            errors.append({"row": offset, "name": name, "host": host, "message": "IP 已存在，仅保留第一条，已跳过"})
            continue

        try:
            get_vendor_meta(vendor)
            if vendor == "mock" and not mock_enabled():
                raise ValueError("Mock 驱动未启用，请选择真实厂商")
        except DriverError as exc:
            failed += 1
            errors.append({"row": offset, "name": name, "host": host, "message": str(exc)})
            continue

        protocol = (_cell(row, header_map.get("protocol")) or "ssh").lower()
        if protocol not in ("ssh", "telnet"):
            failed += 1
            errors.append({"row": offset, "name": name, "host": host, "message": f"不支持的协议：{protocol}"})
            continue
        try:
            port = int(float(_cell(row, header_map.get("port")) or 22))
            if port < 1 or port > 65535:
                raise ValueError
        except ValueError:
            failed += 1
            errors.append({"row": offset, "name": name, "host": host, "message": "端口必须是 1-65535 的整数"})
            continue

        device = Device(
            name=name,
            host=host,
            port=port,
            vendor=vendor,
            protocol=protocol,
            username=_cell(row, header_map.get("username")),
            password_enc=encrypt_value(_cell(row, header_map.get("password"))),
            enable_password_enc=encrypt_value(
                _cell(row, header_map.get("enable_password"))
            ),
            model=_cell(row, header_map.get("model")),
            serial=_cell(row, header_map.get("serial")),
            description=_cell(row, header_map.get("description")),
        )
        db.add(device)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            failed += 1
            errors.append({"row": offset, "name": name, "host": host, "message": f"保存失败：{exc.orig}"})
            continue
        success += 1
        existing_names.add(name)
        seen_hosts.add(host)

    write_system_log(
        user,
        "device.import",
        "device",
        "",
        {
            "total": total,
            "success": success,
            "skipped": skipped,
            "failed": failed,
        },
        request,
    )
    return {
        "total": total,
        "success": success,
        "skipped": skipped,
        "failed": failed,
        "errors": errors,
    }


@router.get("/ids")
def list_device_ids(
    q: str = "",
    vendor: str = "",
    status: str = "",
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = (
        _filtered_device_query(db, q, vendor, status)
        .with_entities(Device.id)
        .order_by(Device.id.asc())
        .all()
    )
    return {"ids": [row[0] for row in rows]}


@router.get("")
def list_devices(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    q: str = "",
    vendor: str = "",
    status: str = "",
    ids: str = "",
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = _filtered_device_query(db, q, vendor, status, ids)
    total = query.count()
    devices = (
        query.order_by(Device.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [device_dict(d) for d in devices], "total": total}


@router.post("")
def create_device(
    payload: DeviceIn,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    if db.query(Device).filter(Device.name == payload.name).first():
        raise HTTPException(status_code=409, detail="设备名称已存在")
    try:
        get_vendor_meta(payload.vendor)
    except DriverError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if payload.vendor == "mock" and not mock_enabled():
        raise HTTPException(status_code=400, detail="Mock 驱动未启用，请选择真实厂商")
    data = payload.model_dump()
    password = data.pop("password", "")
    enable_password = data.pop("enable_password", "")
    device = Device(
        **data,
        password_enc=encrypt_value(password),
        enable_password_enc=encrypt_value(enable_password),
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    write_system_log(user, "device.create", "device", device.id, {"name": device.name, "host": device.host}, request)
    return device_dict(device)


@router.get("/{device_id}")
def get_device(
    device_id: int, _: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    return device_dict(_get_device(db, device_id))


@router.put("/{device_id}")
def update_device(
    device_id: int,
    payload: DeviceUpdate,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    device = _get_device(db, device_id)
    data = payload.model_dump(exclude_unset=True)
    password = data.pop("password", None)
    enable_password = data.pop("enable_password", None)
    # 其他字段忽略 null，避免把非空列写成 None；密码留空表示保持原值
    data = {k: v for k, v in data.items() if v is not None}
    if "name" in data and data["name"] != device.name:
        if db.query(Device).filter(Device.name == data["name"]).first():
            raise HTTPException(status_code=409, detail="设备名称已存在")
    if "vendor" in data:
        try:
            get_vendor_meta(data["vendor"])
        except DriverError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if data["vendor"] == "mock" and not mock_enabled():
            raise HTTPException(status_code=400, detail="Mock 驱动未启用，请选择真实厂商")
    for key, value in data.items():
        setattr(device, key, value)
    if password:
        device.password_enc = encrypt_value(password)
    if enable_password:
        device.enable_password_enc = encrypt_value(enable_password)
    db.commit()
    db.refresh(device)
    write_system_log(user, "device.update", "device", device.id, data, request)
    return device_dict(device)


@router.delete("/{device_id}")
def delete_device(
    device_id: int,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    device = _get_device(db, device_id)
    db.delete(device)
    db.commit()
    write_system_log(user, "device.delete", "device", device_id, {"name": device.name}, request)
    return {"ok": True}


@router.post("/{device_id}/test")
def test_connection(
    device_id: int,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    device = _get_device(db, device_id)
    result = test_device(db, device)
    write_system_log(
        user,
        "device.test",
        "device",
        device.id,
        {"ok": result["ok"], "message": result["message"]},
        request,
    )
    return result


@router.post("/danger-check")
def check_commands(
    payload: CommandCheckIn,
    _: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    runtime = get_runtime_settings(db)
    if not runtime.danger_check_enabled:
        return {"enabled": False, "findings": []}
    findings = scan_dangerous("\n".join(payload.commands))
    return {"enabled": True, "findings": findings}


@router.post("/{device_id}/exec")
def execute_commands(
    device_id: int,
    payload: ExecIn,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    device = _get_device(db, device_id)
    commands = [c for c in payload.commands if c.strip()]
    if not commands:
        raise HTTPException(status_code=400, detail="请至少输入一条命令")
    # 高危命令不再由后端硬拦截；前端会根据系统设置检查并二次确认。
    try:
        result = exec_commands(db, device, commands, payload.save)
    except DriverError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    write_system_log(
        user,
        "device.exec",
        "device",
        device.id,
        {"commands": commands, "save": payload.save},
        request,
    )
    return result


@router.get("/{device_id}/config")
def get_running_config(
    device_id: int,
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    device = _get_device(db, device_id)
    try:
        content = fetch_config(db, device)
    except DriverError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"content": content}


@router.post("/{device_id}/backup")
def backup_now(
    device_id: int,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    device = _get_device(db, device_id)
    try:
        backup = create_backup(db, device, "manual", user.username)
    except DriverError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    write_system_log(user, "device.backup", "device", device.id, {"backup_id": backup.id}, request)
    return backup_dict(backup)
