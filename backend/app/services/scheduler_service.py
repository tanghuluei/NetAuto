import logging
import threading
import time
from datetime import datetime, timezone

from croniter import croniter

from app.core.db import SessionLocal
from app.core.log_setup import cleanup_old_logs
from app.models import Collector, Device, Schedule, ScheduleRun
from app.models.base import utcnow
from app.services.backup_service import create_backup
from app.services.collector_service import create_runs
from app.services.device_service import mark_online, open_driver
from app.services.locks import device_lock
from app.services.task_runner import dispatch_collector_runs

logger = logging.getLogger(__name__)

_local_stop = threading.Event()
_local_thread: threading.Thread | None = None


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def resolve_schedule_devices(db, schedule: Schedule) -> list[Device]:
    target_ids = [item.device_id for item in schedule.targets if item.device_id]
    if not target_ids:
        return []
    return (
        db.query(Device)
        .filter(Device.id.in_(target_ids))
        .order_by(Device.id)
        .all()
    )


def _finish_run(
    db,
    run: ScheduleRun,
    status: str,
    total: int,
    succeeded: int,
    failed: int,
    message: str,
) -> ScheduleRun:
    run.status = status
    run.total = total
    run.succeeded = succeeded
    run.failed = failed
    run.message = (message or "")[:4000]
    run.finished_at = utcnow()
    db.commit()
    db.refresh(run)
    return run


def execute_schedule(
    db,
    schedule: Schedule,
    trigger: str = "cron",
    username: str = "",
) -> ScheduleRun:
    run = ScheduleRun(
        schedule_id=schedule.id,
        schedule_name=schedule.name,
        kind=schedule.kind,
        trigger=trigger,
        status="running",
        created_by=username or ("scheduler" if trigger == "cron" else ""),
        started_at=utcnow(),
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    try:
        devices = resolve_schedule_devices(db, schedule)
        run.total = len(devices)
        db.commit()

        kind = schedule.kind
        if kind in ("collector", "inspect"):
            collector_ids = [int(item) for item in (schedule.collector_ids or []) if item]
            collectors = [
                db.get(Collector, collector_id) for collector_id in collector_ids
            ]
            valid_collectors = [item for item in collectors if item is not None]
            if not valid_collectors:
                return _finish_run(
                    db, run, "failed", len(devices), 0, 0, "采集模板不存在"
                )
            collector_runs = []
            for collector in valid_collectors:
                collector_runs.extend(
                    create_runs(
                        db,
                        collector,
                        [device.id for device in devices],
                        username or "scheduler",
                    )
                )
            if not collector_runs:
                return _finish_run(
                    db, run, "failed", len(devices), 0, 0, "没有匹配采集模板厂商的目标设备"
                )
            dispatch_collector_runs([item.id for item in collector_runs])
            return _finish_run(
                db,
                run,
                "success",
                len(collector_runs),
                len(collector_runs),
                0,
                f"已按 {len(valid_collectors)} 个采集模板提交 {len(collector_runs)} 个采集任务",
            )

        if kind == "save":
            succeeded = 0
            failed = 0
            errors: list[str] = []
            for device in devices:
                driver = None
                try:
                    with device_lock(device.id):
                        driver = open_driver(device)
                        driver.connect()
                        driver.save_config()
                    mark_online(db, device, "自动保存配置成功")
                    succeeded += 1
                except Exception as exc:
                    failed += 1
                    errors.append(f"{device.name}: {exc}")
                    device.status = "error"
                    device.last_message = str(exc)[:4000]
                    db.commit()
                finally:
                    if driver is not None:
                        try:
                            driver.disconnect()
                        except Exception:
                            pass
            status = "success" if failed == 0 else ("partial" if succeeded else "failed")
            message = f"成功 {succeeded} 台，失败 {failed} 台"
            if errors:
                message += "；" + "；".join(errors[:5])
            return _finish_run(db, run, status, len(devices), succeeded, failed, message)

        # 默认按自动备份处理
        succeeded = 0
        failed = 0
        errors = []
        for device in devices:
            try:
                create_backup(db, device, "scheduled", username or "scheduler")
                succeeded += 1
            except Exception as exc:
                failed += 1
                errors.append(f"{device.name}: {exc}")
        status = "success" if failed == 0 else ("partial" if succeeded else "failed")
        message = f"成功 {succeeded} 台，失败 {failed} 台"
        if errors:
            message += "；" + "；".join(errors[:5])
        return _finish_run(db, run, status, len(devices), succeeded, failed, message)
    except Exception as exc:
        logger.exception("执行自动任务 %s 失败", schedule.name)
        return _finish_run(db, run, "failed", run.total, 0, 0, str(exc))


def check_due_schedules() -> None:
    db = SessionLocal()
    try:
        now = utcnow()
        schedules = db.query(Schedule).filter(Schedule.enabled.is_(True)).all()
        for schedule in schedules:
            next_run = _aware(schedule.next_run_at)
            if next_run is None:
                schedule.next_run_at = croniter(schedule.cron, now).get_next(datetime)
                db.commit()
                continue
            if next_run > now:
                continue
            try:
                execute_schedule(db, schedule, trigger="cron")
            except Exception:
                logger.exception("执行自动任务 %s 失败", schedule.name)
            schedule.last_run_at = now
            schedule.next_run_at = croniter(schedule.cron, now).get_next(datetime)
            db.commit()
    finally:
        db.close()


_LOOP_SECONDS = 30
_LOG_CLEANUP_INTERVAL = 3600
_last_log_cleanup = 0.0


def maybe_cleanup_logs() -> None:
    """所有类型日志按「保留历史日志文件数」定期自动清理。"""
    global _last_log_cleanup
    now = time.monotonic()
    if _last_log_cleanup and now - _last_log_cleanup < _LOG_CLEANUP_INTERVAL:
        return
    _last_log_cleanup = now
    try:
        removed = cleanup_old_logs(runtime=True)
        if removed:
            logger.info("自动清理过期日志文件 %s 个", removed)
    except Exception:
        logger.exception("自动清理过期日志失败")


def _local_loop() -> None:
    while not _local_stop.wait(_LOOP_SECONDS):
        try:
            check_due_schedules()
        except Exception:
            logger.exception("本地自动任务调度器执行失败")
        try:
            maybe_cleanup_logs()
        except Exception:
            logger.exception("日志清理调度执行失败")


def start_local_scheduler() -> None:
    """开发 / eager 模式下用进程内线程执行到期任务。"""
    global _local_thread
    if _local_thread is not None and _local_thread.is_alive():
        return
    _local_stop.clear()
    _local_thread = threading.Thread(
        target=_local_loop, name="netauto-local-scheduler", daemon=True
    )
    _local_thread.start()


def stop_local_scheduler() -> None:
    _local_stop.set()
