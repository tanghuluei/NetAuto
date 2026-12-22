import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

from sqlalchemy import func

from app.core.db import SessionLocal
from app.core.log_setup import cleanup_old_logs
from app.core.system_log import write_system_log
from app.core.timeutil import next_cron_run
from app.models import Collector, Device, ScheduledTask, ScheduledTaskRun
from app.models.base import utcnow
from app.services.backup_service import create_backup
from app.services.collector_service import create_runs
from app.services.concurrency import clamp_task_concurrency, global_concurrency_slot
from app.services.device_service import open_driver
from app.services.discovery_service import run_discover_task
from app.services.ldap_service import sync_ldap_users
from app.services.locks import endpoint_lock
from app.services.stale_task_recovery import recover_stale_background_tasks
from app.services.task_heartbeat import (
    STALE_PENDING_TASK_HOURS,
    STALE_RUNNING_TASK_HOURS,
    TaskHeartbeat,
)
from app.services.task_history_cleanup import (
    DEFAULT_HISTORY_RETENTION_DAYS,
    cleanup_task_history,
)
from app.services.task_runner import (
    RUNTIME_MODE_CELERY,
    RUNTIME_MODE_DEGRADED,
    begin_runtime_recovery,
    celery_beat_heartbeat_alive,
    celery_runtime_status,
    complete_runtime_recovery,
    dispatch_collector_runs,
    dispatch_scheduled_task,
    fallback_pending_count,
    fallback_queue_idle,
    mark_runtime_degraded,
    runtime_mode,
    set_runtime_monitor_active,
)
from app.services.transfer_service import (
    TRANSFER_FILE_RETENTION_DAYS,
    cleanup_expired_transfer_files,
)

logger = logging.getLogger(__name__)

_local_stop = threading.Event()
_local_thread: threading.Thread | None = None
_local_thread_lock = threading.Lock()
_celery_monitor_stop = threading.Event()
_celery_monitor_thread: threading.Thread | None = None
# Celery 运行状态监控周期与 Beat 启动宽限期（Beat 启动后需等待心跳任务写入心跳键）
_CELERY_MONITOR_INTERVAL_SECONDS = 15
_CELERY_BEAT_STARTUP_GRACE_SECONDS = 45
# 僵尸运行记录回收阈值：queued 超时通常说明任务派发丢失或 Worker 长期不可用；
# running 阈值按最近心跳判断，执行期间每分钟刷新 heartbeat_at，长耗时任务不会被误判为 Worker 中断。
_STALE_QUEUED_RUN_HOURS = STALE_PENDING_TASK_HOURS
_STALE_RUNNING_RUN_HOURS = STALE_RUNNING_TASK_HOURS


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
    """回写运行结果：仅当记录仍为 queued/running 时更新，避免覆盖已被回收/标记失败的记录。"""
    finished_at = utcnow()
    values = {
        "status": status,
        "total": total,
        "succeeded": succeeded,
        "failed": failed,
        # 运行消息完整保存（如自动发现的失败明细不再截断条数与长度）
        "message": message or "",
        "finished_at": finished_at,
    }
    updated = (
        db.query(ScheduledTaskRun)
        .filter(
            ScheduledTaskRun.id == run.id,
            ScheduledTaskRun.status.in_(("queued", "running")),
        )
        .update(values, synchronize_session=False)
    )
    if updated == 0:
        # 运行记录已不在 queued/running（被回收为失败等）：只回写计数与消息，不覆盖终态
        db.query(ScheduledTaskRun).filter(ScheduledTaskRun.id == run.id).update(
            {
                "total": total,
                "succeeded": succeeded,
                "failed": failed,
                "message": message or "",
            },
            synchronize_session=False,
        )
    db.commit()
    # Session 配置 expire_on_commit=False 且此处为条件批量更新：
    # 必须使身份映射中的旧对象过期，确保返回对象读取到最新状态
    run_id = run.id
    db.expire(run)
    refreshed = db.get(ScheduledTaskRun, run_id)
    return refreshed or run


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


def _save_device_config(device_id: int) -> str | None:
    """在进程内全局并发槽位内保存单台设备配置；成功返回 None，失败返回错误信息。"""
    with global_concurrency_slot():
        db = SessionLocal()
        driver = None
        try:
            device = db.get(Device, device_id)
            if device is None:
                return "设备已被删除"
            with endpoint_lock(device.host, device.port):
                driver = open_driver(device)
                driver.connect()
                # 定时保存使用 Netmiko 官方 save_config()，由 Netmiko 处理厂商确认交互
                driver.save_config_official()
            return None
        except Exception as exc:
            return str(exc)
        finally:
            if driver is not None:
                try:
                    driver.disconnect()
                except Exception:
                    pass
            db.close()


def _backup_device_config(device_id: int, username: str) -> str | None:
    """在进程内全局并发槽位内备份单台设备；成功返回 None，失败返回错误信息。"""
    with global_concurrency_slot():
        db = SessionLocal()
        try:
            device = db.get(Device, device_id)
            if device is None:
                return "设备已被删除"
            create_backup(db, device, "scheduled", username or "scheduler")
            return None
        except Exception as exc:
            return str(exc)
        finally:
            db.close()


def _run_device_jobs(
    devices: list[Device],
    concurrency: int,
    worker,
    label: str = "scheduled",
) -> tuple[int, int, list[str]]:
    """按任务并发数执行设备级任务并汇总成功 / 失败数量与错误明细。"""
    device_names = {device.id: device.name for device in devices}
    succeeded = 0
    failed = 0
    errors: list[str] = []

    def record(device_id: int, error: str | None) -> None:
        nonlocal succeeded, failed
        if error is None:
            succeeded += 1
        else:
            failed += 1
            errors.append(f"{device_names.get(device_id, device_id)}: {error}")

    workers = min(concurrency, len(devices)) if devices else 0
    if workers <= 1:
        for device in devices:
            try:
                record(device.id, worker(device.id))
            except Exception as exc:
                record(device.id, str(exc))
        return succeeded, failed, errors
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix=f"{label}-{devices[0].id}"
    ) as pool:
        futures = {pool.submit(worker, device.id): device.id for device in devices}
        for future in as_completed(futures):
            device_id = futures[future]
            try:
                record(device_id, future.result())
            except Exception as exc:
                record(device_id, str(exc))
    return succeeded, failed, errors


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

    # 历史任务记录清理只处理已结束的后台任务历史记录与关联文件，不依赖设备；
    # 仅删除超过保留天数的终态记录，运行中 / 排队中记录与 RADIUS 审计日志不清理
    if scheduled_task.kind == "history_cleanup":
        retention_days = int(
            scheduled_task.retention_days or DEFAULT_HISTORY_RETENTION_DAYS
        )
        stats = cleanup_task_history(db, retention_days)
        labels = (
            ("scheduled_task_runs", "定时任务运行记录"),
            ("batch_deploy_tasks", "批量下发任务"),
            ("batch_deploy_targets", "批量下发目标"),
            ("network_deploy_tasks", "业务工单下发任务"),
            ("network_deploy_targets", "业务工单下发目标"),
            ("collection_tasks", "信息采集任务"),
            ("collector_runs", "采集运行记录"),
            ("config_check_runs", "配置检查运行"),
            ("config_check_results", "配置检查结果"),
            ("transfer_jobs", "文件传输作业"),
            ("transfer_targets", "文件传输目标"),
            ("notification_logs", "外部通知记录"),
            ("report_records", "报表记录"),
            ("ldap_sync_runs", "AD 域同步记录"),
        )
        parts = [
            f"{label} {stats[key]} 条" for key, label in labels if stats.get(key)
        ]
        detail = "、".join(parts) if parts else "没有需要清理的历史记录"
        message = f"已清理 {retention_days} 天前的历史任务记录：{detail}"
        if stats.get("files"):
            message += f"；同步删除任务日志 / 传输中转文件 {stats['files']} 个"
        return _finish_run(db, run, "success", 1, 1, 0, message)

    if scheduled_task.kind == "ldap_sync":
        # AD 域同步任务不依赖本地设备，按 AD 域配置的同步范围与角色策略执行
        trigger = "cron" if run.trigger == "cron" else "manual"
        run_id = run.id
        try:
            # AD 域同步单次执行，不占用设备并发槽位；sync_ldap_users 内部持有
            # 全局命名互斥锁，与页面手动同步互斥，抢锁失败按本次运行失败记录
            stats = sync_ldap_users(db)
        except Exception as exc:
            db.rollback()
            try:
                write_system_log(
                    None,
                    "ldap.sync_auto",
                    "user",
                    {"ok": False, "error": str(exc), "trigger": trigger},
                )
            except Exception:
                logger.exception("记录 AD 域自动同步失败日志失败")
            failed_run = db.get(ScheduledTaskRun, run_id) or run
            return _finish_run(db, failed_run, "failed", 1, 0, 1, str(exc))
        message = (
            f"新增 {stats['created']} 个，更新 {stats['updated']} 个，"
            f"删除 {stats['deleted']} 个，停用 {stats['disabled']} 个，"
            f"跳过同名本地账号 {stats['conflicts']} 个"
        )
        try:
            write_system_log(
                None,
                "ldap.sync_auto",
                "user",
                {"ok": True, "stats": stats, "trigger": trigger},
            )
        except Exception:
            logger.exception("记录 AD 域自动同步日志失败")
        return _finish_run(db, run, "success", 1, 1, 0, message)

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

    # 定时任务并发数（1~32）：仅自动巡检派发采集、自动备份 / 自动保存按此并发数开线程池使用；
    # 传输文件清理 / 历史任务记录清理 / AD 域同步 / 设备自动发现不使用该变量
    concurrency = clamp_task_concurrency(getattr(scheduled_task, "max_concurrency", None))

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
        dispatch_collector_runs([item.id for item in collector_runs], concurrency=concurrency)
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
        succeeded, failed, errors = _run_device_jobs(
            devices, concurrency, _save_device_config, label="scheduled-save"
        )
        status = "success" if failed == 0 else ("partial" if succeeded else "failed")
        message = f"成功 {succeeded} 台，失败 {failed} 台"
        if errors:
            message += "：" + "；".join(errors[:5])
        return _finish_run(db, run, status, len(devices), succeeded, failed, message)

    # 默认按自动备份处理
    succeeded, failed, errors = _run_device_jobs(
        devices,
        concurrency,
        lambda device_id: _backup_device_config(device_id, username),
        label="scheduled-backup",
    )
    status = "success" if failed == 0 else ("partial" if succeeded else "failed")
    message = f"成功 {succeeded} 台，失败 {failed} 台"
    if errors:
        message += "：" + "；".join(errors[:5])
    return _finish_run(db, run, status, len(devices), succeeded, failed, message)


def execute_scheduled_task_run(run_id: int) -> None:
    """后台执行指定运行记录：独立数据库会话加载任务，完成或失败后回写状态。"""
    db = SessionLocal()
    heartbeat: TaskHeartbeat | None = None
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
        # 执行期间（含自动发现主循环）每分钟刷新心跳，避免长耗时任务被僵尸记录回收误判失败
        heartbeat = TaskHeartbeat(ScheduledTaskRun, run_id)
        heartbeat.start()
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
        if heartbeat is not None:
            heartbeat.stop()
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
    if next_run.tzinfo is not None:
        next_run = next_run.astimezone(timezone.utc).replace(tzinfo=None)
    # 条件使用 next_run_at <= now，避免 SQLite 时区/字符串格式差异导致等值比较失效；
    # 并发检查者因前一次已把 next_run_at 更新到未来而更新 0 行
    updated = (
        db.query(ScheduledTask)
        .filter(
            ScheduledTask.id == scheduled_task.id,
            ScheduledTask.enabled.is_(True),
            ScheduledTask.next_run_at.isnot(None),
            ScheduledTask.next_run_at <= now,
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


def recover_stale_scheduled_task_runs(
    db, now: datetime | None = None
) -> int:
    """回收长时间停留在 queued / running 的运行记录，避免卡死记录永久不结束。

    Worker 崩溃或任务派发丢失时运行记录不会自动回写，由调度检查定期兜底标记失败；
    更新条件限定原状态与时间阈值，不会覆盖正常并发完成的任务结果。
    """
    now = now or utcnow()
    queued_cutoff = now - timedelta(hours=_STALE_QUEUED_RUN_HOURS)
    running_cutoff = now - timedelta(hours=_STALE_RUNNING_RUN_HOURS)
    queued = (
        db.query(ScheduledTaskRun)
        .filter(
            ScheduledTaskRun.status == "queued",
            # 优先使用心跳（若有），旧记录无心跳时回退创建时间
            func.coalesce(
                ScheduledTaskRun.heartbeat_at,
                ScheduledTaskRun.created_at,
            )
            < queued_cutoff,
        )
        .update(
            {
                ScheduledTaskRun.status: "failed",
                ScheduledTaskRun.finished_at: now,
                ScheduledTaskRun.message: (
                    f"排队超过 {_STALE_QUEUED_RUN_HOURS} 小时仍未执行，"
                    "可能任务派发丢失或 Worker 长时间不可用"
                ),
            },
            synchronize_session=False,
        )
    )
    running = (
        db.query(ScheduledTaskRun)
        .filter(
            ScheduledTaskRun.status == "running",
            # 优先使用最近心跳时间判断存活，旧记录无心跳时回退开始 / 创建时间
            func.coalesce(
                ScheduledTaskRun.heartbeat_at,
                ScheduledTaskRun.started_at,
                ScheduledTaskRun.created_at,
            )
            < running_cutoff,
        )
        .update(
            {
                ScheduledTaskRun.status: "failed",
                ScheduledTaskRun.failed: ScheduledTaskRun.total,
                ScheduledTaskRun.finished_at: now,
                ScheduledTaskRun.message: (
                    f"执行超过 {_STALE_RUNNING_RUN_HOURS} 小时无心跳且未回写结果，"
                    "可能 Worker 异常中断"
                ),
            },
            synchronize_session=False,
        )
    )
    if queued or running:
        db.commit()
        logger.warning(
            "回收超时定时任务运行记录：queued=%s，running=%s", queued, running
        )
    else:
        db.rollback()
    return (queued or 0) + (running or 0)


def check_due_scheduled_tasks() -> None:
    db = SessionLocal()
    try:
        now = utcnow()
        # 每次调度检查顺带回收僵尸运行记录，覆盖 Worker 崩溃 / 派发丢失场景
        try:
            recover_stale_scheduled_task_runs(db, now)
        except Exception:
            logger.exception("回收超时定时任务运行记录失败")
            db.rollback()
        # 其他后台任务类型（批量下发 / 采集 / 配置检查 / 传输 / 通知 / 报表 / RADIUS 认证测试）同样按心跳回收
        try:
            recover_stale_background_tasks(db, now)
        except Exception:
            logger.exception("回收超时后台任务记录失败")
            db.rollback()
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
                # 单条任务异常后回滚，避免 Session 进入失败事务状态导致后续任务全部失败
                try:
                    db.rollback()
                except Exception:
                    pass
    finally:
        db.close()


_LOOP_SECONDS = 30
_LOG_CLEANUP_INTERVAL = 3600
# 保护日志清理时间戳与监控线程启动停止的全局状态，避免并发重复清理/重复启动线程
_cleanup_lock = threading.Lock()
_monitor_state_lock = threading.Lock()
_last_log_cleanup = 0.0


def maybe_cleanup_logs() -> None:
    """所有类型日志按「保留历史日志文件数」定期自动清理。"""
    global _last_log_cleanup
    with _cleanup_lock:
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


def _run_local_cycle() -> None:
    try:
        check_due_scheduled_tasks()
    except Exception:
        logger.exception("本地定时任务调度器执行失败")
    try:
        maybe_cleanup_logs()
    except Exception:
        logger.exception("日志清理调度执行失败")


def _local_loop(stop_event: threading.Event) -> None:
    """本地调度循环：启动后立即执行一次，避免首次调度延迟一个轮询周期。"""
    while not stop_event.is_set():
        _run_local_cycle()
        if stop_event.wait(_LOOP_SECONDS):
            break


def _celery_monitor_loop(initial_healthy: bool) -> None:
    """定期检查 Celery Worker / Beat 状态，统一维护降级与恢复流程。

    失联：切换到 degraded_local，启动本地定时调度兜底；
    恢复：进入 recovering，先停止本地调度线程，再等待本地回退队列排空，
    最后切回 celery，避免本地任务与 Celery 任务同时操作同一台设备。
    """
    set_runtime_monitor_active(True)
    was_healthy = initial_healthy
    beat_seen = False
    beat_missing_since: float | None = None
    first_check = True
    last_detail = ""
    recovery_wait_logged = False
    try:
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
                    detail = reason if not ready else beat_problem
                    became_degraded = mark_runtime_degraded(detail)
                    recovery_wait_logged = False
                    start_local_scheduler()
                    # 启动时已由 main 记录不可用告警，首次监控不重复输出；
                    # 运行中失联或故障原因变化时补记
                    if became_degraded or was_healthy or (
                        not first_check and detail != last_detail
                    ):
                        logger.warning(
                            "检测到 Celery 运行异常（%s），异步业务任务回退本地线程池执行，"
                            "并启用本地定时调度线程检查到期任务并回退本地线程执行",
                            detail,
                        )
                    last_detail = detail
                    was_healthy = False
                else:
                    mode = runtime_mode()
                    if mode == RUNTIME_MODE_CELERY:
                        if not was_healthy:
                            logger.info(
                                "Celery 运行恢复正常，异步业务任务（含定时任务执行）继续由 "
                                "Celery Worker 执行，Celery Beat 仅负责按计划投递定时任务触发"
                            )
                        last_detail = ""
                        was_healthy = True
                    else:
                        if mode == RUNTIME_MODE_DEGRADED:
                            begin_runtime_recovery()
                        # 先停本地调度线程；线程若仍在执行当前轮次，下个周期再继续
                        if local_scheduler_running():
                            stop_local_scheduler()
                        if local_scheduler_running():
                            if not recovery_wait_logged:
                                logger.info(
                                    "Celery 已恢复，等待本地定时调度线程当前轮次结束"
                                )
                                recovery_wait_logged = True
                        elif not fallback_queue_idle():
                            if not recovery_wait_logged:
                                logger.info(
                                    "Celery 已恢复，等待本地回退任务排空（剩余 %s 个）",
                                    fallback_pending_count(),
                                )
                                recovery_wait_logged = True
                        else:
                            complete_runtime_recovery()
                            logger.info(
                                "Celery 运行恢复正常，本地回退任务已排空，异步业务任务"
                                "（含定时任务执行）继续由 Celery Worker 执行，"
                                "Celery Beat 仅负责按计划投递定时任务触发"
                            )
                            last_detail = ""
                            recovery_wait_logged = False
                            was_healthy = True
                first_check = False
            except Exception:
                logger.exception("Celery 运行状态监控失败")
    finally:
        set_runtime_monitor_active(False)


def start_celery_fallback_monitor(initial_healthy: bool) -> None:
    """Celery 模式下启动后台监控线程，运行中 Worker / Beat 失联时动态回退本地调度。"""
    global _celery_monitor_thread
    with _monitor_state_lock:
        if _celery_monitor_thread is not None and _celery_monitor_thread.is_alive():
            return
        _celery_monitor_stop.clear()
        thread = threading.Thread(
            target=_celery_monitor_loop,
            args=(initial_healthy,),
            name="netauto-celery-monitor",
            daemon=True,
        )
        _celery_monitor_thread = thread
        thread.start()


def stop_celery_fallback_monitor() -> None:
    global _celery_monitor_thread
    with _monitor_state_lock:
        _celery_monitor_stop.set()
        thread = _celery_monitor_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=5)
    with _monitor_state_lock:
        if _celery_monitor_thread is thread and (
            thread is None or not thread.is_alive()
        ):
            _celery_monitor_thread = None


def local_scheduler_running() -> bool:
    """本地定时调度线程是否仍在运行。"""
    with _local_thread_lock:
        return _local_thread is not None and _local_thread.is_alive()


def start_local_scheduler() -> None:
    """eager 模式或 Celery 不可用兜底时，用进程内线程执行到期任务。

    每次启动使用独立停止事件，避免旧线程未退出时被新线程 clear 同一事件导致双循环。
    """
    global _local_thread, _local_stop
    with _local_thread_lock:
        if _local_thread is not None and _local_thread.is_alive():
            return
        stop_event = threading.Event()
        _local_stop = stop_event
        thread = threading.Thread(
            target=_local_loop,
            args=(stop_event,),
            name="netauto-local-scheduler",
            daemon=True,
        )
        _local_thread = thread
        thread.start()


def stop_local_scheduler() -> None:
    """停止本地调度线程，并等待线程退出以支持之后重新启动。"""
    global _local_thread
    with _local_thread_lock:
        _local_stop.set()
        thread = _local_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=5)
        if thread.is_alive():
            logger.warning("本地定时调度线程未在 5 秒内退出，将继续在后台完成当前轮次")
    with _local_thread_lock:
        # 线程已退出时清除引用，确保下次启动会创建新线程
        if _local_thread is thread and (thread is None or not thread.is_alive()):
            _local_thread = None
