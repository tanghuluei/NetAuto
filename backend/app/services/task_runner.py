"""任务分发与统一运行模式：生产走 Celery，开发模式或 Celery 不可用时退回本地线程。

运行模式由 `task_runner` 统一维护，任务分发、本地定时调度与设备锁共用同一状态：
- `celery`：Celery Worker / Beat 正常，任务投递 Celery，设备锁使用 Redis；
- `degraded_local`：Celery 不可用，任务回退本地线程、定时任务回退本地调度；
  设备锁仅在 Redis 端口不可达且宽限期结束后降级为进程内锁；
- `recovering`：Celery 已恢复，先停止本地调度并排空本地回退队列，再切回 Celery，
  避免本地任务与 Celery 任务同时操作同一台设备。
"""

import logging
import math
import queue
import socket
import threading
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from app.core.celery_heartbeat_log import record_celery_heartbeat_result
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

# 从健康 Celery 进入降级时的设备锁宽限期（秒）：
# 给在途 Celery 任务留出收尾时间，宽限期内设备锁保持 fail-closed，避免本地任务与
# 仍在执行的 Celery 任务同时操作同一台设备；启动探测失败不设宽限期。
_DEFAULT_DEGRADE_GRACE_SECONDS = 60
# Redis 端口可达性缓存（秒）：降级模式下设备锁按该结果决定是否仍使用 Redis 锁
_REDIS_REACHABLE_TTL_SECONDS = 5.0

# 统一运行模式取值
RUNTIME_MODE_CELERY = "celery"
RUNTIME_MODE_DEGRADED = "degraded_local"
RUNTIME_MODE_RECOVERING = "recovering"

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
# 正在执行的本地回退任务数：恢复 Celery 前必须等队列与执行中任务全部排空
_fallback_active = 0
_fallback_active_lock = threading.Lock()

# 统一运行模式状态：由 API 启动探测与 Celery 监控线程维护，分发 / 调度 / 设备锁只读取这里
_runtime_mode: str | None = None
_runtime_reason = ""
_runtime_degraded_since = 0.0
_runtime_degraded_since_wall = 0.0
_runtime_grace_until = 0.0
# 本次降级周期是否已发放进程内设备锁：一旦启用则保持同一锁域，
# 直到 Celery 恢复且本地回退队列排空后才切回 Redis 锁，避免混合锁域并发操作设备
_runtime_local_locks = False
# 当前进程是否有 Celery 监控线程；Worker 等无监控进程在分发时自行探测恢复
_runtime_monitor_active = False
_runtime_state_lock = threading.RLock()
_redis_reachable: bool | None = None
_redis_reachable_at = 0.0
_redis_reachable_lock = threading.Lock()


def _fallback_worker() -> None:
    """本地回退 worker：串行消费队列中的后台任务，并统计执行中任务数。"""
    global _fallback_active
    task_queue = _fallback_queue
    assert task_queue is not None
    while True:
        target, args = task_queue.get()
        with _fallback_active_lock:
            _fallback_active += 1
        try:
            target(*args)
        except Exception:
            logger.exception("本地回退后台任务执行失败: %s", getattr(target, "__name__", target))
        finally:
            with _fallback_active_lock:
                _fallback_active -= 1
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


def fallback_pending_count() -> int:
    """本地回退队列中待执行 + 执行中的任务总数。"""
    task_queue = _fallback_queue
    pending = task_queue.qsize() if task_queue is not None else 0
    with _fallback_active_lock:
        return pending + _fallback_active


def fallback_queue_idle() -> bool:
    """本地回退队列是否已排空（无排队任务且无执行中任务）。"""
    task_queue = _fallback_queue
    if task_queue is not None and not task_queue.empty():
        return False
    with _fallback_active_lock:
        return _fallback_active == 0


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


def _default_runtime_mode() -> str:
    """未显式初始化时按 TASK_MODE 推断：celery 模式先假定正常，eager 直接本地。"""
    return (
        RUNTIME_MODE_CELERY
        if get_settings().task_mode == "celery"
        else RUNTIME_MODE_DEGRADED
    )


def runtime_mode() -> str:
    """返回当前进程的统一运行模式；首次访问按 TASK_MODE 初始化。"""
    global _runtime_mode
    with _runtime_state_lock:
        if _runtime_mode is None:
            _runtime_mode = _default_runtime_mode()
            if _runtime_mode == RUNTIME_MODE_DEGRADED:
                _runtime_reason = "未启用 Celery 任务模式（eager）"
        return _runtime_mode


def initialize_runtime_mode(healthy: bool, reason: str = "") -> str:
    """API 启动时初始化统一运行模式。

    启动阶段无法确认重启前是否有在途 Celery 任务，因此启动探测失败直接进入
    degraded_local（不设宽限期）；运行中失联由监控线程调用
    mark_runtime_degraded() 记录失联时间并开启宽限期。
    """
    global _runtime_mode, _runtime_reason, _runtime_degraded_since
    global _runtime_degraded_since_wall, _runtime_grace_until, _runtime_local_locks
    with _runtime_state_lock:
        _runtime_local_locks = False
        if get_settings().task_mode != "celery":
            _runtime_mode = RUNTIME_MODE_DEGRADED
            _runtime_reason = "未启用 Celery 任务模式（eager）"
            _runtime_grace_until = 0.0
            _runtime_degraded_since = time.monotonic()
            _runtime_degraded_since_wall = time.time()
        elif healthy:
            _runtime_mode = RUNTIME_MODE_CELERY
            _runtime_reason = ""
            _runtime_grace_until = 0.0
            _runtime_degraded_since = 0.0
            _runtime_degraded_since_wall = 0.0
        else:
            _runtime_mode = RUNTIME_MODE_DEGRADED
            _runtime_reason = reason or "Celery 服务不可用"
            _runtime_grace_until = 0.0
            _runtime_degraded_since = time.monotonic()
            _runtime_degraded_since_wall = time.time()
        return _runtime_mode


def set_runtime_monitor_active(active: bool) -> None:
    """标记当前进程是否有 Celery 监控线程。

    API 进程由监控线程统一负责降级 / 恢复；Celery Worker 等没有监控线程的进程
    在任务分发时自行探测，Celery 恢复后立即切回，避免永久停留在降级模式。
    """
    global _runtime_monitor_active
    with _runtime_state_lock:
        _runtime_monitor_active = active


def mark_runtime_degraded(reason: str) -> bool:
    """记录 Celery 失联并切换到 degraded_local，返回本次是否发生模式切换。

    从 celery / recovering 进入降级时开启设备锁宽限期；已经处于降级时只更新原因，
    不重复延长宽限期，避免持续探测失败导致设备锁一直不可用。
    """
    global _runtime_mode, _runtime_reason, _runtime_degraded_since
    global _runtime_degraded_since_wall, _runtime_grace_until
    with _runtime_state_lock:
        previous = _runtime_mode or _default_runtime_mode()
        now = time.monotonic()
        if previous in (RUNTIME_MODE_CELERY, RUNTIME_MODE_RECOVERING):
            _runtime_degraded_since = now
            _runtime_degraded_since_wall = time.time()
            grace = int(
                getattr(
                    get_settings(),
                    "celery_degrade_grace_seconds",
                    _DEFAULT_DEGRADE_GRACE_SECONDS,
                )
            )
            _runtime_grace_until = now + max(grace, 0)
        elif not _runtime_degraded_since:
            _runtime_degraded_since = now
            _runtime_degraded_since_wall = time.time()
        _runtime_mode = RUNTIME_MODE_DEGRADED
        _runtime_reason = reason or "Celery 服务不可用"
        return previous != RUNTIME_MODE_DEGRADED


def begin_runtime_recovery() -> bool:
    """Celery 恢复后进入 recovering，等待本地调度停止与回退队列排空。"""
    global _runtime_mode, _runtime_reason
    with _runtime_state_lock:
        if _runtime_mode != RUNTIME_MODE_DEGRADED:
            return False
        _runtime_mode = RUNTIME_MODE_RECOVERING
        _runtime_reason = "Celery 已恢复，等待本地回退任务排空"
        return True


def complete_runtime_recovery() -> None:
    """本地调度已停止且回退队列排空，正式切回 Celery 运行模式。"""
    global _runtime_mode, _runtime_reason, _runtime_degraded_since
    global _runtime_degraded_since_wall, _runtime_grace_until
    global _runtime_local_locks
    with _runtime_state_lock:
        _runtime_mode = RUNTIME_MODE_CELERY
        _runtime_reason = ""
        _runtime_grace_until = 0.0
        _runtime_degraded_since = 0.0
        _runtime_degraded_since_wall = 0.0
        _runtime_local_locks = False


def _redis_endpoint_reachable_cached() -> bool:
    """短时缓存 Redis 端口可达性，避免降级模式下每次设备锁都阻塞建连。"""
    global _redis_reachable, _redis_reachable_at
    now = time.monotonic()
    with _redis_reachable_lock:
        if (
            _redis_reachable is not None
            and now - _redis_reachable_at < _REDIS_REACHABLE_TTL_SECONDS
        ):
            return _redis_reachable
    reachable = _redis_endpoint_reachable(get_settings().redis_url, timeout=0.5)
    with _redis_reachable_lock:
        _redis_reachable = reachable
        _redis_reachable_at = time.monotonic()
    return reachable


def redis_status() -> dict:
    """返回 Redis 端口可达性与地址（不含账号密码），供系统信息面板展示。

    复用设备锁使用的 5 秒可达性缓存，避免每次打开设置页都阻塞建连。
    """
    settings = get_settings()
    host, port = _redis_endpoint(settings.redis_url)
    return {
        "reachable": _redis_endpoint_reachable_cached(),
        "address": f"{host}:{port}",
    }


def device_lock_policy() -> tuple[str, str]:
    """返回设备锁策略（redis / local / blocked）及原因。

    - celery：使用 Redis 锁；
    - degraded_local / recovering 且本次降级周期尚未发放进程内锁：
      Redis 端口可达时继续使用 Redis 锁（仅 Worker 不在线不改变跨进程锁语义）；
      Redis 不可达时宽限期内 blocked（等待在途 Celery 任务收尾），宽限期结束后
      降级为进程内锁；
    - 本次降级周期一旦使用进程内锁：保持进程内锁直到 Celery 恢复并排空本地回退
      队列后切回 celery，避免同一批任务跨锁域并发操作设备；
    - eager：直接使用进程内锁。
    """
    global _runtime_local_locks
    if get_settings().task_mode != "celery":
        return "local", "eager 单进程模式"
    # 整个决策在状态锁内完成（含带缓存的端口探测），避免并发线程在
    # Redis 恢复边界上分别选择进程内锁与 Redis 锁导致同一降级周期混合锁域
    with _runtime_state_lock:
        mode = runtime_mode()
        if mode == RUNTIME_MODE_CELERY:
            return "redis", ""
        if _runtime_local_locks:
            if mode == RUNTIME_MODE_RECOVERING:
                return "local", "Celery 已恢复，等待本地回退任务排空后切回 Redis 锁"
            return "local", "本次降级周期保持进程内锁，Celery 恢复并排空本地任务后切回 Redis 锁"
        if mode == RUNTIME_MODE_RECOVERING:
            return "redis", ""
        if _redis_endpoint_reachable_cached():
            return "redis", ""
        remaining = _runtime_grace_until - time.monotonic()
        if remaining > 0:
            return "blocked", (
                "Celery 刚失联，等待在途任务收尾"
                f"（设备锁宽限期剩余 {math.ceil(remaining)} 秒）"
            )
        _runtime_local_locks = True
        return "local", "Redis 不可达，设备锁降级为进程内锁（仅单 API 实例安全）"


def runtime_status() -> dict:
    """返回运行模式与本地回退队列状态，供系统信息页面和日志观测。"""
    with _runtime_state_lock:
        mode = runtime_mode()
        reason = _runtime_reason
        degraded_since = _runtime_degraded_since_wall
        grace_remaining = (
            max(0, math.ceil(_runtime_grace_until - time.monotonic()))
            if mode == RUNTIME_MODE_DEGRADED
            else 0
        )
    return {
        "mode": mode,
        "reason": reason,
        "degraded_since": (
            datetime.fromtimestamp(degraded_since, timezone.utc).isoformat()
            if degraded_since
            else None
        ),
        "grace_remaining_seconds": grace_remaining,
        "fallback_pending": fallback_pending_count(),
    }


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
    """投递失败后立即标记 Celery 不可用，并同步切换统一运行模式。"""
    global _celery_ready, _celery_checked_at, _celery_last_reason
    with _celery_probe_lock:
        _celery_ready = False
        _celery_last_reason = reason
        _celery_checked_at = time.monotonic()
    mark_runtime_degraded(reason)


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
    """Celery Beat 通过定时任务刷新心跳键，供 API 进程判断 Beat 是否存活。

    每次心跳任务执行结果计入小时汇总（成功刷新 Redis 为正常，异常记录发生时间与
    原因），不再逐条输出日志，避免每 10 秒一次的刷屏。
    """
    client = None
    try:
        settings = get_settings()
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
        record_celery_heartbeat_result(False, f"写入心跳失败：{exc}")
    else:
        record_celery_heartbeat_result(True)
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


def celery_beat_heartbeat_info() -> dict[str, Any]:
    """读取 Redis Beat 心跳键并返回状态与悬停提示详情。

    现有链路由多个环节组成：Celery Beat 每 10 秒投递 beat.heartbeat → Celery Worker
    消费并执行 record_celery_beat_heartbeat() → Redis 写入 netauto:celery:beat:heartbeat
    （TTL 30 秒）→ API 查询键是否存在。任一环节异常（Beat 停止投递 / 调度卡死、
    Worker 未运行或未消费任务、Redis 不可达或键被清理、超过 30 秒未刷新）都会使
    alive=False；该心跳仅表示整条链路最近 30 秒内成功跑通，不能区分具体故障环节。
    """
    settings = get_settings()
    chain = (
        "链路：Celery Beat 每 10 秒投递 beat.heartbeat → Celery Worker 执行并写入 "
        f"Redis 键 {_CELERY_BEAT_HEARTBEAT_KEY}（TTL {CELERY_BEAT_HEARTBEAT_TTL_SECONDS} 秒）→ "
        "API 查询该键是否存在；Beat / Broker / Worker / Redis 任一环节异常或超过 30 秒"
        "未刷新都会显示「未检测到心跳」"
    )
    if settings.task_mode != "celery":
        return {
            "alive": None,
            "detail": f"当前任务模式为 {settings.task_mode}，未启用 Celery Beat，心跳检测不适用",
        }
    client = None
    try:
        import redis

        client = redis.Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=1,
            socket_timeout=1,
            decode_responses=True,
        )
        raw = client.get(_CELERY_BEAT_HEARTBEAT_KEY)
        if raw is None:
            return {
                "alive": False,
                "detail": (
                    f"Redis 中不存在心跳键 {_CELERY_BEAT_HEARTBEAT_KEY}"
                    f"（TTL {CELERY_BEAT_HEARTBEAT_TTL_SECONDS} 秒已过期或尚未写入）；{chain}"
                ),
            }
        try:
            heartbeat_ts = float(raw)
        except (TypeError, ValueError):
            fresh_text = f"心跳键当前值：{raw!r}"
        else:
            age = max(0.0, time.time() - heartbeat_ts)
            when = datetime.fromtimestamp(heartbeat_ts).strftime("%Y-%m-%d %H:%M:%S")
            fresh_text = f"最近心跳 {when}（{age:.0f} 秒前）"
        ttl = client.ttl(_CELERY_BEAT_HEARTBEAT_KEY)
        ttl_text = (
            f"，TTL 剩余 {ttl} 秒"
            if isinstance(ttl, int) and ttl >= 0
            else ""
        )
        return {"alive": True, "detail": f"{fresh_text}{ttl_text}；{chain}"}
    except Exception as exc:  # noqa: BLE001 - 探测失败统一显示未检测到心跳
        return {
            "alive": False,
            "detail": (
                f"读取 Redis 心跳键失败（{type(exc).__name__}），可能是 Redis 不可达或鉴权失败；"
                f"{chain}"
            ),
        }
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _dispatch_via_celery(task_name: str, *args) -> bool:
    """优先通过 Celery 投递任务；不可用、降级或投递失败返回 False 由调用方回退本地线程。

    运行模式为 recovering 时继续走本地线程，直到监控线程确认本地调度已停止且
    回退队列排空，避免本地任务与 Celery 任务交叉操作同一台设备。
    """
    mode = runtime_mode()
    if mode == RUNTIME_MODE_CELERY:
        ready, reason = celery_runtime_status()
        if not ready:
            mark_runtime_degraded(reason)
            _log_local_fallback(reason)
            return False
    elif mode == RUNTIME_MODE_RECOVERING:
        _log_local_fallback("本地回退任务排空中，暂不投递 Celery")
        return False
    elif _runtime_monitor_active:
        # API 进程由监控线程统一决定何时恢复，分发路径不抢先切回
        _log_local_fallback(_runtime_reason or "Celery 运行异常")
        return False
    else:
        # Celery Worker 等无监控进程：主动探测，恢复后立即切回 Celery，
        # 避免一次投递失败后永久停留在本地回退模式
        ready, reason = celery_runtime_status()
        if not ready:
            _log_local_fallback(reason)
            return False
        complete_runtime_recovery()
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


def dispatch_network_deploy(task_id: int) -> str:
    """派发业务工单下发/撤销任务：Celery 或本地线程回退。"""
    if _dispatch_via_celery("run_network_deploy_task", task_id):
        return "celery"
    from app.services.network.deploy_task_service import run_network_deploy

    _run_in_thread(run_network_deploy, task_id)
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


def dispatch_ldap_sync(run_id: int) -> str:
    """派发 AD 域手动同步运行记录到后台执行（Celery 或本地线程）。"""
    if _dispatch_via_celery("run_ldap_sync_task", run_id):
        return "celery"
    from app.services.ldap_service import execute_ldap_sync_run

    _run_in_thread(execute_ldap_sync_run, run_id)
    return "eager"
