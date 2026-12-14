from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app import __version__
from app.core.system_log import write_system_log
from app.core.config import get_settings
from app.core.db import engine, get_db
from app.core.deps import get_current_user, require_admin
from app.models import Backup, Device, User
from app.schemas import SystemSettingsUpdate
from app.services.settings_service import (
    get_public_settings,
    get_settings_items,
    update_settings,
)

router = APIRouter(prefix="/settings", tags=["系统管理-系统设置"])


@router.get("/public")
def public_settings(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    # 附带当前用户的业务工单审批权限，供前端菜单/按钮控制
    return get_public_settings(db, user)


@router.get("")
def list_settings(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    return {"items": get_settings_items(db)}


@router.put("")
def save_settings(
    payload: SystemSettingsUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        items = update_settings(db, payload.values, admin.username)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "settings.update",
        "system_setting",
        "",
        {"keys": list(payload.values.keys())},
        request,
    )
    return {"items": items}


@router.get("/system-info")
def system_info(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    settings = get_settings()
    return {
        "app_name": settings.app_name,
        "version": __version__,
        "app_env": settings.app_env,
        "task_mode": settings.task_mode,
        "database": engine.dialect.name,
        "timezone": settings.timezone,
        "server_time": datetime.now(timezone.utc).isoformat(),
        "device_count": db.query(Device).count(),
        "backup_count": db.query(Backup).count(),
        "mock_driver_enabled": settings.enable_mock_driver,
    }
