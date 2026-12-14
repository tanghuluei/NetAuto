from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.serializers import backup_dict, batch_deploy_dict
from app.core.config import get_settings
from app.core.db import get_db
from app.core.deps import get_current_user
from app.models import Backup, BatchDeployTask, Device, User
from app.services.network import dashboard as network_dashboard

router = APIRouter(prefix="/dashboard", tags=["仪表盘"])


@router.get("/summary")
def summary(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # 执行记录所有账号可见，列表内展示创建人
    task_query = db.query(BatchDeployTask)
    backup_query = db.query(Backup)

    device_total = db.query(func.count(Device.id)).scalar() or 0
    status_rows = (
        db.query(Device.status, func.count(Device.id)).group_by(Device.status).all()
    )
    status_counts = {status: count for status, count in status_rows}

    vendor_rows = (
        db.query(Device.vendor, func.count(Device.id))
        .group_by(Device.vendor)
        .order_by(func.count(Device.id).desc())
        .all()
    )

    task_total = task_query.count()
    task_rows = (
        task_query.with_entities(
            BatchDeployTask.status, func.count(BatchDeployTask.id)
        )
        .group_by(BatchDeployTask.status)
        .all()
    )
    task_counts = {status: count for status, count in task_rows}
    state_rows = task_query.filter(BatchDeployTask.status == "success").count()
    finished = state_rows + sum(
        task_counts.get(s, 0) for s in ("failed", "partial")
    )
    success_rate = round(state_rows * 100 / finished, 1) if finished else 0.0

    tz = ZoneInfo(get_settings().timezone)
    today_start = (
        datetime.now(tz)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc)
    )
    today_tasks = task_query.filter(
        BatchDeployTask.created_at >= today_start
    ).count()
    today_backups = backup_query.filter(Backup.created_at >= today_start).count()

    recent_tasks = (
        task_query.order_by(BatchDeployTask.id.desc()).limit(5).all()
    )
    recent_backups = (
        backup_query.order_by(Backup.id.desc()).limit(5).all()
    )

    return {
        "devices": {
            "total": device_total,
            "online": status_counts.get("online", 0),
            "offline": status_counts.get("offline", 0) + status_counts.get("error", 0),
            "unknown": status_counts.get("unknown", 0),
        },
        "tasks": {
            "total": task_total,
            "running": task_counts.get("running", 0) + task_counts.get("pending", 0),
            "success": task_counts.get("success", 0),
            "failed": task_counts.get("failed", 0) + task_counts.get("partial", 0),
        },
        "success_rate": success_rate,
        "vendors": [{"vendor": v, "count": c} for v, c in vendor_rows],
        "recent_tasks": [batch_deploy_dict(t) for t in recent_tasks],
        "recent_backups": [backup_dict(b) for b in recent_backups],
        "today": {"tasks": today_tasks, "backups": today_backups},
        # 网络管理业务概览：按角色返回全量或本人统计，并附带少量待办/我的申请
        "network": {
            **network_dashboard.stats(db, user),
            "my_requests": network_dashboard.my_requests(db, user, limit=5),
            "pending_tasks": network_dashboard.pending_tasks(db, user, limit=5),
        },
    }
