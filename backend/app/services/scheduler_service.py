import logging
import threading
import time
from datetime import datetime, timezone

from app.core.db import SessionLocal
from app.core.log_setup import cleanup_old_logs
from app.core.timeutil import next_cron_run
from app.models import Collector, Device, ScheduledTask, ScheduledTaskRun
from app.models.base import utcnow
from app.services.backup_service import create_backup
from app.services.collector_service import create_runs
from app.services.device_service import open_driver
from app.services.discovery_service import run_discover_task
from app.services.locks import device_lock
from app.services.task_runner import dispatch_collector_runs
from app.services.transfer_service import (
    TRANSFER_FILE_RETENTION_DAYS,
    cleanup_expired_transfer_files,
)

logger = logging.getLogger(__name__)

_local_stop = threading.Event()
_local_thread: threading.Thread | None = None


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def resolve_scheduled_task_devices(db, scheduled_task: ScheduledTask) -> list[Device]:
    target_ids = [item.device_id for item in scheduled_task.targets if item.device_id]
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
    run: ScheduledTaskRun,
    status: str,
    total: int,
    succeeded: int,
    failed: int,
    message: str,
) -> ScheduledTaskRun:
    run.status = status
    run.total = total
    run.succeeded = succeeded
    run.failed = failed
    # 运行消息完整保存（如自动发现的失败明细不再截断条数与长度）
    run.message = message or ""
    run.finished_at = utcnow()
    db.commit()
    db.refresh(run)
    return run


def execute_scheduled_task(
    db,
    scheduled_task: ScheduledTask,
    trigger: str = "cron",
    username: str = "",
) -> ScheduledTaskRun:
    run = ScheduledTaskRun(
        scheduled_task_id=scheduled_task.id,
        scheduled_task_name=scheduled_task.name,
        kind=scheduled_task.kind,
        trigger=trigger,
        status="running",
        created_by=username or ("scheduler" if trigger == "cron" else ""),
        started_at=utcnow(),
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    try:
        # 传输文件清理只处理服务端中转文件，不依赖设备；
        # 没有对应的定时任务时后端不会执行任何清理
        if scheduled_task.kind == "transfer_cleanup":
            retention_days = scheduled_task.retention_days or TRANSFER_FILE_RETENTION_DAYS
            cleaned = cleanup_expired_transfer_files(retention_days=retention_days)
            return _finish_run(
                db,
                run,
                "success",
                1,
                1,
                0,
                f"已清理 {cleaned} 个任务的中转文件（保留 {retention_days} 天）",
            )

        if scheduled_task.kind == "discover":
            # 设备自动发现按任务配置的 IP / 网段扫描，不依赖已登记的本地设备
            result = run_discover_task(db, scheduled_task)
            return _finish_run(
                db,
                run,
                result["status"],
                result["total"],
                result["succeeded"],
                result["failed"],
                result["message"],
            )

        devices = resolve_scheduled_task_devices(db, scheduled_task)
        run.total = len(devices)
        db.commit()

        kind = scheduled_task.kind
        if kind in ("collector", "inspect"):
            collector_ids = [int(item) for item in (scheduled_task.collector_ids or []) if item]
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
                        # 定时保存使用 Netmiko 官方 save_config()，由 Netmiko 处理厂商确认交互
                        driver.save_config_official()
                    succeeded += 1
                except Exception as exc:
                    failed += 1
                    errors.append(f"{device.name}: {exc}")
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
        logger.exception("执行定时任务 %s 失败", scheduled_task.name)
        return _finish_run(db, run, "failed", run.total, 0, 0, str(exc))


def check_due_scheduled_tasks() -> None:
    db = SessionLocal()
    try:
        now = utcnow()
        scheduled_tasks = db.query(ScheduledTask).filter(ScheduledTask.enabled.is_(True)).all()
        for scheduled_task in scheduled_tasks:
            next_run = _aware(scheduled_task.next_run_at)
            if next_run is None:
                scheduled_task.next_run_at = next_cron_run(scheduled_task.cron, now)
                db.commit()
                continue
            if next_run > now:
                continue
            try:
                execute_scheduled_task(db, scheduled_task, trigger="cron")
            except Exception:
                logger.exception("执行定时任务 %s 失败", scheduled_task.name)
            scheduled_task.last_run_at = now
            scheduled_task.next_run_at = next_cron_run(scheduled_task.cron, now)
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
            check_due_scheduled_tasks()
        except Exception:
            logger.exception("本地定时任务调度器执行失败")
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
