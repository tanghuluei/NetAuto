"""Celery Worker / Beat 本地主循环心跳。

本地看门狗不能只检查 Celery 进程是否存活：主事件循环 / 调度循环死锁时进程仍然存在。
本模块把心跳写入 logs/.state/heartbeat/<服务名>.json，且只在主循环线程内刷新：

- Worker：事件循环（asynloop）通过 hub.call_repeatedly 定时回调；同步事件循环
  （synloop）通过每个循环周期的 perform_pending_operations 回调刷新；
- Beat：自定义 PersistentScheduler 在每次 tick() 后刷新，并把下次休眠时间限制在
  5 秒以内，保证空闲时也按 5 秒节奏写入心跳；
- 不使用后台线程写心跳，避免主循环卡死时后台线程仍持续刷新导致看门狗误判健康；
- 写入失败只记录告警，不阻断 Celery 主流程，由看门狗按心跳超时走异常处理。
"""

from __future__ import annotations

import atexit
import logging
import os
import time
from typing import Any, Callable

from celery.beat import PersistentScheduler
from celery.worker.consumer import Consumer

from app.core.runtime_status import (
    CELERY_HEARTBEAT_INTERVAL_SECONDS,
    remove_service_status,
    write_service_heartbeat,
)

logger = logging.getLogger(__name__)

# 与看门狗 SERVICE_LABELS / 运行时状态文件名保持一致
WORKER_HEARTBEAT_SERVICE = "celery-worker"
BEAT_HEARTBEAT_SERVICE = "celery-beat"

_atexit_registered = False


def _cleanup_process_heartbeats() -> None:
    """进程正常退出时只清理属于当前进程 PID 的心跳文件，避免遗留误导后续检查。"""
    pid = os.getpid()
    for service in (WORKER_HEARTBEAT_SERVICE, BEAT_HEARTBEAT_SERVICE):
        remove_service_status(service, pid=pid)


def _ensure_cleanup_registered() -> None:
    """首次成功写入心跳时注册 atexit 清理，进程正常退出自动删除自己的心跳文件。"""
    global _atexit_registered
    if not _atexit_registered:
        atexit.register(_cleanup_process_heartbeats)
        _atexit_registered = True


class LoopHeartbeat:
    """主循环心跳写入节流器。

    仅在 Celery 主循环线程中调用 touch()；按固定间隔原子刷新状态文件。
    clock 可在测试中替换为伪时钟，便于验证 5 秒节流逻辑。
    """

    def __init__(
        self,
        service: str,
        *,
        interval: float = CELERY_HEARTBEAT_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.service = service
        self.interval = max(float(interval), 0.1)
        self._clock = clock
        self._last_write: float | None = None
        self._last_error_logged = False

    def touch(
        self,
        *,
        force: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> bool:
        """按间隔刷新心跳文件，返回本次是否实际写入。

        force=True 用于主循环刚启动 / 重新注册事件循环时立即建立心跳；
        写入异常只记录一次告警，下次周期继续尝试，不抛出到 Celery 主流程。
        """
        now = self._clock()
        if (
            not force
            and self._last_write is not None
            and now - self._last_write < self.interval
        ):
            return False
        self._last_write = now
        try:
            write_service_heartbeat(
                self.service,
                extra=extra,
                interval=self.interval,
            )
        except Exception as exc:  # noqa: BLE001 - 心跳失败不能中断 Celery 主循环
            if not self._last_error_logged:
                self._last_error_logged = True
                logger.warning("%s 主循环心跳写入失败：%s", self.service, exc)
            return False
        self._last_error_logged = False
        _ensure_cleanup_registered()
        return True


class NetAutoConsumer(Consumer):
    """带本地主循环心跳的 Celery Worker Consumer。

    通过 celery 配置 worker_consumer 启用。事件循环 / 同步循环两条路径都只在
    Worker 主循环线程内调用 LoopHeartbeat.touch()，主循环卡死时心跳停止刷新。
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._loop_heartbeat = LoopHeartbeat(WORKER_HEARTBEAT_SERVICE)
        self._heartbeat_timer_entry: Any = None

    def start(self) -> None:
        """进入 Consumer 重连主循环前先写一次初始心跳，随后由事件循环周期刷新。"""
        self._loop_heartbeat.touch(force=True, extra={"loop": "starting"})
        super().start()

    def _refresh_loop_heartbeat(self) -> None:
        """asynloop 定时器回调：在主事件循环线程中刷新心跳。"""
        self._loop_heartbeat.touch(extra={"loop": "async"})

    def register_with_event_loop(self, hub: Any) -> None:
        """注册异步事件循环组件时挂载 5 秒重复心跳定时器。"""
        super().register_with_event_loop(hub)
        # 立即刷新一次，避免连接建立后等待完整 5 秒才出现心跳文件
        self._loop_heartbeat.touch(force=True, extra={"loop": "async"})
        timer_entry = self._heartbeat_timer_entry
        if timer_entry is not None:
            try:
                timer_entry.cancel()
            except Exception:  # noqa: BLE001 - 旧定时器已失效时忽略
                pass
        try:
            self._heartbeat_timer_entry = hub.call_repeatedly(
                CELERY_HEARTBEAT_INTERVAL_SECONDS,
                self._refresh_loop_heartbeat,
            )
        except Exception:  # noqa: BLE001 - 注册失败不阻断 Worker 启动
            logger.exception("注册 Celery Worker 主循环心跳定时器失败")

    def perform_pending_operations(self) -> None:
        """同步事件循环每个周期都会调用本方法，在主线程内顺带节流刷新心跳。"""
        super().perform_pending_operations()
        self._loop_heartbeat.touch(extra={"loop": "sync"})


class NetAutoPersistentScheduler(PersistentScheduler):
    """带本地主循环心跳的 Celery Beat 调度器。

    通过 celery 配置 beat_scheduler 启用。每次 tick() 成功后刷新心跳；返回值限制为
    不超过心跳间隔，使 Beat 空闲时也会每 5 秒醒来刷新一次心跳。
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._loop_heartbeat = LoopHeartbeat(BEAT_HEARTBEAT_SERVICE)
        super().__init__(*args, **kwargs)
        self._loop_heartbeat.touch(force=True, extra={"mode": "starting"})

    def tick(self, *args: Any, **kwargs: Any) -> Any:
        """执行调度 tick 并刷新心跳，同时把主循环休眠时间限制在心跳间隔内。"""
        interval = super().tick(*args, **kwargs)
        self._loop_heartbeat.touch(extra={"mode": "scheduling"})
        try:
            delay = float(interval)
        except (TypeError, ValueError):
            return interval
        if delay > CELERY_HEARTBEAT_INTERVAL_SECONDS:
            return CELERY_HEARTBEAT_INTERVAL_SECONDS
        return interval
