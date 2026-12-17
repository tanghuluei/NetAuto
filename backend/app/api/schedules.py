from datetime import datetime

from croniter import croniter
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.api.serializers import schedule_dict, schedule_run_dict
from app.core.system_log import write_system_log
from app.core.db import get_db
from app.core.deps import get_current_user, require_admin
from app.models import (
    Collector,
    Device,
    Schedule,
    ScheduleRun,
    ScheduleTarget,
    User,
)
from app.models.base import utcnow
from app.schemas import ScheduleIn
from app.services.scheduler_service import execute_schedule

router = APIRouter(prefix="/schedules", tags=["网络自动化-自动任务"])


def _get_schedule(db: Session, schedule_id: int) -> Schedule:
    schedule = db.get(Schedule, schedule_id)
    if schedule is None:
        raise HTTPException(status_code=404, detail="自动任务不存在")
    return schedule


def _next_run(cron: str) -> datetime:
    try:
        return croniter(cron, utcnow()).get_next(datetime)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=f"cron 表达式不合法: {exc}") from exc


def _validate_refs(db: Session, payload: ScheduleIn) -> list[Device]:
    # 传输文件清理不面向设备，无需目标设备与采集模板
    if payload.kind == "transfer_cleanup":
        return []
    if payload.kind in ("collector", "inspect"):
        if not payload.collector_ids:
            raise HTTPException(status_code=400, detail="自动巡检必须至少选择一个采集模板")
        collectors = (
            db.query(Collector)
            .filter(Collector.id.in_(payload.collector_ids))
            .all()
        )
        if len(collectors) != len(set(payload.collector_ids)):
            raise HTTPException(status_code=400, detail="部分采集模板不存在")
    if not payload.device_ids:
        raise HTTPException(status_code=400, detail="请至少选择一台目标设备")
    devices = (
        db.query(Device)
        .filter(Device.id.in_(payload.device_ids))
        .order_by(Device.id)
        .all()
    )
    if len(devices) != len(set(payload.device_ids)):
        raise HTTPException(status_code=400, detail="部分目标设备不存在")
    return devices


def _save_targets(db: Session, schedule: Schedule, devices: list[Device]) -> None:
    schedule.targets.clear()
    db.flush()
    for device in devices:
        schedule.targets.append(
            ScheduleTarget(device_id=device.id, device_name=device.name)
        )


@router.get("")
def list_schedules(
    _: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    items = db.query(Schedule).order_by(Schedule.id.desc()).all()
    return {"items": [schedule_dict(s) for s in items], "total": len(items)}


@router.post("")
def create_schedule(
    payload: ScheduleIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    devices = _validate_refs(db, payload)
    schedule = Schedule(
        name=payload.name,
        kind=payload.kind,
        collector_ids=payload.collector_ids,
        cron=payload.cron,
        enabled=payload.enabled,
        retention_days=payload.retention_days,
        next_run_at=_next_run(payload.cron),
    )
    db.add(schedule)
    db.flush()
    _save_targets(db, schedule, devices)
    db.commit()
    db.refresh(schedule)
    write_system_log(
        user,
        "schedule.create",
        "schedule",
        {"name": schedule.name, "kind": schedule.kind, "devices": len(devices)},
        request,
    )
    return schedule_dict(schedule)


@router.put("/{schedule_id}")
def update_schedule(
    schedule_id: int,
    payload: ScheduleIn,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    schedule = _get_schedule(db, schedule_id)
    devices = _validate_refs(db, payload)
    schedule.name = payload.name
    schedule.kind = payload.kind
    schedule.collector_ids = payload.collector_ids
    if schedule.cron != payload.cron:
        schedule.next_run_at = _next_run(payload.cron)
    schedule.cron = payload.cron
    schedule.enabled = payload.enabled
    schedule.retention_days = payload.retention_days
    _save_targets(db, schedule, devices)
    db.commit()
    db.refresh(schedule)
    write_system_log(user, "schedule.update", "schedule", {}, request)
    return schedule_dict(schedule)


@router.post("/{schedule_id}/run")
def run_schedule_now(
    schedule_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    schedule = _get_schedule(db, schedule_id)
    run = execute_schedule(db, schedule, trigger="manual", username=user.username)
    schedule.last_run_at = utcnow()
    db.commit()
    write_system_log(user, "schedule.run", "schedule", {"run_id": run.id}, request)
    return {"schedule": schedule_dict(schedule), "run": schedule_run_dict(run)}


@router.get("/{schedule_id}/runs")
def list_schedule_runs(
    schedule_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _get_schedule(db, schedule_id)
    query = db.query(ScheduleRun).filter(ScheduleRun.schedule_id == schedule_id)
    total = query.count()
    runs = (
        query.order_by(ScheduleRun.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [schedule_run_dict(r) for r in runs], "total": total}


@router.delete("/{schedule_id}")
def delete_schedule(
    schedule_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    schedule = _get_schedule(db, schedule_id)
    db.delete(schedule)
    db.commit()
    write_system_log(user, "schedule.delete", "schedule", {}, request)
    return {"ok": True}
