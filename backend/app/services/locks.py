"""设备级互斥锁：Celery 多 worker 下用 Redis，本地开发用进程锁。"""

import threading
import uuid

from app.core.config import get_settings
from app.drivers.base import DriverError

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


def device_lock(device_id: int, timeout: int = 1800) -> _LockHandle:
    settings = get_settings()
    key = f"netauto:lock:device:{device_id}"

    if settings.task_mode == "celery":
        try:
            import redis

            client = redis.Redis.from_url(settings.redis_url)
            token = uuid.uuid4().hex
            if not client.set(key, token, nx=True, ex=timeout):
                raise DriverError("设备正在被其他任务操作，请稍后重试")
            return _LockHandle(lambda: client.delete(key))
        except DriverError:
            raise
        except Exception:
            # Redis 不可用时退回进程内锁，保证单机开发可用
            pass

    lock = _local_lock(str(device_id))
    acquired = lock.acquire(timeout=timeout)
    if not acquired:
        raise DriverError("等待设备锁超时，请稍后重试")
    return _LockHandle(lock.release)
