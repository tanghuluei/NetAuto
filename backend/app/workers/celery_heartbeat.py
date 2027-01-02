"""Celery Worker / Beat 主循环自愈触达。

本地看门狗已取消运行期健康探测，只按进程退出拉起；Celery 进程卡死由应用内自愈负责：
- Worker：事件循环（asynloop）通过 hub.call_repeatedly 定时回调；同步事件循环
  （synloop）通过每个循环周期的 perform_pending_operations 回调刷新；
- Beat：自定义 PersistentScheduler 在每次 tick() 后刷新，并把下次休眠时间限制在
  5 秒以内，保证空闲时也按 5 秒节奏刷新；
- 触达只发生在主循环线程内，不使用独立后台线程代替刷新，避免主循环卡死时仍被误判健康；
- 自愈监控线程在首次 touch() 后启动，默认超过 SELF_HEAL_TIMEOUT_SECONDS（300 秒）无推进
  时记录关键日志并以退出码 75 主动退出，交由本地看门狗或 Docker restart policy 拉起。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from celery.beat import PersistentScheduler
from celery.worker.consumer import Consumer

from app.core.self_heal import SelfHealMonitor

logger = logging.getLogger(__name__)

# 主循环自愈触达间隔（秒），同时作为 Beat 空闲休眠上限与 beat_max_loop_interval
CELERY_LOOP_TOUCH_INTERVAL_SECONDS = 5.0

# 与看门狗 SERVICE_LABELS / 日志服务名保持一致
WORKER_SELF_HEAL_SERVICE = "celery-worker"
BEAT_SELF_HEAL_SERVICE = "celery-beat"


class LoopSelfHealTouch:
    """主循环自愈触达节流器。

    仅在 Celery 主循环线程中调用 touch()；按固定间隔刷新 SelfHealMonitor 中对应组件的
    最后有效工作时间，避免同步事件循环高频调用重复加锁。clock 可在测试中替换为伪时钟。
    """

    def __init__(
        self,
        monitor: SelfHealMonitor,
        component: str,
        *,
        interval: float = CELERY_LOOP_TOUCH_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.monitor = monitor
        self.component = component
        self.interval = max(float(interval), 0.1)
        self._clock = clock
        self._last_touch: float | None = None

    def touch(self, *, force: bool = False) -> bool:
        """按间隔刷新自愈时间戳，返回本次是否实际刷新。

        force=True 用于主循环刚启动 / 重新注册事件循环时立即建立时间戳。
        """
        now = self._clock()
        if (
            not force
            and self._last_touch is not None
            and now - self._last_touch < self.interval
        ):
            return False
        self._last_touch = now
        self.monitor.touch(self.component)
        return True


class NetAutoConsumer(Consumer):
    """带主循环自愈触达的 Celery Worker Consumer。

    通过 celery 配置 worker_consumer 启用。事件循环 / 同步循环两条路径都只在
    Worker 主循环线程内调用 LoopSelfHealTouch.touch()，主循环卡死时时间戳停止刷新。
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._self_heal = SelfHealMonitor(WORKER_SELF_HEAL_SERVICE)
        self._loop_touch = LoopSelfHealTouch(self._self_heal, "worker-loop")
        self._touch_timer_entry: Any = None

    def start(self) -> None:
        """进入 Consumer 重连主循环前先触达一次，随后由事件循环周期刷新。"""
        self._loop_touch.touch(force=True)
        super().start()

    def stop(self) -> None:
        """收到停止指令时先停用自愈监控，避免优雅关闭耗时超过阈值触发误退出。"""
        self._self_heal.stop()
        super().stop()

    def shutdown(self) -> None:
        """Worker 关闭流程中停止自愈监控，避免任务排空期间被判定为主循环卡死。"""
        self._self_heal.stop()
        super().shutdown()

    def _refresh_loop_touch(self) -> None:
        """asynloop 定时器回调：在主事件循环线程中刷新自愈时间戳。"""
        self._loop_touch.touch()

    def register_with_event_loop(self, hub: Any) -> None:
        """注册异步事件循环组件时挂载 5 秒重复自愈触达定时器。"""
        super().register_with_event_loop(hub)
        # 立即刷新一次，避免连接建立后等待完整 5 秒才建立有效工作时间
        self._loop_touch.touch(force=True)
        timer_entry = self._touch_timer_entry
        if timer_entry is not None:
            try:
                timer_entry.cancel()
            except Exception:  # noqa: BLE001 - 旧定时器已失效时忽略
                pass
        try:
            self._touch_timer_entry = hub.call_repeatedly(
                CELERY_LOOP_TOUCH_INTERVAL_SECONDS,
                self._refresh_loop_touch,
            )
        except Exception:  # noqa: BLE001 - 注册失败不阻断 Worker 启动
            logger.exception("注册 Celery Worker 主循环自愈触达定时器失败")

    def perform_pending_operations(self) -> None:
        """同步事件循环每个周期都会调用本方法，在主线程内顺带节流刷新自愈时间戳。"""
        super().perform_pending_operations()
        self._loop_touch.touch()


class NetAutoPersistentScheduler(PersistentScheduler):
    """带主循环自愈触达的 Celery Beat 调度器。

    通过 celery 配置 beat_scheduler 启用。每次 tick() 成功后刷新自愈时间戳；返回值限制为
    不超过 5 秒，使 Beat 空闲时也会每 5 秒醒来刷新一次。
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._self_heal = SelfHealMonitor(BEAT_SELF_HEAL_SERVICE)
        self._loop_touch = LoopSelfHealTouch(self._self_heal, "beat-scheduler")

    def tick(self, *args: Any, **kwargs: Any) -> Any:
        """执行调度 tick 并刷新自愈时间戳，同时把主循环休眠时间限制在触达间隔内。"""
        interval = super().tick(*args, **kwargs)
        self._loop_touch.touch()
        try:
            delay = float(interval)
        except (TypeError, ValueError):
            return interval
        if delay > CELERY_LOOP_TOUCH_INTERVAL_SECONDS:
            return CELERY_LOOP_TOUCH_INTERVAL_SECONDS
        return interval

    def close(self) -> Any:
        """Beat 优雅关闭时先停止自愈监控，再执行父类持久化调度器清理。"""
        self._self_heal.stop()
        return super().close()
