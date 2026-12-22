from fastapi import APIRouter, Depends

from app.core.config import get_settings
from app.core.deps import require_admin
from app.core.log_setup import (
    BACKEND_LOG_SERVICES,
    backend_log_dir,
    frontend_log_path,
    service_log_path,
)
from app.models import User
from app.services.settings_service import get_runtime_settings

router = APIRouter(prefix="/log-files", tags=["系统管理-日志文件"])


@router.get("/info")
def log_info(_: User = Depends(require_admin)):
    """返回日志目录、各服务日志文件信息与当前轮转策略（供系统设置页展示）。"""
    settings = get_settings()
    runtime = get_runtime_settings()
    root = settings.log_path
    service_logs = []
    for name in BACKEND_LOG_SERVICES:
        path = service_log_path(name)
        exists = path.exists()
        service_logs.append(
            {
                "service": name,
                "path": str(path),
                "exists": exists,
                "size": path.stat().st_size if exists else 0,
            }
        )
    frontend_log = frontend_log_path()
    frontend_exists = frontend_log.exists()
    return {
        "log_dir": str(root),
        "backend_log_dir": str(backend_log_dir()),
        "frontend_log": str(frontend_log),
        "frontend_log_exists": frontend_exists,
        "frontend_log_size": frontend_log.stat().st_size if frontend_exists else 0,
        "service_logs": service_logs,
        "rotation": runtime.log_rotation,
        "when": runtime.log_when,
        "max_bytes": runtime.log_max_bytes,
        "backup_count": runtime.log_backup_count,
    }
