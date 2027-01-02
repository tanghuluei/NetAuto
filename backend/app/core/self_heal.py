"""应用内自愈监控：按主循环“最后有效工作时间”主动退出。

NetAuto 的本地看门狗、Docker restart policy 等进程管理器只负责“进程退出 → 拉起”。
为避免主循环卡死但进程仍存活时长期不可用，本模块在应用进程内维护各关键循环最近一次
有效工作的时间戳（time.monotonic 单调时钟），由后台线程周期检查；超过阈值仍无推进时
记录关键日志、刷新日志输出并以约定退出码 75 主动退出，交由外部进程管理器按各自策略
（本地看门狗配额 / 退避、Docker restart policy 指数退避等）重新拉起。

设计边界：
- 采用“按组件登记”的方式：某组件在首次 touch() 前不参与判定，因此服务初始化阶段
  不会被误判；只有主循环真正开始推进后才建立时间戳。
- 触达时间戳必须来自关键主循环线程本身（事件循环 / Celery 主循环 / 配置轮询循环 /
  UDP 服务线程等），不能在独立后台线程里代替刷新；否则主循环卡死时时间戳仍会更新。
- 监控线程感知到墙钟间隔明显超过检查周期时，视为系统休眠 / 待机恢复或监控线程被冻结，
  重置全部组件时间戳并跳过本次判定，避免唤醒后立即误退出。
- 阈值默认 300 秒（5 分钟），检查间隔默认 5 秒，均可通过环境变量调整；
  SELF_HEAL_ENABLED=false 可临时关闭（仅用于调试，生产环境应保持开启）。
- 退出码固定为 75（EX_TEMPFAIL），非零退出可被 Docker restart policy / systemd on-failure
  等进程管理器识别；退出前尽力刷新日志与标准输出，避免关键错误信息丢失。
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Mapping

# 自愈主动退出使用的非零退出码（EX_TEMPFAIL），表示临时性内部故障等待进程管理器拉起
SELF_HEAL_EXIT_CODE = 75
# 默认阈值与检查周期：任务/主循环 5 分钟没有推进则判定卡死；每 5 秒检查一次
DEFAULT_TIMEOUT_SECONDS = 300.0
DEFAULT_CHECK_INTERVAL_SECONDS = 5.0
# 监控线程相邻两轮墙钟间隔超过“检查间隔 + 该余量”时，判定为系统休眠恢复或线程被冻结
DEFAULT_RESUME_DETECT_GAP_SECONDS = 10.0

ENV_SELF_HEAL_ENABLED = "SELF_HEAL_ENABLED"
ENV_SELF_HEAL_TIMEOUT_SECONDS = "SELF_HEAL_TIMEOUT_SECONDS"
ENV_SELF_HEAL_CHECK_INTERVAL_SECONDS = "SELF_HEAL_CHECK_INTERVAL_SECONDS"
ENV_SELF_HEAL_RESUME_DETECT_GAP_SECONDS = "SELF_HEAL_RESUME_DETECT_GAP_SECONDS"

logger = logging.getLogger(__name__)


def _parse_bool(raw: str, *, name: str) -> bool:
    """解析布尔环境变量；无法识别时记录告警并回退为 True（默认开启自愈）。"""
    value = str(raw or "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    logger.warning("环境变量 %s=%r 无法识别，按默认值 true（开启自愈）处理", name, raw)
    return True


def _parse_positive_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    *,
    allow_zero: bool = False,
) -> float:
    """解析正数浮点环境变量；缺失、非法或越界时记录告警并回退默认值。"""
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning("环境变量 %s=%r 不是合法数字，使用默认值 %g", name, raw, default)
        return float(default)
    if allow_zero:
        valid = value >= 0
    else:
        valid = value > 0
    if not valid:
        logger.warning("环境变量 %s=%r 取值越界，使用默认值 %g", name, raw, default)
        return float(default)
    return float(value)


@dataclass(frozen=True)
class SelfHealConfig:
    """应用内自愈配置，支持通过 SELF_HEAL_* 环境变量覆盖。"""

    enabled: bool = True
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    check_interval_seconds: float = DEFAULT_CHECK_INTERVAL_SECONDS
    resume_detect_gap_seconds: float = DEFAULT_RESUME_DETECT_GAP_SECONDS

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "SelfHealConfig":
        """从环境变量解析配置；非法值记录告警并回退默认值，避免监控配置错误拖垮业务进程。"""
        env = os.environ if environ is None else environ
        enabled = _parse_bool(env.get(ENV_SELF_HEAL_ENABLED, "true"), name=ENV_SELF_HEAL_ENABLED)
        timeout = _parse_positive_float(
            env, ENV_SELF_HEAL_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS
        )
        interval = _parse_positive_float(
            env, ENV_SELF_HEAL_CHECK_INTERVAL_SECONDS, DEFAULT_CHECK_INTERVAL_SECONDS
        )
        resume_gap = _parse_positive_float(
            env,
            ENV_SELF_HEAL_RESUME_DETECT_GAP_SECONDS,
            DEFAULT_RESUME_DETECT_GAP_SECONDS,
            allow_zero=True,
        )
        # 检查间隔不允许大于超时阈值的一半，否则最坏情况下要等待接近两倍阈值才能发现卡死；
        # 超过时自动收缩到阈值的一半（下限 0.01 秒，兼容测试中的极小阈值）
        max_interval = max(timeout / 2.0, 0.01)
        if interval > max_interval:
            logger.warning(
                "环境变量 %s=%g 超过自愈超时阈值 %g 的一半，按 %.3g 秒执行检查",
                ENV_SELF_HEAL_CHECK_INTERVAL_SECONDS,
                interval,
                timeout,
                max_interval,
            )
            interval = max_interval
        return cls(
            enabled=enabled,
            timeout_seconds=timeout,
            check_interval_seconds=interval,
            resume_detect_gap_seconds=resume_gap,
        )


class SelfHealMonitor:
    """单个服务进程的主循环自愈监控器（线程安全、延迟启动）。

    用法：在服务入口创建实例；在主循环线程中周期调用 touch(组件名)；
    首次 touch() 时自动启动后台监控线程；服务优雅停止时调用 stop()。
    测试可通过 clock / wall_clock / exit_func 注入伪时钟与退出回调。
    """

    def __init__(
        self,
        name: str,
        config: SelfHealConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        exit_func: Callable[[int], None] | None = None,
        log: logging.Logger | None = None,
    ) -> None:
        self.name = str(name)
        self.config = config if config is not None else SelfHealConfig.from_env()
        self._clock = clock
        self._wall_clock = wall_clock
        self._exit_func = exit_func
        self._logger = log if log is not None else logger
        self._lock = threading.Lock()
        self._last_work: dict[str, float] = {}
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._exiting = False
        self._prev_wall: float | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    @property
    def started(self) -> bool:
        return self._started

    def touch(self, component: str = "main") -> None:
        """标记指定主循环组件刚刚完成一轮有效工作；首次调用时启动监控线程。"""
        if not self.enabled:
            return
        key = str(component or "main")
        now = self._clock()
        start_thread: threading.Thread | None = None
        with self._lock:
            self._last_work[key] = now
            if self._started or self._stop_event.is_set():
                return
            self._started = True
            self._prev_wall = self._wall_clock()
            start_thread = threading.Thread(
                target=self._run,
                name=f"netauto-self-heal-{self.name}",
                daemon=True,
            )
            self._thread = start_thread
        if start_thread is not None:
            start_thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """停止监控线程（服务优雅停止时调用），避免关闭清理阶段触发自愈退出。"""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=timeout)
            except RuntimeError:
                pass

    def unregister(self, component: str) -> None:
        """移除一个按需停止的组件（动态循环停止时避免被判定为卡死）。"""
        with self._lock:
            self._last_work.pop(str(component or "main"), None)

    def component_age(self, component: str = "main") -> float | None:
        """返回组件距离上次有效工作的时间（无记录返回 None），主要用于诊断测试。"""
        with self._lock:
            value = self._last_work.get(str(component or "main"))
        if value is None:
            return None
        return max(0.0, self._clock() - value)

    def _run(self) -> None:
        interval = self.config.check_interval_seconds
        while not self._stop_event.wait(interval):
            try:
                self._handle_iteration(self._clock(), self._wall_clock())
            except Exception:  # noqa: BLE001 - 监控线程异常不能直接拖垮业务，记录后继续下一轮
                self._logger.exception("%s 应用内自愈检查线程执行异常", self.name)
            if self._exiting:
                return

    def _handle_iteration(self, now_mono: float, now_wall: float) -> list[tuple[str, float]]:
        """执行一次判定（独立方法便于单元测试注入伪时钟）：返回超时组件列表。"""
        if self._stop_event.is_set() or self._exiting:
            return []
        resume_threshold = (
            self.config.check_interval_seconds + self.config.resume_detect_gap_seconds
        )
        previous_wall = self._prev_wall
        if previous_wall is not None and now_wall - previous_wall >= resume_threshold:
            # 系统休眠 / 待机恢复或监控线程被冻结：重置全部组件时间戳，避免唤醒瞬间误退出
            with self._lock:
                for key in list(self._last_work):
                    self._last_work[key] = now_mono
            self._prev_wall = now_wall
            self._logger.warning(
                "%s 检测到系统休眠恢复或自愈监控线程被冻结（墙钟间隔 %.1f 秒），"
                "已重置全部主循环时间戳并跳过本次判定",
                self.name,
                now_wall - previous_wall,
            )
            return []
        self._prev_wall = now_wall

        timeout = self.config.timeout_seconds
        stale: list[tuple[str, float]] = []
        with self._lock:
            items = list(self._last_work.items())
        for component, last_work in items:
            age = now_mono - last_work
            if age >= timeout:
                stale.append((component, age))
        if stale:
            return self._trigger_exit(stale, now_mono)
        return []

    @staticmethod
    def _flush_log_handlers() -> None:
        """刷新所有日志处理器缓冲，避免 os._exit 丢失最后一条关键日志。

        不调用 logging.shutdown()：测试注入 exit_func 时关闭全局处理器会破坏后续测试日志，
        且 os._exit 本身会终止进程，只需确保缓冲内容落盘 / 输出到管道即可。
        """
        handlers: list[logging.Handler] = list(logging.getLogger().handlers)
        for name in list(logging.root.manager.loggerDict):
            candidate = logging.root.manager.loggerDict.get(name)
            if isinstance(candidate, logging.Logger):
                handlers.extend(candidate.handlers)
        seen: set[int] = set()
        for handler in handlers:
            if id(handler) in seen:
                continue
            seen.add(id(handler))
            try:
                handler.flush()
            except Exception:  # noqa: BLE001 - 刷新失败不能阻断退出
                pass

    def _trigger_exit(
        self, stale: list[tuple[str, float]], now_mono: float | None = None
    ) -> list[tuple[str, float]]:
        """确认超时后记录关键日志、刷新输出并主动退出进程；只执行一次。

        判定 stale 后到真正退出之间主循环仍可能完成一轮有效工作（touch），因此持锁按
        当前单调时钟复核一次，只有仍有组件超时才退出，避免与主循环并发竞争导致误杀。
        返回最终确认超时的组件列表（全部已恢复时返回空列表）。
        """
        current = self._clock() if now_mono is None else now_mono
        timeout = self.config.timeout_seconds
        with self._lock:
            if self._exiting:
                return []
            confirmed = [
                (component, current - self._last_work[component])
                for component, _age in stale
                if component in self._last_work
                and current - self._last_work[component] >= timeout
            ]
            if not confirmed:
                return []
            self._exiting = True
        stale = confirmed
        detail = "、".join(f"{component} 已 {age:.1f} 秒未推进" for component, age in stale)
        self._logger.critical(
            "%s 应用内自愈触发：%s（阈值 %.1f 秒），主动退出（退出码 %d）并等待进程管理器拉起",
            self.name,
            detail,
            self.config.timeout_seconds,
            SELF_HEAL_EXIT_CODE,
        )
        # 退出前尽力刷新日志处理器与标准输出，避免管道采集 / 容器日志丢失最后一条关键记录
        self._flush_log_handlers()
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:  # noqa: BLE001
                pass
        if self._exit_func is not None:
            self._exit_func(SELF_HEAL_EXIT_CODE)
            return stale
        os._exit(SELF_HEAL_EXIT_CODE)
        return stale
