from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app import __version__
from app.core.system_log import write_system_log
from app.core.config import get_settings
from app.core.db import engine, get_db
from app.core.deps import get_current_user, require_admin
from app.models import Backup, Device, User
from app.schemas import LayoutDefaultsIn, SystemSettingsUpdate
from app.services.file_server_service import (
    get_file_server_status,
    sync_file_servers,
)
from app.services.settings_service import (
    get_public_settings,
    get_settings_items,
    update_settings,
)
from app.services.ui_layout_service import (
    get_layout_defaults,
    save_layout_defaults,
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
        {"keys": list(payload.values.keys())},
        request,
    )
    # 文件服务配置由 update_settings 在保存后立即应用，这里一并返回最新运行状态
    return {"items": items, "file_server": get_file_server_status()}


@router.get("/file-server/status")
def file_server_status(_: User = Depends(require_admin)):
    """获取内嵌 FTP/TFTP 服务运行状态。"""
    return get_file_server_status()


@router.post("/file-server/apply")
def apply_file_server(
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """重新读取已保存配置并应用 FTP/TFTP 服务（用于启动失败后重试）。"""
    status = sync_file_servers(db)
    errors = [
        f"{name}：{info.get('error')}"
        for name, info in (("FTP", status.get("ftp")), ("TFTP", status.get("tftp")))
        if info and info.get("error")
    ]
    write_system_log(
        admin,
        "file_server.apply",
        "file_server",
        {
            "ftp_running": bool((status.get("ftp") or {}).get("running")),
            "tftp_running": bool((status.get("tftp") or {}).get("running")),
            "errors": errors,
        },
        request,
    )
    return status


@router.get("/layout-defaults")
def read_layout_defaults(_: User = Depends(get_current_user)):
    """所有登录用户读取全局默认布局，用于启动 / 切换页面时同步本地记录。"""
    return get_layout_defaults()


@router.put("/layout-defaults")
def write_layout_defaults(
    payload: LayoutDefaultsIn,
    request: Request,
    admin: User = Depends(require_admin),
):
    """管理员保存当前布局为全局默认值；版本号递增后所有浏览器会强制覆盖。"""
    try:
        result = save_layout_defaults(
            page_sizes=payload.page_sizes,
            table_widths=payload.table_widths,
            username=admin.username,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"保存全局默认布局失败：{exc}") from exc
    write_system_log(
        admin,
        "settings.layout_defaults.update",
        "system_setting",
        {
            "version": result["version"],
            "page_size_keys": len(result["page_sizes"]),
            "table_keys": len(result["table_widths"]),
        },
        request,
    )
    return result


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
