"""服务器配置 - 文件服务器（内嵌 FTP / TFTP）接口。"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.deps import require_admin
from app.core.db import get_db
from app.core.system_log import write_system_log
from app.models import User
from app.schemas import SystemSettingsUpdate
from app.services.file_server_service import get_file_server_status
from app.services.settings_service import (
    get_file_server_items,
    update_file_server_settings,
)

router = APIRouter(prefix="/file-server", tags=["服务器配置-文件服务器"])


@router.get("/config")
def read_file_server_config(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    """读取文件服务器配置项，密码返回掩码明文与 has_value。"""
    return {"items": get_file_server_items(db)}


@router.put("/config")
def save_file_server_config(
    payload: SystemSettingsUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """保存文件服务器配置并立即启停 FTP / TFTP 服务，返回最新配置与运行状态。"""
    try:
        items = update_file_server_settings(db, payload.values, admin.username)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "file_server.config_update",
        "file_server",
        {"keys": list(payload.values.keys())},
        request,
    )
    return {"items": items, "status": get_file_server_status()}


@router.get("/status")
def file_server_status(_: User = Depends(require_admin)):
    """获取内嵌 FTP/TFTP 服务运行状态。"""
    return get_file_server_status()
