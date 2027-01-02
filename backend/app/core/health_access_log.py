"""API 健康检查访问日志汇总。

Docker healthcheck、外部监控或本地看门狗启动就绪探测等会请求 /health，如果按 Uvicorn
默认访问日志逐条输出会占满日志文件。本模块在 uvicorn.access 日志器上挂载过滤器：

- 命中 GET /health（可带查询参数）的访问记录不再逐条输出，只在内存中累计次数、
  状态码以及每次异常的发生时间；
- 后台本地线程每个汇总周期（默认 1 小时）通过 app.health_access 日志器输出一条汇总，
  格式为“[最近 1 小时] 探测 N 次，正常 X 次，异常 Y 次；异常时间：...”；
  无健康检查请求的周期不输出，避免空转刷屏；
- 其他接口的访问日志保持原样，不受影响。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from app.core.timeutil import local_tz

# 默认每小时输出一次汇总
DEFAULT_SUMMARY_INTERVAL_SECONDS = 3600.0
ACCESS_LOGGER_NAME = "uvicorn.access"
REPORT_LOGGER_NAME = "app.health_access"
HEALTH_PATH = "/health"


@dataclass(frozen=True)
class HealthAccessStats:
    """一个汇总周期内的 /health 访问统计快照。"""

    total: int
    ok: int
    errors: int
    status_counts: dict[int, int] = field(default_factory=dict)
    # 每次异常的发生时间与状态码，按发生顺序记录：(本地时间字符串, HTTP 状态码)
    anomalies: list[tuple[str, int]] = field(default_factory=list)


class HealthAccessSummary(logging.Filter):
    """拦截 /health 逐条访问日志，累计后按周期输出汇总。"""

    def __init__(
        self,
        interval_seconds: float = DEFAULT_SUMMARY_INTERVAL_SECONDS,
        *,
        access_logger_name: str = ACCESS_LOGGER_NAME,
        report_logger_name: str = REPORT_LOGGER_NAME,
    ) -> None:
        super().__init__(name="netauto-health-access-summary")
        self.interval_seconds = max(0.001, float(interval_seconds))
        self._access_logger = logging.getLogger(access_logger_name)
        self._report_logger = logging.getLogger(report_logger_name)
        self._lock = threading.Lock()
        self._thread_lock = threading.Lock()
        self._total = 0
        self._ok = 0
        self._errors = 0
        self._status_counts: Counter[int] = Counter()
        self._anomalies: list[tuple[str, int]] = []
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def attach(self) -> None:
        """把过滤器挂到 uvicorn.access 日志器上（重复调用不会重复挂载）。"""
        if self not in self._access_logger.filters:
            self._access_logger.addFilter(self)

    def detach(self) -> None:
        """从 uvicorn.access 日志器移除过滤器，供测试或关闭时清理。"""
        if self in self._access_logger.filters:
            self._access_logger.removeFilter(self)

    def filter(self, record: logging.LogRecord) -> bool:
        """丢弃成功匹配的 GET /health 记录并累计，其余日志放行。"""
        args = record.args
        # Uvicorn HTTP 访问日志参数顺序：client_addr, method, full_path, http_version, status_code
        if not isinstance(args, tuple) or len(args) < 5:
            return True
        method = str(args[1]).upper()
        path = str(args[2]).split("?", 1)[0]
        if method != "GET" or path != HEALTH_PATH:
            return True
        try:
            status = int(args[4])
        except (TypeError, ValueError):
            status = 0
        with self._lock:
            self._total += 1
            self._status_counts[status] += 1
            if status == 200:
                self._ok += 1
            else:
                self._errors += 1
                # 记录每次异常的发生时间（使用日志记录的创建时间按系统时区转换）
                # 异常时间按系统配置时区输出并附带时区偏移
                stamp = datetime.fromtimestamp(
                    record.created, local_tz()
                ).isoformat(sep=" ", timespec="seconds")
                self._anomalies.append((stamp, status))
        # 返回 False 表示该条访问日志不再交给后续处理器输出
        return False

    def start(self) -> None:
        """启动后台守护线程，按周期输出汇总；已运行时不重复创建。"""
        with self._thread_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event = threading.Event()
            thread = threading.Thread(
                target=self._run,
                name="netauto-health-access-summary",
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
        """后台线程主体：每个周期尝试输出一次汇总，异常不影响 API 主流程。"""
        event = self._stop_event
        while not event.wait(self.interval_seconds):
            try:
                self.flush()
            except Exception:  # noqa: BLE001 - 汇总失败不能影响业务请求
                logging.getLogger(__name__).exception("输出 API 健康检查访问汇总失败")

    def flush(self) -> HealthAccessStats | None:
        """取出并清零当前累计，存在健康检查请求时输出一条汇总日志。"""
        with self._lock:
            if self._total == 0:
                return None
            stats = HealthAccessStats(
                total=self._total,
                ok=self._ok,
                errors=self._errors,
                status_counts=dict(self._status_counts),
                anomalies=list(self._anomalies),
            )
            self._total = 0
            self._ok = 0
            self._errors = 0
            self._status_counts.clear()
            self._anomalies.clear()

        message = (
            f"[{self._format_window()}] 探测 {stats.total} 次，正常 {stats.ok} 次，"
            f"异常 {stats.errors} 次"
        )
        # 写清楚每次异常的发生时间及状态码，便于按时间点回溯
        if stats.anomalies:
            detail = "、".join(
                f"{stamp}（HTTP {status}）" if status else f"{stamp}（状态未知）"
                for stamp, status in stats.anomalies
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


_controller_lock = threading.Lock()
_controller: HealthAccessSummary | None = None


def install_health_access_summary(
    interval_seconds: float = DEFAULT_SUMMARY_INTERVAL_SECONDS,
) -> HealthAccessSummary:
    """安装 /health 访问汇总过滤器并启动小时级汇总线程（幂等）。"""
    global _controller
    with _controller_lock:
        if _controller is None:
            _controller = HealthAccessSummary(interval_seconds=interval_seconds)
            _controller.attach()
        _controller.start()
        return _controller


def shutdown_health_access_summary() -> None:
    """停止小时级汇总线程；过滤器保留，进程重启或应用再次启动时可重新拉起线程。"""
    with _controller_lock:
        controller = _controller
    if controller is not None:
        controller.stop()
