"""网络管理导入导出与整库备份还原接口。"""

from __future__ import annotations

import csv
import datetime
import io
import json
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import require_admin
from app.models import User
from app.services.network import config as network_config
from app.services.network import db_backup, import_export
from app.services.network.audit import audit

router = APIRouter(prefix="/network", tags=["网络管理-导入导出"])


def _ensure_ie_enabled(db: Session) -> None:
    if not bool(network_config.get_setting_value(db, "network.import_export_enabled", True)):
        raise HTTPException(status_code=403, detail="工单数据导入导出功能已在系统配置中关闭")


def _parse_excel(content: bytes) -> list[dict[str, Any]]:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(content), read_only=True)
    sheet = workbook.active
    rows = list(sheet.iter_rows(values_only=True))
    if len(rows) < 2:
        return []
    headers = [str(value).strip() if value else f"col_{index}" for index, value in enumerate(rows[0])]
    data: list[dict[str, Any]] = []
    for row in rows[1:]:
        item: dict[str, Any] = {}
        for index, value in enumerate(row):
            if index < len(headers):
                item[headers[index]] = str(value).strip() if value is not None else ""
        data.append(item)
    return data


def _parse_csv(content: bytes) -> list[dict[str, Any]]:
    text = content.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    return [dict(row) for row in reader]


async def _read_rows(file: UploadFile) -> list[dict[str, Any]]:
    content = await file.read()
    filename = (file.filename or "").lower()
    if filename.endswith((".xlsx", ".xls")):
        return _parse_excel(content)
    if filename.endswith(".csv"):
        return _parse_csv(content)
    raise HTTPException(status_code=400, detail="仅支持 Excel(.xlsx/.xls) 和 CSV 文件")


def _xlsx_response(title: str, headers: list[str], rows: list[list[Any]], filename: str):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title[:31]
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ------------------------------------------------------------------ 设备类 ----


@router.post("/import/devices")
async def import_devices(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    rows = await _read_rows(file)
    return import_export.import_devices(rows, db, user)


@router.get("/export/devices")
def export_devices(
    keyword: str = "",
    device_type: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    title, headers, rows = import_export.export_devices(
        db, keyword or None, device_type or None, user
    )
    return _xlsx_response(title, headers, rows, "network_devices.xlsx")


@router.post("/import/dhcp-servers")
async def import_dhcp_servers(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    rows = await _read_rows(file)
    return import_export.import_dhcp_servers(rows, db, user)


@router.get("/export/dhcp-servers")
def export_dhcp_servers(
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    title, headers, rows = import_export.export_dhcp_servers(db, user)
    return _xlsx_response(title, headers, rows, "dhcp_servers.xlsx")


# ------------------------------------------------------------------ 工单类 ----


@router.post("/import/mac-whitelist")
async def import_mac_whitelist(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    _ensure_ie_enabled(db)
    rows = await _read_rows(file)
    return import_export.import_mac_whitelist(rows, db, user)


@router.get("/export/mac-whitelist")
def export_mac_whitelist(
    status: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    _ensure_ie_enabled(db)
    title, headers, rows = import_export.export_mac_whitelist(db, status or None, user)
    return _xlsx_response(title, headers, rows, "mac_whitelist.xlsx")


@router.post("/import/ip-binding")
async def import_ip_binding(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    _ensure_ie_enabled(db)
    rows = await _read_rows(file)
    return import_export.import_ip_bindings(rows, db, user)


@router.get("/export/ip-binding")
def export_ip_binding(
    status: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    _ensure_ie_enabled(db)
    title, headers, rows = import_export.export_ip_bindings(db, status or None, user)
    return _xlsx_response(title, headers, rows, "ip_binding.xlsx")


@router.post("/import/international")
async def import_international(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    _ensure_ie_enabled(db)
    rows = await _read_rows(file)
    return import_export.import_international(rows, db, user)


@router.get("/export/international")
def export_international(
    status: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    _ensure_ie_enabled(db)
    title, headers, rows = import_export.export_international(db, status or None, user)
    return _xlsx_response(title, headers, rows, "international.xlsx")


# -------------------------------------------------------------- 整库备份还原 ----


@router.get("/export/database")
def export_database(
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    """导出 NetAuto 全库 JSON 快照（仅 SQLite）。"""
    snapshot = db_backup.dump_database(db)
    payload = json.dumps(snapshot, ensure_ascii=False, indent=2, default=str)
    total_rows = sum(len(rows) for rows in snapshot["tables"].values())
    audit(user, "export", "database", "", f"整库备份导出: 共{total_rows}行数据")
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    return StreamingResponse(
        io.BytesIO(payload.encode("utf-8")),
        media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename=netauto_backup_{stamp}.json"},
    )


@router.post("/import/database")
async def import_database(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    """上传 NetAuto 全库 JSON 快照，清空并按快照恢复。"""
    content = await file.read()
    try:
        snapshot = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"备份文件解析失败: {exc}") from exc

    result = db_backup.restore_database(db, snapshot)
    audit(
        user,
        "import",
        "database",
        "",
        f"整库还原完成: 共还原{result['restored_rows']}行; 还原前备份: {result['backup_before_restore']}",
    )
    return result
