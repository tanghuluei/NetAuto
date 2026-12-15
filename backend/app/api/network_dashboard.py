"""业务工单工作台与下发日志接口。"""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import require_admin, require_applicant, require_approver
from app.models import User
from app.services.network import dashboard as network_dashboard
from app.services.network.deploy_log import clear_deploy_log, read_deploy_log

router = APIRouter(prefix="/network", tags=["业务工单-工作台"])


@router.get("/stats")
def stats(
    db: Session = Depends(get_db), user: User = Depends(require_applicant)
):
    return network_dashboard.stats(db, user)


@router.get("/my-requests")
def my_requests(
    limit: int = 20,
    db: Session = Depends(get_db),
    user: User = Depends(require_applicant),
):
    return network_dashboard.my_requests(db, user, limit=limit)


@router.get("/pending-tasks")
def pending_tasks(
    limit: int = 50,
    db: Session = Depends(get_db),
    user: User = Depends(require_approver),
):
    return network_dashboard.pending_tasks(db, user, limit=limit)


@router.get("/deploy-logs")
def deploy_logs(
    lines: int = 200,
    keyword: str = "",
    level: str = "",
    _: User = Depends(require_admin),
):
    return read_deploy_log(lines=min(max(1, lines), 2000), keyword=keyword or None, level=level or None)


@router.delete("/deploy-logs")
def clear_deploy_logs(
    before_days: int = 0,
    _: User = Depends(require_admin),
):
    deleted = clear_deploy_log(before_days=max(0, before_days))
    return {"message": f"已清理 {deleted} 行下发日志", "deleted": deleted}
