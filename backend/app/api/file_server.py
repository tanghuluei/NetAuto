"""服务器配置 - 文件服务器（独立 FTP / TFTP 进程）接口。"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.deps import require_admin
from app.core.db import get_db
from app.core.system_log import write_system_log
from app.models import User
from app.schemas import SystemSettingsUpdate
from app.servers.file_server import (
    file_server_config_hash,
    get_file_server_status,
    load_file_server_config,
    wait_for_file_server_apply,
)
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
    """保存文件服务器配置并等待独立进程应用，返回最新配置与运行状态。"""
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
    # 配置写入数据库后由独立文件服务器进程轮询热加载；短暂等待其回报最新配置状态
    db.expire_all()
    expected_hash = file_server_config_hash(load_file_server_config(db))
    wait_for_file_server_apply(expected_hash)
    return {"items": items, "status": get_file_server_status(db)}


@router.get("/status")
def file_server_status(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    """获取独立文件服务器进程心跳与 FTP/TFTP 运行状态。"""
    return get_file_server_status(db)
