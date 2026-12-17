"""业务工单工作台与业务日志接口。"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import require_admin, require_applicant, require_approver
from app.models import User
from app.services.network import dashboard as network_dashboard
from app.services.network.deploy_log import read_deploy_log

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


def _map_legacy_operators(db: Session, items: list[dict]) -> None:
    """历史日志操作人存的是姓名，展示时尽量还原为用户名。"""
    users = db.query(User.id, User.username, User.full_name).all()
    usernames = {user.username for user in users if user.username}
    candidates: dict[str, set[str]] = {}
    for user in users:
        full_name = (user.full_name or "").strip()
        if full_name and full_name not in usernames:
            candidates.setdefault(full_name, set()).add(user.username)
    name_map = {
        full_name: next(iter(names))
        for full_name, names in candidates.items()
        if len(names) == 1
    }
    for item in items:
        operator = item.get("operator", "")
        if operator in name_map:
            item["operator"] = name_map[operator]


@router.get("/business-logs")
def business_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    level: str = "",
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    result = read_deploy_log(
        page=page,
        page_size=page_size,
        keyword=q.strip() or None,
        level=level.strip() or None,
    )
    _map_legacy_operators(db, result["items"])
    return result
