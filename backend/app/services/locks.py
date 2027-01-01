"""设备级互斥锁：Celery 多 worker 下用 Redis，本地开发用进程锁。

Redis 模式特性：
- 锁带过期时间（默认 5 分钟），持锁期间由后台心跳线程持续续期，任务结束释放；
- 抢不到锁时轮询等待（单次默认 15 秒），最多重试 2 次；
- 释放/续期均先校验 token，避免锁过期被其他任务抢占后误删/误续期；
- Redis 连接设置连接/读写超时并复用进程内客户端，避免 Redis 故障拖死工作线程。

锁策略统一由 task_runner 的任务模式决定（见 device_lock_policy）：
- celery：使用 Redis 锁，失败时 fail-closed；
- degraded_local / recovering 且本次降级周期尚未使用进程内锁：Redis 端口仍可达时
  继续使用 Redis 锁，Worker 不在线不改变锁语义；
- Redis 不可达：宽限期内 fail-closed（等待在途任务收尾），宽限期结束后降级为
  进程内锁；一旦启用进程内锁，本次降级周期保持同一锁域，直到 Celery 恢复且本地
  回退队列排空后切回 Redis 锁；
- eager：直接使用进程内锁。
进程内锁只在单 API 实例内互斥，多 API 实例部署必须恢复 Redis，避免跨实例并发操作设备。
"""

# 延迟类型注解求值：Python 3.12 中 threading.Lock 仍是工厂函数而不是类型，直接写
# `threading.Lock | None` 会在模块导入时抛出 TypeError；开启后兼容 Docker 镜像与 CI 使用的 3.12。
from __future__ import annotations

import logging
import threading
import time
import uuid

from app.core.config import get_settings
from app.drivers.base import DriverError
from app.services.task_runner import device_lock_policy

logger = logging.getLogger(__name__)

# 默认锁过期时间（秒，Redis 模式下持锁自动续期）
_DEFAULT_LOCK_TTL = 300
# 单次抢锁等待超时（秒）；之前为 300 秒，HTTP/后台任务可能被长时间阻塞，统一收敛为 15 秒
_DEFAULT_LOCK_WAIT_TIMEOUT = 15
# 抢锁失败后的最大重试次数（总等待上限 = _DEFAULT_LOCK_WAIT_TIMEOUT * (retries + 1)）
_DEFAULT_LOCK_RETRIES = 2
# Redis 模式下轮询等待锁释放的间隔（秒）
_REDIS_LOCK_POLL_INTERVAL = 2.0
# Redis 客户端连接/读写超时（秒），避免 Redis 异常时长期阻塞
_REDIS_SOCKET_TIMEOUT_SECONDS = 3.0
# 锁续期线程释放时等待退出的最长时间（秒）
_RENEW_THREAD_JOIN_SECONDS = 2.0

# 仅当 value 仍等于自己的 token 时才删除/续期，防止误操作其他任务的锁
_RELEASE_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""
_RENEW_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], ARGV[2])
end
return 0
"""

# 本地锁表：key -> [threading.Lock, 引用计数]，无等待者时清理，避免设备增删导致字典无限增长
_local_locks: dict[str, list] = {}
_guard = threading.Lock()
_redis_client = None
_redis_client_url = ""
_redis_client_lock = threading.Lock()
# 降级为进程内锁时只告警一次，避免每台设备 / 每次任务重复刷屏
_local_fallback_logged = False
_local_fallback_log_lock = threading.Lock()


def _log_local_lock_fallback(reason: str) -> None:
    """首次使用进程内锁时告警，提示单 API 实例限制。"""
    global _local_fallback_logged
    with _local_fallback_log_lock:
        if _local_fallback_logged:
            return
        _local_fallback_logged = True
    logger.warning(
        "设备锁降级为进程内锁（%s）；进程内锁仅保证单 API 实例内互斥，"
        "多 API 实例部署请恢复 Redis 后再操作设备",
        reason,
    )


def _get_redis_client():
    """复用进程内 Redis 客户端并设置连接/读写超时。"""
    global _redis_client, _redis_client_url
    settings = get_settings()
    with _redis_client_lock:
        if _redis_client is not None and _redis_client_url == settings.redis_url:
            return _redis_client
        import redis

        _redis_client = redis.Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
            socket_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
            health_check_interval=30,
        )
        _redis_client_url = settings.redis_url
        return _redis_client


def _acquire_local_lock(key: str, timeout: float) -> threading.Lock | None:
    """获取进程内锁并维护引用计数；未拿到锁时立即归还引用计数。"""
    with _guard:
        entry = _local_locks.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _local_locks[key] = entry
        entry[1] += 1
        lock = entry[0]
    acquired = lock.acquire(timeout=max(float(timeout), 0.0))
    if not acquired:
        with _guard:
            entry = _local_locks.get(key)
            if entry is not None and entry[0] is lock:
                entry[1] -= 1
                if entry[1] <= 0:
                    _local_locks.pop(key, None)
        return None
    return lock


def _release_local_lock(key: str, lock: threading.Lock) -> None:
    try:
        lock.release()
    finally:
        with _guard:
            entry = _local_locks.get(key)
            if entry is not None and entry[0] is lock:
                entry[1] -= 1
                if entry[1] <= 0:
                    _local_locks.pop(key, None)


class LockBusyError(RuntimeError):
    """命名互斥锁被其他任务占用，或锁服务暂不可用。"""


class _LockHandle:
    def __init__(self, release) -> None:
        self._release = release

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._release()
        return False


class _RedisLockHandle(_LockHandle):
    """Redis 锁句柄：持锁期间后台线程续期，释放时校验 token 后删除。"""

    def __init__(self, client, key: str, token: str, ttl: int) -> None:
        self._client = client
        self._key = key
        self._token = token
        self._ttl = ttl
        self._stop = threading.Event()
        # 续期发现锁已不属于当前任务时置位，便于排查锁过期后的并发执行
        self.lost = threading.Event()
        self._renew_thread = threading.Thread(
            target=self._renew_loop, name=f"task-lock-renew:{key}", daemon=True
        )
        super().__init__(self._release)
        self._renew_thread.start()

    def _renew_loop(self) -> None:
        # 每 1/3 个锁周期续期一次，避免临界过期
        interval = max(1.0, self._ttl / 3)
        while not self._stop.wait(interval):
            try:
                renewed = self._client.eval(
                    _RENEW_SCRIPT, 1, self._key, self._token, self._ttl
                )
                if not renewed:
                    # 锁已不属于自己（过期后被其他任务抢占），停止续期并标记失效
                    self.lost.set()
                    logger.error("任务互斥锁续期失败，锁已失效（可能被其他任务抢占）: %s", self._key)
                    return
            except Exception:
                logger.warning("设备锁续期异常: %s", self._key, exc_info=True)

    def _release(self) -> None:
        self._stop.set()
        self._renew_thread.join(timeout=_RENEW_THREAD_JOIN_SECONDS)
        try:
            self._client.eval(_RELEASE_SCRIPT, 1, self._key, self._token)
        except Exception:
            logger.warning("释放设备锁失败: %s", self._key, exc_info=True)


def _acquire_redis_lock(client, key: str, ttl: int, wait_timeout: float) -> str | None:
    """在 wait_timeout 秒内轮询抢锁，成功返回 token，超时返回 None。"""
    deadline = time.monotonic() + max(float(wait_timeout), 0.0)
    while True:
        token = uuid.uuid4().hex
        if client.set(key, token, nx=True, ex=ttl):
            return token
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(_REDIS_LOCK_POLL_INTERVAL, remaining))


def named_lock(
    name: str,
    *,
    timeout: float = 0.0,
    ttl: int = _DEFAULT_LOCK_TTL,
) -> _LockHandle:
    """获取通用命名互斥锁，用于设备以外的跨进程/跨入口互斥场景（如 AD 域同步）。

    与设备锁共用同一套锁策略：celery / Redis 可达时使用 Redis 锁保证多进程互斥，
    本地单进程模式使用进程内锁；timeout=0（默认）时不等待，抢不到立即抛出
    LockBusyError，由调用方转换为明确的“任务正在执行中”提示，避免后台线程长时间阻塞。
    """
    key = f"netauto:lock:{name}"
    policy, policy_reason = device_lock_policy()
    if policy == "blocked":
        raise LockBusyError(f"任务锁暂不可用：{policy_reason}")
    if policy == "redis":
        try:
            client = _get_redis_client()
            token = _acquire_redis_lock(client, key, ttl, timeout)
        except Exception as exc:
            logger.error("Redis 命名锁操作失败: %s", key, exc_info=True)
            raise LockBusyError("任务锁服务（Redis）不可用，请稍后重试") from exc
        if not token:
            raise LockBusyError("任务正在执行中，请稍后重试")
        return _RedisLockHandle(client, key, token, ttl)
    # 降级 / eager 模式使用进程内锁；多实例部署仍需恢复 Redis 才能跨实例互斥
    lock = _acquire_local_lock(name, timeout)
    if lock is None:
        raise LockBusyError("任务正在执行中，请稍后重试")
    return _LockHandle(lambda k=name, l=lock: _release_local_lock(k, l))


def endpoint_key(host: str, port: int | None = None) -> str:
    """生成物理端点锁键：统一按 主机/IP + 端口 标识同一台被操作设备。

    业务网络设备按 管理IP+SSH/Telnet端口、DHCP 服务器按 IP（无端口记 0）、
    自动化设备按 host+port 生成同一命名空间键，不同资产配置同一端点时串行执行。
    """
    normalized_host = (host or "").strip().lower() or "-"
    try:
        normalized_port = int(port) if port else 0
    except (TypeError, ValueError):
        normalized_port = 0
    return f"endpoint:{normalized_host}:{normalized_port}"


def endpoint_lock(
    host: str,
    port: int | None = None,
    timeout: int = _DEFAULT_LOCK_WAIT_TIMEOUT,
    retries: int = _DEFAULT_LOCK_RETRIES,
    ttl: int = _DEFAULT_LOCK_TTL,
) -> _LockHandle:
    """获取物理端点互斥锁，覆盖业务设备、DHCP 服务器与自动化设备同端点访问。

    与 device_lock 使用同一套锁策略（Redis / 进程内降级）与等待重试语义；
    抢锁失败或锁服务不可用时抛出 DriverError，由目标执行逻辑记录具体失败原因。
    """
    name = endpoint_key(host, port)
    key = f"netauto:lock:{name}"
    policy, policy_reason = device_lock_policy()

    if policy == "blocked":
        raise DriverError(f"设备锁暂不可用：{policy_reason}")

    if policy == "redis":
        try:
            client = _get_redis_client()
        except Exception as exc:
            logger.error("Redis 客户端初始化失败，拒绝降级为进程内设备锁", exc_info=True)
            raise DriverError("设备锁服务（Redis）不可用，请稍后重试") from exc

        redis_error: Exception | None = None
        for attempt in range(retries + 1):
            try:
                token = _acquire_redis_lock(client, key, ttl, timeout)
            except Exception as exc:
                redis_error = exc
                logger.error("Redis 设备锁操作失败: %s", key, exc_info=True)
                break
            if token:
                return _RedisLockHandle(client, key, token, ttl)
            if attempt < retries:
                logger.info(
                    "设备端点锁被占用，已等待 %ss，开始第 %s/%s 次重试: %s",
                    timeout,
                    attempt + 1,
                    retries,
                    key,
                )
        if redis_error is not None:
            raise DriverError("设备锁服务（Redis）不可用，请稍后重试") from redis_error
        raise DriverError("设备正在被其他任务操作，请稍后重试")

    if get_settings().runtime_mode == "celery":
        _log_local_lock_fallback(policy_reason)
    for attempt in range(retries + 1):
        lock = _acquire_local_lock(name, timeout)
        if lock is not None:
            return _LockHandle(lambda k=name, l=lock: _release_local_lock(k, l))
        if attempt < retries:
            logger.info(
                "等待设备端点锁超时，重新等待重试（第 %s/%s 次）: %s",
                attempt + 1,
                retries,
                key,
            )
    raise DriverError("等待设备锁超时，请稍后重试")


def device_lock(
    device_id: int,
    timeout: int = _DEFAULT_LOCK_WAIT_TIMEOUT,
    retries: int = _DEFAULT_LOCK_RETRIES,
    ttl: int = _DEFAULT_LOCK_TTL,
) -> _LockHandle:
    """获取设备互斥锁。

    timeout：单次等待锁的最长时间（秒）；
    retries：抢锁失败后的重试次数；
    ttl：Redis 模式下锁过期时间（持锁期间后台自动续期）。
    """
    key = f"netauto:lock:device:{device_id}"
    policy, policy_reason = device_lock_policy()

    if policy == "blocked":
        # 刚从健康 Celery 进入降级：等待在途任务收尾，期间保持 fail-closed
        raise DriverError(f"设备锁暂不可用：{policy_reason}")

    if policy == "redis":
        try:
            client = _get_redis_client()
        except Exception as exc:
            logger.error("Redis 客户端初始化失败，拒绝降级为进程内设备锁", exc_info=True)
            raise DriverError("设备锁服务（Redis）不可用，请稍后重试") from exc

        redis_error: Exception | None = None
        for attempt in range(retries + 1):
            try:
                token = _acquire_redis_lock(client, key, ttl, timeout)
            except Exception as exc:
                # 多 worker 场景下进程内锁无法跨进程互斥，必须显式失败而不是静默降级
                redis_error = exc
                logger.error("Redis 设备锁操作失败: %s", key, exc_info=True)
                break
            if token:
                return _RedisLockHandle(client, key, token, ttl)
            if attempt < retries:
                logger.info(
                    "设备锁被占用，已等待 %ss，开始第 %s/%s 次重试: %s",
                    timeout,
                    attempt + 1,
                    retries,
                    key,
                )
        if redis_error is not None:
            raise DriverError("设备锁服务（Redis）不可用，请稍后重试") from redis_error
        raise DriverError("设备正在被其他任务操作，请稍后重试")

    # 仅 Redis 端口不可达且宽限期结束后进入本地锁；多 API 实例下无法跨进程互斥
    if get_settings().runtime_mode == "celery":
        _log_local_lock_fallback(policy_reason)
    for attempt in range(retries + 1):
        lock = _acquire_local_lock(str(device_id), timeout)
        if lock is not None:
            return _LockHandle(lambda k=str(device_id), l=lock: _release_local_lock(k, l))
        if attempt < retries:
            logger.info(
                "等待设备锁超时，重新等待重试（第 %s/%s 次）: %s",
                attempt + 1,
                retries,
                key,
            )
    raise DriverError("等待设备锁超时，请稍后重试")
