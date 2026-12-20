import csv
import io
import zipfile
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.serializers import backup_dict, device_dict
from app.core.config import get_settings
from app.core.crypto import decrypt_value, encrypt_value
from app.core.db import get_db
from app.core.system_log import write_system_log
from app.core.deps import get_current_user, require_admin
from app.core.guard import scan_dangerous
from app.drivers import DriverError, get_vendor_meta, mock_enabled, vendor_list
from app.models import Device, User
from app.schemas import (
    CommandCheckIn,
    DeviceBatchIdsIn,
    DeviceBatchUpdateIn,
    DeviceIn,
    DeviceUpdate,
    ExecIn,
)
from app.services.backup_service import create_backup
from app.services.device_service import exec_commands, fetch_config
from app.services.settings_service import get_runtime_settings

router = APIRouter(prefix="/devices", tags=["设备管理-设备管理"])

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_BASE_HEADERS = [
    "设备名称",
    "管理地址",
    "端口",
    "厂商",
]
_CLASSIFICATION_HEADERS = ["设备区域", "设备类型"]
_CONNECTION_HEADERS = ["协议", "账号"]
_PASSWORD_HEADERS = ["密码", "特权密码"]
_TAIL_HEADERS = ["型号", "描述"]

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
    "设备区域": "region",
    "区域": "region",
    "region": "region",
    "设备类型": "device_type",
    "类型": "device_type",
    "devicetype": "device_type",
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
    "描述": "description",
    "备注": "description",
    "description": "description",
}


def _norm_header(value) -> str:
    return str(value or "").strip().lower().replace(" ", "").replace("_", "")


def _export_headers(
    include_password: bool, include_classification: bool = False
) -> list[str]:
    headers = list(_BASE_HEADERS)
    if include_classification:
        headers.extend(_CLASSIFICATION_HEADERS)
    headers.extend(_CONNECTION_HEADERS)
    if include_password:
        headers.extend(_PASSWORD_HEADERS)
    headers.extend(_TAIL_HEADERS)
    return headers


def _device_row(
    device: Device, include_password: bool, include_classification: bool = False
) -> list:
    row = [device.name, device.host, device.port, device.vendor]
    if include_classification:
        row.extend([device.region or "", device.device_type or ""])
    row.extend([device.protocol, device.username])
    if include_password:
        row.extend(
            [
                decrypt_value(device.password_enc),
                decrypt_value(device.enable_password_enc),
            ]
        )
    row.extend([device.model, device.description])
    return row


def _validate_device_classification(
    region: str | None, device_type: str | None
) -> tuple[str, str]:
    """设备区域 / 类型为必填项，且必须来自环境变量配置的下拉选项。"""
    settings = get_settings()
    region = (region or "").strip()
    device_type = (device_type or "").strip()
    if not region:
        raise HTTPException(status_code=400, detail="请选择设备区域")
    if region not in settings.device_region_list:
        raise HTTPException(status_code=400, detail=f"设备区域不在可选范围内：{region}")
    if not device_type:
        raise HTTPException(status_code=400, detail="请选择设备类型")
    if device_type not in settings.device_type_list:
        raise HTTPException(status_code=400, detail=f"设备类型不在可选范围内：{device_type}")
    return region, device_type


def _filtered_device_query(
    db: Session,
    q: str = "",
    vendor: str = "",
    ids: str = "",
    region: str = "",
    device_type: str = "",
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
    if ids:
        id_list = [int(item) for item in ids.split(",") if item.strip().isdigit()]
        query = query.filter(Device.id.in_(id_list or [-1]))
    if region:
        query = query.filter(Device.region == region)
    if device_type:
        query = query.filter(Device.device_type == device_type)
    return query


def _content_disposition(filename: str, fallback: str) -> str:
    # 中文文件名统一用 RFC 5987 编码，前端优先解析 filename*
    return (
        f'attachment; filename="{fallback}"; '
        f"filename*=UTF-8''{quote(filename)}"
    )


def _fill_sheet(sheet, headers: list[str], rows: list[list]) -> None:
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in rows:
        sheet.append(row)
    sheet.freeze_panes = "A2"
    for index, header in enumerate(headers, start=1):
        width = max(len(str(header)) * 2 + 2, 12)
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = width


def _workbook_response(
    workbook: Workbook, filename: str, fallback: str = "devices.xlsx"
) -> Response:
    buffer = io.BytesIO()
    workbook.save(buffer)
    return Response(
        content=buffer.getvalue(),
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": _content_disposition(filename, fallback)},
    )


def _xlsx_response(
    headers: list[str],
    rows: list[list],
    filename: str,
    fallback: str = "devices.xlsx",
    sheet_title: str = "设备",
) -> Response:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title
    _fill_sheet(sheet, headers, rows)
    return _workbook_response(workbook, filename, fallback)


def _merged_export_response(devices: list[Device], include_password: bool) -> Response:
    """合并导出：所有设备写入「设备清单.xlsx」的单个 sheet，包含区域 / 类型列。"""
    headers = _export_headers(include_password, include_classification=True)
    rows = [
        _device_row(device, include_password, include_classification=True)
        for device in devices
    ]
    return _xlsx_response(headers, rows, "设备清单.xlsx", fallback="devices.xlsx")


def _region_export_response(devices: list[Device], include_password: bool) -> Response:
    """分区域导出：每个设备区域一个 Excel，按设备类型拆分 sheet，打包为 zip。"""
    if not devices:
        raise HTTPException(status_code=400, detail="暂无可导出的设备")
    headers = _export_headers(include_password, include_classification=False)
    # 区域名作为 Excel 文件名，类型名作为 sheet 名；旧设备未补选时归入「未分类」
    grouped: dict[str, dict[str, list[Device]]] = {}
    for device in devices:
        region = (device.region or "").strip() or "未分类"
        device_type = (device.device_type or "").strip() or "未分类"
        grouped.setdefault(region, {}).setdefault(device_type, []).append(device)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for region, type_groups in grouped.items():
            workbook = Workbook()
            first_sheet = True
            for device_type, items in type_groups.items():
                if first_sheet:
                    sheet = workbook.active
                    sheet.title = device_type
                    first_sheet = False
                else:
                    sheet = workbook.create_sheet(title=device_type)
                rows = [
                    _device_row(device, include_password, include_classification=False)
                    for device in items
                ]
                _fill_sheet(sheet, headers, rows)
            output = io.BytesIO()
            workbook.save(output)
            archive.writestr(f"{region}.xlsx", output.getvalue())
    return Response(
        content=buffer.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": _content_disposition(
                "设备清单_分区域.zip", "devices_regions.zip"
            )
        },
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


@router.get("/options")
def get_device_options(_: User = Depends(get_current_user)):
    """前端设备表单 / 筛选下拉框使用的设备区域与设备类型选项。"""
    settings = get_settings()
    return {
        "regions": settings.device_region_list,
        "device_types": settings.device_type_list,
    }


@router.get("/export")
def export_devices(
    request: Request,
    mode: str = Query("merge", alias="mode"),
    q: str = "",
    vendor: str = "",
    region: str = "",
    device_type: str = "",
    ids: str = "",
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    export_mode = (mode or "merge").lower()
    if export_mode not in ("merge", "region"):
        raise HTTPException(status_code=400, detail="不支持的导出方式")
    devices = (
        _filtered_device_query(db, q, vendor, ids, region, device_type)
        .order_by(Device.id.asc())
        .all()
    )
    # 明文密码只允许管理员导出
    include_password = user.role == "admin"
    if export_mode == "merge":
        response = _merged_export_response(devices, include_password)
    else:
        response = _region_export_response(devices, include_password)
    write_system_log(
        user,
        "device.export",
        "device",
        {
            "count": len(devices),
            "mode": export_mode,
            "include_password": include_password,
        },
        request,
    )
    return response


@router.get("/import-template")
def download_import_template(
    user: User = Depends(require_admin),
):
    headers = _export_headers(user.role == "admin", include_classification=True)
    return _xlsx_response(
        headers,
        [],
        "device_import_template.xlsx",
        fallback="device_import_template.xlsx",
    )


@router.post("/import")
def import_devices(
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    # 同步端点由 FastAPI 放入线程池执行，避免解析 Excel 与逐行写库阻塞事件循环
    content = file.file.read()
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
    for required, label in (
        ("name", "设备名称"),
        ("host", "管理地址"),
        ("vendor", "厂商"),
        ("region", "设备区域"),
        ("device_type", "设备类型"),
    ):
        if required not in header_map:
            raise HTTPException(status_code=400, detail=f"导入文件缺少必填列：{label}")

    existing_names = {row[0] for row in db.query(Device.name).all()}
    seen_hosts = {row[0] for row in db.query(Device.host).all()}
    settings = get_settings()
    region_options = set(settings.device_region_list)
    type_options = set(settings.device_type_list)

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
        region = _cell(row, header_map.get("region"))
        device_type = _cell(row, header_map.get("device_type"))

        if not name or not host or not vendor:
            failed += 1
            errors.append({"row": offset, "name": name, "host": host, "message": "设备名称、管理地址、厂商不能为空"})
            continue
        if not region or not device_type:
            failed += 1
            errors.append({"row": offset, "name": name, "host": host, "message": "设备区域、设备类型不能为空"})
            continue
        if region not in region_options:
            failed += 1
            errors.append({"row": offset, "name": name, "host": host, "message": f"设备区域不在可选范围内：{region}"})
            continue
        if device_type not in type_options:
            failed += 1
            errors.append({"row": offset, "name": name, "host": host, "message": f"设备类型不在可选范围内：{device_type}"})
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
            region=region,
            device_type=device_type,
            protocol=protocol,
            username=_cell(row, header_map.get("username")),
            password_enc=encrypt_value(_cell(row, header_map.get("password"))),
            enable_password_enc=encrypt_value(
                _cell(row, header_map.get("enable_password"))
            ),
            model=_cell(row, header_map.get("model")),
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
    region: str = "",
    device_type: str = "",
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = (
        _filtered_device_query(db, q, vendor, "", region, device_type)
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
    region: str = "",
    device_type: str = "",
    ids: str = "",
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = _filtered_device_query(db, q, vendor, ids, region, device_type)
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
    user: User = Depends(require_admin),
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
    region, device_type = _validate_device_classification(
        payload.region, payload.device_type
    )
    data = payload.model_dump()
    data["region"] = region
    data["device_type"] = device_type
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
    write_system_log(user, "device.create", "device", {"name": device.name, "host": device.host}, request)
    return device_dict(device)


@router.post("/batch-delete")
def batch_delete_devices(
    payload: DeviceBatchIdsIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """批量删除勾选的设备。"""
    ids = sorted({int(item) for item in payload.ids})
    if not ids:
        raise HTTPException(status_code=400, detail="请至少选择一台设备")
    devices = db.query(Device).filter(Device.id.in_(ids)).all()
    if not devices:
        raise HTTPException(status_code=404, detail="设备不存在")
    names = [device.name for device in devices]
    for device in devices:
        db.delete(device)
    db.commit()
    write_system_log(
        user,
        "device.batch_delete",
        "device",
        {"count": len(names), "names": names},
        request,
    )
    return {"deleted": len(names)}


@router.post("/batch-update")
def batch_update_devices(
    payload: DeviceBatchUpdateIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """批量修改设备的设备区域 / 设备类型 / 账号 / 密码 / 特权密码。"""
    ids = sorted({int(item) for item in payload.ids})
    if not ids:
        raise HTTPException(status_code=400, detail="请至少选择一台设备")
    region = (payload.region or "").strip()
    device_type = (payload.device_type or "").strip()
    # 账号 / 密码 / 特权密码留空表示不修改，填写的才覆盖
    username = (payload.username or "").strip()
    password = payload.password or ""
    enable_password = payload.enable_password or ""
    if not any([region, device_type, username, password, enable_password]):
        raise HTTPException(
            status_code=400,
            detail="请至少填写一项要修改的内容（设备区域 / 设备类型 / 账号 / 密码 / 特权密码）",
        )
    settings = get_settings()
    if region and region not in settings.device_region_list:
        raise HTTPException(status_code=400, detail=f"设备区域不在可选范围内：{region}")
    if device_type and device_type not in settings.device_type_list:
        raise HTTPException(status_code=400, detail=f"设备类型不在可选范围内：{device_type}")
    devices = db.query(Device).filter(Device.id.in_(ids)).all()
    if not devices:
        raise HTTPException(status_code=404, detail="设备不存在")
    for device in devices:
        if region:
            device.region = region
        if device_type:
            device.device_type = device_type
        if username:
            device.username = username
        if password:
            device.password_enc = encrypt_value(password)
        if enable_password:
            device.enable_password_enc = encrypt_value(enable_password)
    db.commit()
    changes = {"region": region} if region else {}
    if device_type:
        changes["device_type"] = device_type
    if username:
        changes["username"] = username
    # 密码类字段只记录是否变更，避免明文/密文写入系统日志
    if password:
        changes["password_changed"] = True
    if enable_password:
        changes["enable_password_changed"] = True
    write_system_log(
        user,
        "device.batch_update",
        "device",
        {"count": len(devices), "ids": [device.id for device in devices], **changes},
        request,
    )
    return {"updated": len(devices)}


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
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    device = _get_device(db, device_id)
    data = payload.model_dump(exclude_unset=True)
    password = data.pop("password", None)
    enable_password = data.pop("enable_password", None)
    # 其他字段忽略 null，避免把非空列写成 None；密码留空表示保持原值
    data = {k: v for k, v in data.items() if v is not None}
    region, device_type = _validate_device_classification(
        data.get("region", device.region), data.get("device_type", device.device_type)
    )
    data["region"] = region
    data["device_type"] = device_type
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
    write_system_log(user, "device.update", "device", data, request)
    return device_dict(device)


@router.delete("/{device_id}")
def delete_device(
    device_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    device = _get_device(db, device_id)
    db.delete(device)
    db.commit()
    write_system_log(user, "device.delete", "device", {"name": device.name}, request)
    return {"ok": True}


@router.post("/danger-check")
def check_commands(
    payload: CommandCheckIn,
    _: User = Depends(require_admin),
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
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    device = _get_device(db, device_id)
    commands = [c for c in payload.commands if c.strip()]
    if not commands:
        raise HTTPException(status_code=400, detail="请至少输入一条命令")
    # 高危命令由后端按系统设置强制检查：开启时未显式确认放行则拒绝执行，并记录审计
    runtime = get_runtime_settings(db)
    danger_findings = []
    if runtime.danger_check_enabled:
        danger_findings = scan_dangerous("\n".join(commands))
        if danger_findings and not payload.allow_dangerous:
            write_system_log(
                user,
                "device.exec.blocked",
                "device",
                {
                    "device_id": device.id,
                    "commands": commands,
                    "findings": [f.get("content") for f in danger_findings],
                },
                request,
            )
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "检测到高危命令，需显式确认后才能执行",
                    "findings": danger_findings,
                },
            )
    try:
        result = exec_commands(db, device, commands)
    except DriverError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    write_system_log(
        user,
        "device.exec",
        "device",
        {
            "device_id": device.id,
            "commands": commands,
            "danger_confirmed": bool(danger_findings),
        },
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
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    device = _get_device(db, device_id)
    try:
        backup = create_backup(db, device, "manual", user.username)
    except DriverError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    write_system_log(user, "device.backup", "device", {"backup_id": backup.id}, request)
    return backup_dict(backup)
