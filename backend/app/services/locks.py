"""设备级互斥锁：Celery 多 worker 下用 Redis，本地开发用进程锁。

Redis 模式特性：
- 锁带过期时间（默认 5 分钟），持锁期间由后台心跳线程持续续期，任务结束释放；
- 抢不到锁时轮询等待（最长等待一个锁周期），仍未拿到则重试，最多重试 2 次；
- 释放/续期均先校验 token，避免锁过期被其他任务抢占后误删/误续期。
"""

import logging
import threading
import time
import uuid

from app.core.config import get_settings
from app.drivers.base import DriverError

logger = logging.getLogger(__name__)

# 默认锁过期时间（秒）与抢锁失败后的重试次数
_DEFAULT_LOCK_TTL = 300
_DEFAULT_LOCK_RETRIES = 2
# Redis 模式下轮询等待锁释放的间隔（秒）
_REDIS_LOCK_POLL_INTERVAL = 2.0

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

_local_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()


def _local_lock(key: str) -> threading.Lock:
    with _guard:
        if key not in _local_locks:
            _local_locks[key] = threading.Lock()
        return _local_locks[key]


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
                    # 锁已不属于自己（过期后被其他任务抢占），停止续期
                    logger.warning("设备锁续期失败，锁已失效: %s", self._key)
                    return
            except Exception:
                logger.warning("设备锁续期异常: %s", self._key, exc_info=True)

    def _release(self) -> None:
        self._stop.set()
        self._renew_thread.join(timeout=5)
        try:
            self._client.eval(_RELEASE_SCRIPT, 1, self._key, self._token)
        except Exception:
            logger.warning("释放设备锁失败: %s", self._key, exc_info=True)
        finally:
            try:
                self._client.close()
            except Exception:
                pass


def _acquire_redis_lock(client, key: str, ttl: int) -> str | None:
    """在 ttl 秒内轮询抢锁，成功返回 token，超时返回 None。"""
    deadline = time.monotonic() + ttl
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
    timeout: int = _DEFAULT_LOCK_TTL,
    retries: int = _DEFAULT_LOCK_RETRIES,
) -> _LockHandle:
    """获取设备互斥锁。

    timeout：Redis 模式下为锁过期时间（持锁期间自动续期），本地模式下为单次等待锁的最长时间；
    抢锁失败时等待一个 timeout 周期后重试，最多重试 retries 次。
    """
    settings = get_settings()
    key = f"netauto:lock:device:{device_id}"

    if settings.task_mode == "celery":
        client = None
        try:
            import redis

            client = redis.Redis.from_url(settings.redis_url)
        except Exception:
            logger.warning("Redis 初始化失败，退回进程内设备锁", exc_info=True)

        if client is not None:
            for attempt in range(retries + 1):
                try:
                    token = _acquire_redis_lock(client, key, timeout)
                except Exception:
                    # Redis 不可用时退回进程内锁，保证单机开发可用
                    logger.warning("Redis 操作失败，退回进程内设备锁", exc_info=True)
                    try:
                        client.close()
                    except Exception:
                        pass
                    client = None
                    break
                if token:
                    return _RedisLockHandle(client, key, token, timeout)
                if attempt < retries:
                    logger.info(
                        "设备锁被占用，已等待 %ss，开始第 %s/%s 次重试: %s",
                        timeout,
                        attempt + 1,
                        retries,
                        key,
                    )
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
                raise DriverError("设备正在被其他任务操作，请稍后重试")

    lock = _local_lock(str(device_id))
    for attempt in range(retries + 1):
        if lock.acquire(timeout=timeout):
            return _LockHandle(lock.release)
        if attempt < retries:
            logger.info(
                "等待设备锁超时，重新等待重试（第 %s/%s 次）: %s",
                attempt + 1,
                retries,
                key,
            )
    raise DriverError("等待设备锁超时，请稍后重试")
