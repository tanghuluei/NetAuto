"""设备级互斥锁：Celery 多 worker 下用 Redis，本地开发用进程锁。

Redis 模式特性：
- 锁带过期时间（默认 5 分钟），持锁期间由后台心跳线程持续续期，任务结束释放；
- 抢不到锁时轮询等待（单次默认 15 秒），最多重试 2 次；
- 释放/续期均先校验 token，避免锁过期被其他任务抢占后误删/误续期；
- Redis 连接设置连接/读写超时并复用进程内客户端，避免 Redis 故障拖死工作线程；
- 多进程模式（task_mode=celery）下 Redis 不可用时直接失败（fail-closed），
  不再静默降级为进程内锁导致跨进程失去互斥。
"""

import logging
import threading
import time
import uuid

from app.core.config import get_settings
from app.drivers.base import DriverError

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
            target=self._renew_loop, name=f"device-lock-renew:{key}", daemon=True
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
                    logger.error("设备锁续期失败，锁已失效（可能被其他任务抢占）: %s", self._key)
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
    settings = get_settings()
    key = f"netauto:lock:device:{device_id}"

    if settings.task_mode == "celery":
        try:
            client = _get_redis_client()
        except Exception as exc:
            logger.error("Redis 客户端初始化失败，多进程模式下拒绝降级为进程内设备锁", exc_info=True)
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
