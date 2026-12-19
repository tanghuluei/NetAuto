"""任务分发：生产走 Celery，开发模式或 Celery 不可用时退回本地线程。"""

import logging
import socket
import threading
import time
from urllib.parse import urlparse

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Celery 可用性探测结果短时缓存，避免每次分发任务都探测消息代理和 Worker
_CELERY_READY_TTL_SECONDS = 30.0
_celery_ready: bool | None = None
_celery_checked_at = 0.0
_celery_probe_lock = threading.Lock()


def _run_in_thread(target, *args) -> None:
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()


def _redis_endpoint_reachable(url: str, timeout: float = 1.0) -> bool:
    """快速检测 Redis 地址端口是否可达，避免 broker 不可用时 Celery 重试阻塞接口。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("redis", "rediss"):
        # 非 Redis 消息代理交由 Celery 自身探测
        return True
    host = parsed.hostname or "localhost"
    port = parsed.port or 6379
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_celery_available(timeout: float = 1.0) -> bool:
    """探测 Celery 是否可用：消息代理端口可达且至少有一个在线 Worker。

    只检测 broker 不够：broker 可连但没有在线 Worker 时任务会留在队列中无人消费，
    因此这种情况也按不可用处理，由调用方回退本地线程执行。
    """
    settings = get_settings()
    if not _redis_endpoint_reachable(settings.redis_url, timeout=timeout):
        return False
    try:
        from app.workers.celery_app import celery_app

        replies = celery_app.control.ping(timeout=timeout, limit=1)
        return bool(replies)
    except Exception:
        logger.warning("探测 Celery Worker 失败", exc_info=True)
        return False


def celery_runtime_ready(refresh: bool = False) -> bool:
    """返回 Celery 当前是否可用；结果短时缓存，投递失败时会立即失效。"""
    global _celery_ready, _celery_checked_at
    settings = get_settings()
    if settings.task_mode != "celery":
        return False
    now = time.monotonic()
    if (
        not refresh
        and _celery_ready is not None
        and now - _celery_checked_at < _CELERY_READY_TTL_SECONDS
    ):
        return _celery_ready
    with _celery_probe_lock:
        # 并发请求只探测一次
        now = time.monotonic()
        if (
            not refresh
            and _celery_ready is not None
            and now - _celery_checked_at < _CELERY_READY_TTL_SECONDS
        ):
            return _celery_ready
        _celery_ready = _probe_celery_available()
        _celery_checked_at = time.monotonic()
        return _celery_ready


def _mark_celery_unavailable() -> None:
    """投递失败后立即标记 Celery 不可用，后续任务直接走本地回退。"""
    global _celery_ready, _celery_checked_at
    _celery_ready = False
    _celery_checked_at = time.monotonic()


def _dispatch_via_celery(task_name: str, *args) -> bool:
    """优先通过 Celery 投递任务；不可用或投递失败返回 False 由调用方回退本地线程。"""
    if not celery_runtime_ready():
        return False
    try:
        from app.workers import tasks

        task = getattr(tasks, task_name)
        task.delay(*args)
        return True
    except Exception:
        logger.exception("Celery 任务分发失败，回退到本地线程")
        _mark_celery_unavailable()
        return False


def dispatch_batch_deploy(task_id: int) -> str:
    if _dispatch_via_celery("run_batch_deploy_task", task_id):
        return "celery"
    from app.services.batch_deploy_service import run_batch_deploy

    _run_in_thread(run_batch_deploy, task_id)
    return "eager"


def dispatch_collector_runs(run_ids: list[int]) -> str:
    if not run_ids:
        return "none"
    if _dispatch_via_celery("run_collector_runs_task", run_ids):
        return "celery"
    from app.services.collector_service import execute_runs

    _run_in_thread(execute_runs, run_ids)
    return "eager"


def dispatch_config_check(run_id: int) -> str:
    if _dispatch_via_celery("run_config_check_task", run_id):
        return "celery"
    from app.services.config_check_service import execute_run

    _run_in_thread(execute_run, run_id)
    return "eager"


def dispatch_scheduled_task(run_id: int) -> str:
    """派发定时任务运行记录到后台执行（Celery 或本地线程）。"""
    if _dispatch_via_celery("run_scheduled_task_task", run_id):
        return "celery"
    from app.services.scheduler_service import execute_scheduled_task_run

    _run_in_thread(execute_scheduled_task_run, run_id)
    return "eager"


def dispatch_ldap_sync(trigger: str = "cron") -> str:
    """派发 AD 域自动同步到后台执行（Celery 或本地线程）。"""
    if _dispatch_via_celery("run_ldap_sync_task", trigger):
        return "celery"
    from app.services.ldap_service import run_ldap_sync_job

    _run_in_thread(run_ldap_sync_job, trigger)
    return "eager"


def dispatch_transfer(job_id: int) -> str:
    if _dispatch_via_celery("run_transfer_task", job_id):
        return "celery"
    from app.services.transfer_service import run_transfer_job

    _run_in_thread(run_transfer_job, job_id)
    return "eager"


def dispatch_radius_auth_test(
    log_id: int, server_id: int, payload: dict, created_by: str = ""
) -> str:
    """派发 RADIUS 认证测试到后台执行（Celery 或本地线程）。"""
    if _dispatch_via_celery(
        "run_radius_auth_test_task", log_id, server_id, payload, created_by
    ):
        return "celery"
    from app.services.aaa_service import run_radius_auth_test

    _run_in_thread(run_radius_auth_test, log_id, server_id, payload, created_by)
    return "eager"


def dispatch_notification_send(log_id: int) -> str:
    """派发外部通知发送到后台执行（Celery 或本地线程）。"""
    if _dispatch_via_celery("send_notification_task", log_id):
        return "celery"
    from app.services.notification_service import execute_send_log

    _run_in_thread(execute_send_log, log_id)
    return "eager"


def dispatch_report_generation(report_id: int) -> str:
    """派发报表生成任务到后台执行（Celery 或本地线程）。"""
    if _dispatch_via_celery("generate_report_task", report_id):
        return "celery"
    from app.services.report_service import execute_report

    _run_in_thread(execute_report, report_id)
    return "eager"
