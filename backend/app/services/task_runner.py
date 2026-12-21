"""任务分发：生产走 Celery，开发模式或 Celery 不可用时退回本地线程。"""

import logging
import queue
import socket
import threading
import time
from urllib.parse import urlparse

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Celery 可用性探测结果短时缓存，避免每次分发任务都探测消息代理和 Worker
_CELERY_READY_TTL_SECONDS = 30.0
# 任务回退本地线程的告警日志限频，避免 Celery 持续不可用时刷屏
_FALLBACK_LOG_INTERVAL_SECONDS = 60.0
# Beat 定时投递心跳任务刷新 Redis 心跳键，超过 TTL 未刷新视为 Beat 失联
CELERY_BEAT_HEARTBEAT_INTERVAL_SECONDS = 10
CELERY_BEAT_HEARTBEAT_TTL_SECONDS = 30
_CELERY_BEAT_HEARTBEAT_KEY = "netauto:celery:beat:heartbeat"

# 本地回退任务池：固定 worker 数 + 有界队列，替代"每个任务新建线程"的无界模式
_FALLBACK_WORKERS = 8
_FALLBACK_QUEUE_SIZE = 128

_celery_ready: bool | None = None
_celery_checked_at = 0.0
_celery_last_reason = ""
_celery_probe_lock = threading.Lock()
_celery_probe_running = False
_last_fallback_log_at = 0.0
_fallback_log_lock = threading.Lock()
_fallback_queue: queue.Queue | None = None
_fallback_queue_lock = threading.Lock()
_fallback_workers_started = 0


def _fallback_worker() -> None:
    """本地回退 worker：串行消费队列中的后台任务。"""
    task_queue = _fallback_queue
    assert task_queue is not None
    while True:
        target, args = task_queue.get()
        try:
            target(*args)
        except Exception:
            logger.exception("本地回退后台任务执行失败: %s", getattr(target, "__name__", target))
        finally:
            task_queue.task_done()


def _get_fallback_queue() -> queue.Queue:
    """惰性创建全局有界队列与固定数量的 daemon worker。"""
    global _fallback_queue, _fallback_workers_started
    with _fallback_queue_lock:
        if _fallback_queue is None:
            _fallback_queue = queue.Queue(maxsize=_FALLBACK_QUEUE_SIZE)
        while _fallback_workers_started < _FALLBACK_WORKERS:
            worker = threading.Thread(
                target=_fallback_worker,
                name=f"netauto-fallback-{_fallback_workers_started + 1}",
                daemon=True,
            )
            worker.start()
            _fallback_workers_started += 1
        return _fallback_queue


def _run_in_thread(target, *args) -> None:
    """提交任务到全局有界线程池；队列满时抛错由调用方处理，避免线程无限增长。"""
    task_queue = _get_fallback_queue()
    try:
        task_queue.put_nowait((target, args))
    except queue.Full as exc:
        logger.error(
            "本地后台任务队列已满（上限 %s），拒绝任务: %s",
            _FALLBACK_QUEUE_SIZE,
            getattr(target, "__name__", target),
        )
        raise RuntimeError("后台任务队列已满，请稍后重试") from exc


def _redis_endpoint(url: str) -> tuple[str, int]:
    parsed = urlparse(url)
    return parsed.hostname or "localhost", parsed.port or 6379


def _redis_endpoint_reachable(url: str, timeout: float = 1.0) -> bool:
    """快速检测 Redis 地址端口是否可达，避免 broker 不可用时 Celery 重试阻塞接口。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("redis", "rediss"):
        # 非 Redis 消息代理交由 Celery 自身探测
        return True
    host, port = _redis_endpoint(url)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_celery_available(timeout: float = 1.0) -> tuple[bool, str]:
    """探测 Celery 是否可用：消息代理端口可达且至少有一个在线 Worker。

    只检测 broker 不够：broker 可连但没有在线 Worker 时任务会留在队列中无人消费，
    因此这种情况也按不可用处理，由调用方回退本地线程执行。
    """
    settings = get_settings()
    if not _redis_endpoint_reachable(settings.redis_url, timeout=timeout):
        host, port = _redis_endpoint(settings.redis_url)
        return False, f"无法连接消息代理 {host}:{port}"
    try:
        from app.workers.celery_app import celery_app

        replies = celery_app.control.ping(timeout=timeout, limit=1)
        if not replies:
            return False, "没有在线的 Celery Worker"
        return True, ""
    except Exception as exc:
        logger.debug("探测 Celery Worker 异常", exc_info=True)
        return False, f"探测 Celery Worker 失败（{type(exc).__name__}）"


def celery_runtime_status(refresh: bool = False) -> tuple[bool, str]:
    """返回 Celery 是否可用及不可用原因；结果短时缓存，投递失败时会立即失效。

    同一时刻只允许一个探测执行，并发调用方直接返回最近一次缓存结果，
    避免请求线程串行等待 ping。
    """
    global _celery_ready, _celery_checked_at, _celery_last_reason, _celery_probe_running
    settings = get_settings()
    if settings.task_mode != "celery":
        return False, "未启用 Celery 任务模式"
    with _celery_probe_lock:
        now = time.monotonic()
        if (
            not refresh
            and _celery_ready is not None
            and now - _celery_checked_at < _CELERY_READY_TTL_SECONDS
        ):
            return _celery_ready, _celery_last_reason
        if _celery_probe_running and not refresh:
            # 已有探测在执行时不阻塞请求线程，复用旧结果
            if _celery_ready is not None:
                return _celery_ready, _celery_last_reason
            return False, "Celery 状态探测中"
        _celery_probe_running = True
    try:
        # 请求路径上的探测使用更短超时，降低最坏阻塞时间
        ready, reason = _probe_celery_available(
            timeout=1.0 if refresh else 0.5
        )
    except Exception as exc:
        ready, reason = False, f"探测 Celery 异常（{type(exc).__name__}）"
    finally:
        with _celery_probe_lock:
            _celery_probe_running = False
    with _celery_probe_lock:
        _celery_ready = ready
        _celery_last_reason = reason
        _celery_checked_at = time.monotonic()
    return ready, reason


def celery_runtime_ready(refresh: bool = False) -> bool:
    return celery_runtime_status(refresh=refresh)[0]


def _mark_celery_unavailable(reason: str = "Celery 任务投递失败") -> None:
    """投递失败后立即标记 Celery 不可用，后续任务直接走本地回退。"""
    global _celery_ready, _celery_checked_at, _celery_last_reason
    with _celery_probe_lock:
        _celery_ready = False
        _celery_last_reason = reason
        _celery_checked_at = time.monotonic()


def _log_local_fallback(reason: str) -> None:
    """任务回退本地线程时输出限频告警，避免 Celery 持续不可用时刷屏。"""
    global _last_fallback_log_at
    now = time.monotonic()
    with _fallback_log_lock:
        if now - _last_fallback_log_at < _FALLBACK_LOG_INTERVAL_SECONDS:
            return
        _last_fallback_log_at = now
    logger.warning(
        "Celery 不可用（%s），任务回退到本地线程执行（同类日志每 %s 秒最多输出一次）",
        reason,
        int(_FALLBACK_LOG_INTERVAL_SECONDS),
    )


def record_celery_beat_heartbeat() -> None:
    """Celery Beat 通过定时任务刷新心跳键，供 API 进程判断 Beat 是否存活。"""
    settings = get_settings()
    client = None
    try:
        import redis

        client = redis.Redis.from_url(
            settings.redis_url, socket_connect_timeout=1, socket_timeout=1
        )
        client.set(
            _CELERY_BEAT_HEARTBEAT_KEY,
            str(time.time()),
            ex=CELERY_BEAT_HEARTBEAT_TTL_SECONDS,
        )
    except Exception as exc:
        logger.warning("写入 Celery Beat 心跳失败: %s", exc)
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def celery_beat_heartbeat_alive() -> bool:
    """心跳键仍存在说明 Beat 近期投递过心跳任务。"""
    settings = get_settings()
    if settings.task_mode != "celery":
        return True
    client = None
    try:
        import redis

        client = redis.Redis.from_url(
            settings.redis_url, socket_connect_timeout=1, socket_timeout=1
        )
        return bool(client.exists(_CELERY_BEAT_HEARTBEAT_KEY))
    except Exception:
        return False
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _dispatch_via_celery(task_name: str, *args) -> bool:
    """优先通过 Celery 投递任务；不可用或投递失败返回 False 由调用方回退本地线程。"""
    ready, reason = celery_runtime_status()
    if not ready:
        _log_local_fallback(reason)
        return False
    try:
        from app.workers import tasks

        task = getattr(tasks, task_name)
        task.delay(*args)
        return True
    except Exception:
        logger.exception("Celery 任务分发失败，回退到本地线程")
        _mark_celery_unavailable("Celery 任务投递异常")
        return False


def dispatch_batch_deploy(task_id: int) -> str:
    if _dispatch_via_celery("run_batch_deploy_task", task_id):
        return "celery"
    from app.services.batch_deploy_service import run_batch_deploy

    _run_in_thread(run_batch_deploy, task_id)
    return "eager"


def dispatch_collector_runs(
    run_ids: list[int], concurrency: int | None = None
) -> str:
    """派发采集运行；定时任务等无集合任务的场景可传入本次并发数（1~32）。"""
    if not run_ids:
        return "none"
    if _dispatch_via_celery("run_collector_runs_task", run_ids, concurrency):
        return "celery"
    from app.services.collector_service import execute_runs

    _run_in_thread(execute_runs, run_ids, concurrency)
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


def dispatch_transfer(job_id: int) -> str:
    if _dispatch_via_celery("run_transfer_task", job_id):
        return "celery"
    from app.services.transfer_service import run_transfer_job

    _run_in_thread(run_transfer_job, job_id)
    return "eager"


def dispatch_radius_auth_test(
    log_id: int, payload: dict, created_by: str = ""
) -> str:
    """派发 RADIUS 认证测试到后台执行（Celery 或本地线程）。"""
    if _dispatch_via_celery(
        "run_radius_auth_test_task", log_id, payload, created_by
    ):
        return "celery"
    from app.services.radius_service import run_radius_auth_test

    _run_in_thread(run_radius_auth_test, log_id, payload, created_by)
    return "eager"


def dispatch_radius_external_probe(server_id: int) -> str:
    """派发外部 RADIUS 主动心跳探测到后台执行（Celery 或本地线程）。"""
    if _dispatch_via_celery("run_radius_external_probe_task", server_id):
        return "celery"
    from app.services.radius_service import run_radius_external_probe_task

    _run_in_thread(run_radius_external_probe_task, server_id)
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
