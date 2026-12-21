from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import require_admin
from app.core.system_log import write_system_log
from app.models import NotificationChannel, NotificationLog, User
from app.schemas import NotificationChannelIn, NotificationSendIn
from app.services.notification_service import (
    create_send_log,
    save_channel,
    serialize_channel,
    serialize_log,
)
from app.services.task_runner import dispatch_notification_send

router = APIRouter(prefix="/notifications", tags=["外部通知"])


@router.get("/channels")
def list_channels(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    channels = (
        db.query(NotificationChannel)
        .order_by(NotificationChannel.id.desc())
        .all()
    )
    return {"items": [serialize_channel(item) for item in channels]}


@router.post("/channels")
def create_channel(
    payload: NotificationChannelIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        channel = save_channel(db, payload.model_dump())
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "notification.channel.create",
        "notification_channel",
        {"id": channel.id, "name": channel.name, "type": channel.channel_type},
        request,
    )
    return serialize_channel(channel)


@router.put("/channels/{channel_id}")
def update_channel(
    channel_id: int,
    payload: NotificationChannelIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    channel = db.get(NotificationChannel, channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail="通知渠道不存在")
    try:
        channel = save_channel(db, payload.model_dump(), channel=channel)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "notification.channel.update",
        "notification_channel",
        {"id": channel.id, "name": channel.name, "type": channel.channel_type},
        request,
    )
    return serialize_channel(channel)


@router.delete("/channels/{channel_id}")
def delete_channel(
    channel_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    channel = db.get(NotificationChannel, channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail="通知渠道不存在")
    name = channel.name
    db.delete(channel)
    db.commit()
    write_system_log(
        admin,
        "notification.channel.delete",
        "notification_channel",
        {"id": channel_id, "name": name},
        request,
    )
    return {"ok": True}


@router.post("/channels/{channel_id}/send")
def send_notification(
    channel_id: int,
    payload: NotificationSendIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    "提交外部通知发送任务，由异步后台任务（Celery Worker 或本地线程）实际发送并回写发送记录。"
    channel = db.get(NotificationChannel, channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail="通知渠道不存在")
    if not channel.enabled:
        raise HTTPException(status_code=400, detail="通知渠道已停用")
    log = create_send_log(
        db,
        channel,
        payload.title.strip(),
        payload.content.strip(),
        created_by=admin.username,
    )
    dispatch_notification_send(log.id)
    write_system_log(
        admin,
        "notification.send",
        "notification_channel",
        {"channel_id": channel.id, "channel": channel.name, "log_id": log.id},
        request,
    )
    return {"ok": True, "pending": True, "log_id": log.id, "message": "已提交后台发送"}


@router.get("/logs")
def list_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    channel_id: int | None = None,
    status: str = "",
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(NotificationLog)
    if q:
        term = f"%{q}%"
        query = query.filter(
            NotificationLog.title.ilike(term)
            | NotificationLog.channel_name.ilike(term)
            | NotificationLog.content.ilike(term)
        )
    if channel_id is not None:
        query = query.filter(NotificationLog.channel_id == channel_id)
    if status:
        query = query.filter(NotificationLog.status == status)
    total = query.count()
    logs = (
        query.order_by(NotificationLog.created_at.desc(), NotificationLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [serialize_log(item) for item in logs], "total": total}
