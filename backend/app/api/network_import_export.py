"""业务工单数据导出接口：三类工单 Excel 导出，以及设备 / DHCP 台账导入导出。"""

from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import require_admin
from app.models import User
from app.services.network import config as network_config
from app.services.network import import_export

router = APIRouter(prefix="/network", tags=["业务工单-导入导出"])


def _ensure_ie_enabled(db: Session) -> None:
    if not bool(network_config.get_setting_value(db, "network.import_export_enabled", True)):
        raise HTTPException(status_code=403, detail="工单数据导出功能已在系统配置中关闭")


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


@router.get("/export/mac-whitelist")
def export_mac_whitelist(
    status: str = "",
    keyword: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    _ensure_ie_enabled(db)
    title, headers, rows = import_export.export_mac_whitelist(
        db, status or None, keyword or None, user
    )
    return _xlsx_response(title, headers, rows, "mac_whitelist.xlsx")


@router.get("/export/ip-binding")
def export_ip_binding(
    status: str = "",
    keyword: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    _ensure_ie_enabled(db)
    title, headers, rows = import_export.export_ip_bindings(
        db, status or None, keyword or None, user
    )
    return _xlsx_response(title, headers, rows, "ip_binding.xlsx")


@router.get("/export/international")
def export_international(
    status: str = "",
    keyword: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    _ensure_ie_enabled(db)
    title, headers, rows = import_export.export_international(
        db, status or None, keyword or None, user
    )
    return _xlsx_response(title, headers, rows, "international.xlsx")
