import logging
import threading
import time
from datetime import datetime, timezone

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.log_setup import cleanup_old_logs
from app.core.timeutil import next_cron_run, prev_cron_run
from app.models import Collector, Device, ScheduledTask, ScheduledTaskRun
from app.models.base import utcnow
from app.services.backup_service import create_backup
from app.services.collector_service import create_runs
from app.services.device_service import open_driver
from app.services.discovery_service import run_discover_task
from app.services.ldap_service import (
    get_ldap_config,
)
from app.services.locks import device_lock
from app.services.task_runner import (
    celery_beat_heartbeat_alive,
    celery_runtime_status,
    dispatch_collector_runs,
    dispatch_ldap_sync,
    dispatch_scheduled_task,
)
from app.services.transfer_service import (
    TRANSFER_FILE_RETENTION_DAYS,
    cleanup_expired_transfer_files,
)

logger = logging.getLogger(__name__)

_local_stop = threading.Event()
_local_thread: threading.Thread | None = None
_celery_monitor_stop = threading.Event()
_celery_monitor_thread: threading.Thread | None = None
# Celery 运行状态监控周期与 Beat 启动宽限期（Beat 启动后需等待心跳任务写入心跳键）
_CELERY_MONITOR_INTERVAL_SECONDS = 15
_CELERY_BEAT_STARTUP_GRACE_SECONDS = 45
_ldap_sync_lock = threading.Lock()
# 记录内存中最近一次已派发的 Cron 时间点，不持久化，避免同一次触发重复派发后台同步
_last_ldap_sync_slot: datetime | None = None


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


def _new_scheduled_run(
    scheduled_task: ScheduledTask,
    trigger: str,
    username: str,
) -> ScheduledTaskRun:
    """构造排队中的运行记录；实际执行由后台任务（Celery / 本地线程）完成。"""
    return ScheduledTaskRun(
        scheduled_task_id=scheduled_task.id,
        scheduled_task_name=scheduled_task.name,
        kind=scheduled_task.kind,
        trigger=trigger,
        status="queued",
        created_by=username or ("scheduler" if trigger == "cron" else ""),
        started_at=None,
    )


def create_scheduled_task_run(
    db,
    scheduled_task: ScheduledTask,
    trigger: str = "cron",
    username: str = "",
) -> ScheduledTaskRun:
    run = _new_scheduled_run(scheduled_task, trigger, username)
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def _execute_scheduled_task_body(
    db, scheduled_task: ScheduledTask, run: ScheduledTaskRun
) -> ScheduledTaskRun:
    """在后台线程 / Celery worker 中执行具体定时任务逻辑并回写运行记录。"""
    username = run.created_by or "scheduler"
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


def execute_scheduled_task_run(run_id: int) -> None:
    """后台执行指定运行记录：独立数据库会话加载任务，完成或失败后回写状态。"""
    db = SessionLocal()
    try:
        run = db.get(ScheduledTaskRun, run_id)
        if run is None:
            logger.warning("定时任务运行记录不存在或已删除: run=%s", run_id)
            return
        # 原子将 queued 更新为 running，避免 Celery 重投 / 重复派发并发执行同一记录
        claimed = (
            db.query(ScheduledTaskRun)
            .filter(
                ScheduledTaskRun.id == run_id,
                ScheduledTaskRun.status == "queued",
            )
            .update(
                {
                    ScheduledTaskRun.status: "running",
                    ScheduledTaskRun.started_at: utcnow(),
                },
                synchronize_session=False,
            )
        )
        if claimed != 1:
            db.rollback()
            return
        db.commit()
        db.refresh(run)
        scheduled_task = (
            db.get(ScheduledTask, run.scheduled_task_id)
            if run.scheduled_task_id
            else None
        )
        if scheduled_task is None:
            _finish_run(db, run, "failed", 0, 0, 0, "定时任务不存在或已删除")
            return
        try:
            _execute_scheduled_task_body(db, scheduled_task, run)
        except Exception as exc:
            logger.exception("执行定时任务 %s 失败", scheduled_task.name)
            db.rollback()
            failed_run = db.get(ScheduledTaskRun, run_id)
            if failed_run is not None and failed_run.status in ("queued", "running"):
                _finish_run(
                    db, failed_run, "failed", failed_run.total, 0, 0, str(exc)
                )
    except Exception:
        logger.exception("处理定时任务运行记录 %s 失败", run_id)
    finally:
        db.close()


def execute_scheduled_task(
    db,
    scheduled_task: ScheduledTask,
    trigger: str = "cron",
    username: str = "",
) -> ScheduledTaskRun:
    """创建运行记录并派发到后台执行，立即返回排队中的运行记录。"""
    run = create_scheduled_task_run(db, scheduled_task, trigger, username)
    try:
        dispatch_scheduled_task(run.id)
    except Exception as exc:
        logger.exception("派发定时任务 %s 失败", scheduled_task.name)
        run = _finish_run(db, run, "failed", 0, 0, 0, f"任务派发失败: {exc}")
    return run


def _claim_due_scheduled_task(
    db, scheduled_task: ScheduledTask, now: datetime
) -> ScheduledTaskRun | None:
    """原子抢占一次到期触发并创建排队记录，避免并发检查重复派发同一任务。"""
    next_run = next_cron_run(scheduled_task.cron, now)
    # 以原 next_run_at 作为条件更新，只有成功抢占的检查者才创建运行记录
    updated = (
        db.query(ScheduledTask)
        .filter(
            ScheduledTask.id == scheduled_task.id,
            ScheduledTask.enabled.is_(True),
            ScheduledTask.next_run_at == scheduled_task.next_run_at,
        )
        .update(
            {
                ScheduledTask.last_run_at: now,
                ScheduledTask.next_run_at: next_run,
            },
            synchronize_session=False,
        )
    )
    if updated != 1:
        db.rollback()
        return None
    run = _new_scheduled_run(scheduled_task, "cron", "scheduler")
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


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
                run = _claim_due_scheduled_task(db, scheduled_task, now)
                if run is None:
                    continue
                try:
                    dispatch_scheduled_task(run.id)
                except Exception as exc:
                    logger.exception("派发定时任务 %s 失败", scheduled_task.name)
                    _finish_run(
                        db, run, "failed", 0, 0, 0, f"任务派发失败: {exc}"
                    )
            except Exception:
                logger.exception("检查到期定时任务 %s 失败", scheduled_task.name)
    finally:
        db.close()


# Cron 表达式最小粒度为分钟，仅在其触发后的 60 秒窗口内派发，避免服务恢复后重复补跑
_LDAP_CRON_WINDOW_SECONDS = 60


def _ldap_sync_slot_key(slot: datetime) -> str:
    return f"netauto:ldap_sync:slot:{slot.isoformat()}"


def _claim_ldap_sync_slot(slot: datetime) -> bool:
    """抢占一次 AD 自动同步时段，避免 Celery Beat 与本地兜底调度线程重复派发。

    Celery 模式且 Redis 可用时用 SET NX 做跨进程去重；Redis 不可用时退回进程内锁。
    """
    global _last_ldap_sync_slot
    settings = get_settings()
    if settings.task_mode == "celery":
        client = None
        try:
            import redis

            client = redis.Redis.from_url(
                settings.redis_url, socket_connect_timeout=1, socket_timeout=1
            )
            return bool(client.set(_ldap_sync_slot_key(slot), "1", nx=True, ex=600))
        except Exception:
            logger.warning("Redis 抢占 AD 自动同步时段失败，退回进程内去重", exc_info=True)
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
    with _ldap_sync_lock:
        if _last_ldap_sync_slot == slot:
            return False
        _last_ldap_sync_slot = slot
        return True


def _release_ldap_sync_slot(slot: datetime) -> None:
    """派发失败时释放已抢占的同步时段，允许后续检查重新尝试。"""
    global _last_ldap_sync_slot
    settings = get_settings()
    if settings.task_mode == "celery":
        client = None
        try:
            import redis

            client = redis.Redis.from_url(
                settings.redis_url, socket_connect_timeout=1, socket_timeout=1
            )
            client.delete(_ldap_sync_slot_key(slot))
        except Exception:
            pass
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
    with _ldap_sync_lock:
        if _last_ldap_sync_slot == slot:
            _last_ldap_sync_slot = None


def check_due_ldap_sync(now: datetime | None = None) -> None:
    """检查 AD 域自动同步 Cron 是否到达触发时间，到期仅派发后台任务（Celery / 本地线程）。"""
    db = SessionLocal()
    try:
        config = get_ldap_config(db, include_password=False)
        sync_cron = str(config.get("sync_cron") or "").strip()
        if not config.get("enabled") or not sync_cron:
            return
        current = _aware(now) or utcnow()
        try:
            slot = prev_cron_run(sync_cron, current)
        except Exception:
            logger.exception("AD 域自动同步 Cron 表达式不合法: %s", sync_cron)
            return
        elapsed = (current - slot).total_seconds()
        if elapsed < 0 or elapsed >= _LDAP_CRON_WINDOW_SECONDS:
            return
        if not _claim_ldap_sync_slot(slot):
            return
        try:
            dispatch_ldap_sync("cron")
        except Exception:
            _release_ldap_sync_slot(slot)
            logger.exception("派发 AD 域自动同步任务失败")
    except Exception:
        logger.exception("检查 AD 域自动同步任务失败")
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
            check_due_ldap_sync()
        except Exception:
            logger.exception("本地 AD 域自动同步调度执行失败")
        try:
            maybe_cleanup_logs()
        except Exception:
            logger.exception("日志清理调度执行失败")


def _celery_monitor_loop(initial_healthy: bool) -> None:
    """定期检查 Celery Worker / Beat 状态，失联时动态启动本地调度兜底并记录日志。"""
    was_healthy = initial_healthy
    beat_seen = False
    beat_missing_since: float | None = None
    first_check = True
    last_detail = ""
    while not _celery_monitor_stop.wait(_CELERY_MONITOR_INTERVAL_SECONDS):
        try:
            ready, reason = celery_runtime_status(refresh=True)
            beat_alive = celery_beat_heartbeat_alive() if ready else False
            now = time.monotonic()
            beat_problem = ""
            if beat_alive:
                beat_seen = True
                beat_missing_since = None
            elif beat_seen:
                # 心跳键有 TTL，曾出现过但已不存在说明 Beat 已失联
                beat_problem = "Celery Beat 心跳已过期"
            else:
                if beat_missing_since is None:
                    beat_missing_since = now
                if now - beat_missing_since >= _CELERY_BEAT_STARTUP_GRACE_SECONDS:
                    beat_problem = "启动后未检测到 Celery Beat 心跳"
            healthy = ready and not beat_problem
            if not healthy:
                start_local_scheduler()
                detail = reason if not ready else beat_problem
                # 启动时已由 main 记录不可用告警，首次监控不重复输出；故障原因变化时补记
                if was_healthy or (not first_check and detail != last_detail):
                    logger.warning(
                        "检测到 Celery 运行异常（%s），已启用本地定时调度线程兜底", detail
                    )
                last_detail = detail
            elif not was_healthy:
                logger.info("Celery 运行恢复正常，自动任务继续由 Celery Beat 触发")
                last_detail = ""
            else:
                last_detail = ""
            was_healthy = healthy
            first_check = False
        except Exception:
            logger.exception("Celery 运行状态监控失败")


def start_celery_fallback_monitor(initial_healthy: bool) -> None:
    """Celery 模式下启动后台监控线程，运行中 Worker / Beat 失联时动态回退本地调度。"""
    global _celery_monitor_thread
    if _celery_monitor_thread is not None and _celery_monitor_thread.is_alive():
        return
    _celery_monitor_stop.clear()
    _celery_monitor_thread = threading.Thread(
        target=_celery_monitor_loop,
        args=(initial_healthy,),
        name="netauto-celery-monitor",
        daemon=True,
    )
    _celery_monitor_thread.start()


def stop_celery_fallback_monitor() -> None:
    global _celery_monitor_thread
    _celery_monitor_stop.set()
    thread = _celery_monitor_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=5)
    _celery_monitor_thread = None


def start_local_scheduler() -> None:
    """eager 模式或 Celery 不可用兜底时，用进程内线程执行到期任务。"""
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
