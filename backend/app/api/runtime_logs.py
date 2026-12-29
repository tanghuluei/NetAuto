from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.deps import require_admin
from app.models import User
from app.services.runtime_log_service import read_runtime_logs

router = APIRouter(prefix="/runtime-logs", tags=["系统管理-运行日志"])


@router.get("")
def list_runtime_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    service: str = "",
    level: str = "",
    _: User = Depends(require_admin),
):
    """只读返回 backend.log 各服务当前活跃日志中的关键信息（不写数据库）。

    - service：api / file-server / radius-server / celery-worker / celery-beat / watchdog；
    - level：空为全部关键信息，warning 仅警告，error 包含错误与严重；
    - q：空格分隔多关键词，全部命中才匹配。
    """
    try:
        return read_runtime_logs(
            page=page,
            page_size=page_size,
            keyword=q.strip() or None,
            service=service.strip() or None,
            level=level.strip() or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
