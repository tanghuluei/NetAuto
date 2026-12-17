from fastapi import APIRouter, Depends

from app.core.config import get_settings
from app.core.deps import require_admin
from app.core.log_setup import app_log_path
from app.models import User
from app.services.settings_service import get_runtime_settings

router = APIRouter(prefix="/log-files", tags=["系统管理-日志文件"])


@router.get("/info")
def log_info(_: User = Depends(require_admin)):
    settings = get_settings()
    runtime = get_runtime_settings()
    root = settings.log_path
    app_log = app_log_path()
    return {
        "log_dir": str(root),
        "app_log": str(app_log),
        "app_log_exists": app_log.exists(),
        "app_log_size": app_log.stat().st_size if app_log.exists() else 0,
        "rotation": runtime.log_rotation,
        "when": runtime.log_when,
        "max_bytes": runtime.log_max_bytes,
        "backup_count": runtime.log_backup_count,
    }
