"""Celery Beat 心跳任务日志汇总。

`beat.heartbeat` 每 10 秒投递并由 Celery Worker 执行一次，Celery Beat / Worker 的
逐条任务日志（Sending due task / received / succeeded）会持续刷屏。本模块：

- 在 Celery Beat / Worker 日志器上挂载过滤器，丢弃 `beat-heartbeat` /
  `beat.heartbeat` 任务的 INFO 级逐条日志（WARNING 及以上仍实时输出），
  不影响其他 Celery 任务的日志；
- 在 `record_celery_beat_heartbeat()` 中按每次心跳执行累计结果：成功刷新 Redis
  心跳键记为正常，异常记为失败并记录发生时间与原因；
- 后台本地线程每个汇总周期（默认 1 小时）通过 app.celery_heartbeat 日志器输出
  一条汇总：“[最近 1 小时] 探测 N 次，正常 X 次，异常 Y 次；异常时间：...”，
  无心跳的周期不输出。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

# 默认每小时输出一次汇总
DEFAULT_SUMMARY_INTERVAL_SECONDS = 3600.0
REPORT_LOGGER_NAME = "app.celery_heartbeat"
# Beat schedule 条目名与任务名，用于识别心跳任务产生的日志
HEARTBEAT_ENTRY_NAME = "beat-heartbeat"
HEARTBEAT_TASK_NAME = "beat.heartbeat"
# Celery Beat 投递心跳任务、Worker 接收 / 执行 / 失败日志所在的日志器
CELERY_HEARTBEAT_LOGGERS = (
    "celery.beat",
    "celery.worker.strategy",
    "celery.app.trace",
)
_HEARTBEAT_FILE_HANDLER_FLAG = "_netauto_celery_heartbeat_file_handler"
_HEARTBEAT_LOG_FILTER_NAME = "netauto-celery-heartbeat-task-filter"


@dataclass(frozen=True)
class CeleryHeartbeatStats:
    """一个汇总周期内的心跳任务统计快照。"""

    total: int
    ok: int
    errors: int
    # 每次异常的发生时间与原因，按发生顺序记录：(本地时间字符串, 原因)
    anomalies: list[tuple[str, str]] = field(default_factory=list)


class CeleryHeartbeatSummary:
    """累计 Celery Beat 心跳任务的执行结果，并按周期输出一条汇总日志。"""

    def __init__(
        self,
        interval_seconds: float = DEFAULT_SUMMARY_INTERVAL_SECONDS,
        *,
        report_logger_name: str = REPORT_LOGGER_NAME,
    ) -> None:
        self.interval_seconds = max(0.001, float(interval_seconds))
        self._report_logger = logging.getLogger(report_logger_name)
        self._lock = threading.Lock()
        self._thread_lock = threading.Lock()
        self._total = 0
        self._ok = 0
        self._errors = 0
        self._anomalies: list[tuple[str, str]] = []
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def record_success(self) -> None:
        """记录一次正常的心跳任务执行。"""
        with self._lock:
            self._total += 1
            self._ok += 1

    def record_failure(self, reason: str = "") -> None:
        """记录一次异常的心跳任务执行，并记录发生时间与原因。"""
        from app.core.timeutil import now_local

        stamp = now_local().strftime("%Y-%m-%d %H:%M:%S")
        text = (reason or "心跳任务执行异常").strip()
        with self._lock:
            self._total += 1
            self._errors += 1
            self._anomalies.append((stamp, text))

    def start(self) -> None:
        """启动后台守护线程，按周期输出汇总；已运行时不重复创建。"""
        with self._thread_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event = threading.Event()
            thread = threading.Thread(
                target=self._run,
                name="netauto-celery-heartbeat-summary",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        """停止后台汇总线程并等待其退出。"""
        with self._thread_lock:
            event = self._stop_event
            thread = self._thread
            self._thread = None
        event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _run(self) -> None:
        """后台线程主体：每个周期尝试输出一次汇总，异常不影响主流程。"""
        event = self._stop_event
        while not event.wait(self.interval_seconds):
            try:
                self.flush()
            except Exception:  # noqa: BLE001 - 汇总失败不能影响 Celery 心跳任务
                logging.getLogger(__name__).exception("输出 Celery Beat 心跳汇总失败")

    def flush(self) -> CeleryHeartbeatStats | None:
        """取出并清零当前累计，存在心跳任务时输出一条汇总日志。"""
        with self._lock:
            if self._total == 0:
                return None
            stats = CeleryHeartbeatStats(
                total=self._total,
                ok=self._ok,
                errors=self._errors,
                anomalies=list(self._anomalies),
            )
            self._total = 0
            self._ok = 0
            self._errors = 0
            self._anomalies.clear()

        message = (
            f"[{self._format_window()}] 探测 {stats.total} 次，正常 {stats.ok} 次，"
            f"异常 {stats.errors} 次"
        )
        # 写清楚每次异常的发生时间及原因，便于按时间点回溯
        if stats.anomalies:
            detail = "、".join(
                f"{stamp}（{reason}）" for stamp, reason in stats.anomalies
            )
            message += f"；异常时间：{detail}"
        self._report_logger.info(message)
        return stats

    def _format_window(self) -> str:
        """把汇总周期格式化为易读的时间窗口描述。"""
        seconds = self.interval_seconds
        if seconds == 3600:
            return "最近 1 小时"
        if seconds % 60 == 0:
            return f"最近 {int(seconds // 60)} 分钟"
        return f"最近 {seconds:g} 秒"


class HeartbeatTaskLogFilter(logging.Filter):
    """过滤 Celery Beat / Worker 中 beat.heartbeat 任务的逐条日志。"""

    def __init__(self) -> None:
        super().__init__(name=_HEARTBEAT_LOG_FILTER_NAME)

    def filter(self, record: logging.LogRecord) -> bool:
        """丢弃 heartbeat 任务的常规逐条日志，保留告警/错误及其他任务日志。

        INFO 级别的投递/接收/成功日志由小时汇总替代；WARNING 及以上（如任务
        执行抛出未预期异常、Beat 投递失败）仍实时输出，避免故障被汇总掩盖。
        """
        if record.levelno >= logging.WARNING:
            return True
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - 格式化异常时保持放行，避免吞掉日志
            return True
        if HEARTBEAT_TASK_NAME in message or HEARTBEAT_ENTRY_NAME in message:
            return False
        return True


def _configure_report_logger() -> None:
    """为心跳汇总日志器挂载独立处理器，避免 Celery 接管 root 后丢失汇总日志。

    - 看门狗捕获模式（本地启动）：输出到 stderr 控制台流，由看门狗管道统一写入当前
      Celery 服务日志（子进程不直接打开日志文件，避免 Windows 多进程轮转重命名失败）；
    - 非捕获模式（Docker 容器、手动启动）：直接挂载当前 Celery 服务日志处理器
      （Celery Worker 写 logs/backend.log/celery-worker/celery-worker.log，Beat 写
      logs/backend.log/celery-beat/celery-beat.log）。
    """
    logger = logging.getLogger(REPORT_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    if any(
        getattr(handler, _HEARTBEAT_FILE_HANDLER_FLAG, False)
        for handler in logger.handlers
    ):
        logger.propagate = False
        return
    try:
        from app.core.log_setup import (
            build_log_formatter,
            build_service_file_handler,
            resolve_log_service,
            stdout_captured_to_log,
        )

        service = resolve_log_service()
        if stdout_captured_to_log():
            handler: logging.Handler = logging.StreamHandler()
        else:
            handler = build_service_file_handler(service)
        handler.setFormatter(build_log_formatter())
    except Exception:  # noqa: BLE001 - 极端环境下退回 root 日志配置
        logger.propagate = True
        return
    setattr(handler, _HEARTBEAT_FILE_HANDLER_FLAG, True)
    logger.addHandler(handler)
    logger.propagate = False


def install_celery_heartbeat_log_filter() -> None:
    """在 Celery Beat / Worker 日志器上安装心跳任务日志过滤器（幂等）。"""
    for name in CELERY_HEARTBEAT_LOGGERS:
        logger = logging.getLogger(name)
        if not any(
            isinstance(existing, HeartbeatTaskLogFilter) for existing in logger.filters
        ):
            logger.addFilter(HeartbeatTaskLogFilter())


_controller_lock = threading.Lock()
_controller: CeleryHeartbeatSummary | None = None


def install_celery_heartbeat_summary(
    interval_seconds: float = DEFAULT_SUMMARY_INTERVAL_SECONDS,
) -> CeleryHeartbeatSummary:
    """创建心跳汇总控制器并启动小时级汇总线程（幂等）。"""
    global _controller
    with _controller_lock:
        if _controller is None:
            _configure_report_logger()
            _controller = CeleryHeartbeatSummary(interval_seconds=interval_seconds)
        _controller.start()
        return _controller


def shutdown_celery_heartbeat_summary() -> None:
    """停止心跳汇总线程（供测试或进程关闭时清理）。"""
    global _controller
    with _controller_lock:
        controller = _controller
        _controller = None
    if controller is not None:
        controller.stop()


def get_celery_heartbeat_summary() -> CeleryHeartbeatSummary | None:
    """返回当前全局心跳汇总控制器（未初始化时为 None）。"""
    with _controller_lock:
        return _controller


def record_celery_heartbeat_result(ok: bool, reason: str = "") -> None:
    """记录一次 Celery Beat 心跳任务执行结果，首次调用时自动启动汇总线程。"""
    summary = install_celery_heartbeat_summary()
    if ok:
        summary.record_success()
    else:
        summary.record_failure(reason)
