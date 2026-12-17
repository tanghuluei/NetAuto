"""日志配置：应用日志写入文件并按时间/大小轮转。

- 应用日志：logs/app.log，由 RotatingFileHandler / TimedRotatingFileHandler 轮转；
  支持 time（时间）、size（大小）和 time+size（同时）。
- 下发任务日志：logs/tasks/YYYY-MM-DD/task_<id>/target_<id>.log
- 采集运行日志：logs/collectors/YYYY-MM-DD/collector_<id>/run_<id>.log

任务和采集日志按日期目录存放，便于按天清理；数据库只保存日志文件路径。
"""

from __future__ import annotations

import calendar
import logging
import shutil
import threading
import time
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler, TimedRotatingFileHandler
from pathlib import Path

from app.core.config import get_settings
from app.core.timeutil import local_tz, now_local

_APP_HANDLER_FLAG = "_netauto_app_file_handler"
_CONSOLE_FLAG = "_netauto_console_handler"
_LOCK = threading.Lock()
_FORMAT = "%(asctime)s %(levelname)s %(name)s - %(message)s"


def _effective_settings(runtime: bool = False):
    if runtime:
        try:
            from app.services.settings_service import get_runtime_settings

            return get_runtime_settings()
        except Exception:
            pass
    return get_settings()


def _log_root() -> Path:
    root = get_settings().log_path
    root.mkdir(parents=True, exist_ok=True)
    return root


_LOG_ROTATION_MODES = ("time", "size", "time+size")


class _TimeSizeRotatingFileHandler(TimedRotatingFileHandler):
    """TimedRotatingFileHandler 叠加 size 上限：超 max_bytes 时立即滚动。"""

    def __init__(
        self,
        filename,
        max_bytes,
        when="midnight",
        backupCount=0,
        encoding="utf-8",
        utc=False,
        delay=False,
    ):
        super().__init__(
            filename,
            when=when,
            backupCount=backupCount,
            encoding=encoding,
            utc=utc,
            delay=delay,
        )
        self.max_bytes = max_bytes

    def shouldRollover(self, record):
        if self.stream is not None and self.stream.tell() > self.max_bytes:
            return True
        return super().shouldRollover(record)


class _MonthlyRolloverMixin:
    """把下一次轮转时间点固定到下个月 1 日 00:00。"""

    def computeRollover(self, currentTime):  # noqa: N802
        utc = bool(getattr(self, "utc", False))
        now = time.gmtime(currentTime) if utc else time.localtime(currentTime)
        year, month = now.tm_year, now.tm_mon + 1
        if month > 12:
            year, month = year + 1, 1
        fields = (year, month, 1, 0, 0, 0, 0, 0, -1)
        if utc:
            return calendar.timegm(fields)
        return int(time.mktime(fields))


class _MonthlyRotatingFileHandler(_MonthlyRolloverMixin, TimedRotatingFileHandler):
    """按月轮转的文件处理器。"""


class _MonthlyTimeSizeRotatingFileHandler(
    _MonthlyRolloverMixin, _TimeSizeRotatingFileHandler
):
    """按月 + 单文件大小上限轮转的文件处理器。"""


def _resolve_when(raw) -> tuple[str, bool]:
    """把界面上的 weekly/monthly 映射为 handler 参数 (when, 是否按月)。"""
    value = str(raw or "weekly").strip()
    lowered = value.lower()
    if lowered in ("weekly", "week"):
        return "W0", False
    if lowered in ("monthly", "month"):
        return "midnight", True
    upper = value.upper()
    if upper in ("S", "M", "H", "D", "MIDNIGHT"):
        return upper, False
    if len(upper) == 2 and upper[0] == "W" and upper[1].isdigit():
        if 0 <= int(upper[1]) <= 6:
            return upper, False
    return "W0", False


def _build_file_handler(settings) -> logging.Handler:
    log_dir = _log_root()
    log_file = log_dir / "app.log"
    mode = str(getattr(settings, "log_rotation", "time") or "time").lower()
    if mode not in _LOG_ROTATION_MODES:
        mode = "time"
    backup_count = int(getattr(settings, "log_backup_count", 14) or 0)

    if mode == "size":
        max_bytes = int(getattr(settings, "log_max_bytes", 10 * 1024 * 1024) or 0)
        return RotatingFileHandler(
            log_file,
            maxBytes=max(1024, max_bytes),
            backupCount=backup_count,
            encoding="utf-8",
            delay=True,
        )

    max_bytes = None
    if mode == "time+size":
        max_bytes = int(getattr(settings, "log_max_bytes", 10 * 1024 * 1024) or 0)
    when, monthly = _resolve_when(getattr(settings, "log_when", "weekly"))
    if mode == "time+size":
        handler_cls = (
            _MonthlyTimeSizeRotatingFileHandler
            if monthly
            else _TimeSizeRotatingFileHandler
        )
        return handler_cls(
            log_file,
            max_bytes=max(1024, max_bytes),
            when=when,
            backupCount=backup_count,
            encoding="utf-8",
            utc=False,
            delay=True,
        )
    handler_cls = _MonthlyRotatingFileHandler if monthly else TimedRotatingFileHandler
    return handler_cls(
        log_file,
        when=when,
        backupCount=backup_count,
        encoding="utf-8",
        utc=False,
        delay=True,
    )


class _TimezoneFormatter(logging.Formatter):
    """日志时间按系统配置时区输出，避免容器默认 UTC 导致时间偏差。"""

    def formatTime(self, record, datefmt=None):  # noqa: N802
        dt = datetime.fromtimestamp(record.created, local_tz())
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S") + f",{int(record.msecs):03d}"


def setup_logging(runtime: bool = False) -> None:
    """配置控制台和文件日志；runtime=True 时读取数据库中的运行期设置。"""
    settings = _effective_settings(runtime)
    level = logging.DEBUG if settings.debug else logging.INFO
    formatter = _TimezoneFormatter(_FORMAT)

    with _LOCK:
        root = logging.getLogger()
        root.setLevel(level)

        for handler in list(root.handlers):
            if getattr(handler, _APP_HANDLER_FLAG, False):
                root.removeHandler(handler)
                handler.close()

        if not any(getattr(handler, _CONSOLE_FLAG, False) for handler in root.handlers):
            console = logging.StreamHandler()
            console.setFormatter(formatter)
            setattr(console, _CONSOLE_FLAG, True)
            root.addHandler(console)

        file_handler = _build_file_handler(settings)
        file_handler.setFormatter(formatter)
        setattr(file_handler, _APP_HANDLER_FLAG, True)
        root.addHandler(file_handler)


def app_log_path() -> Path:
    return _log_root() / "app.log"


def task_log_relpath(task_id: int, target_id: int) -> str:
    day = now_local().strftime("%Y-%m-%d")
    return f"tasks/{day}/task_{task_id}/target_{target_id}.log"


def collector_log_relpath(collector_id: int, run_id: int) -> str:
    day = now_local().strftime("%Y-%m-%d")
    return f"collectors/{day}/collector_{collector_id}/run_{run_id}.log"


def resolve_log_path(relpath: str) -> Path:
    path = Path(relpath)
    if path.is_absolute():
        return path
    return _log_root() / path


def write_log(relpath: str, text: str, append: bool = True) -> str:
    path = resolve_log_path(relpath)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if append else "w", encoding="utf-8") as handle:
        handle.write(text)
    return relpath


def append_log(relpath: str, text: str) -> str:
    """按行追加带时间戳的执行日志。"""
    stamp = now_local().strftime("%Y-%m-%d %H:%M:%S")
    lines = (text or "").splitlines() or [""]
    payload = "".join(f"[{stamp}] {line}\n" for line in lines)
    return write_log(relpath, payload, append=True)


def append_raw_log(relpath: str, text: str) -> str:
    """追加设备原始输出，不添加时间戳，便于按 ### 命令分段。"""
    return write_log(relpath, text, append=True)


def read_log(relpath: str | None, max_chars: int = 0) -> str:
    if not relpath:
        return ""
    path = resolve_log_path(relpath)
    if not path.exists() or not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars] + "\n...(日志过长，已截断)"
    return text


def _iter_files(base: Path) -> list[Path]:
    if not base.exists():
        return []
    return [path for path in base.rglob("*") if path.is_file()]


def _prune_files(files: list[Path], keep: int) -> int:
    """按修改时间保留最近 keep 个文件，其余删除。"""
    if keep <= 0 or len(files) <= keep:
        return 0
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    files.sort(key=_mtime, reverse=True)
    removed = 0
    for path in files[keep:]:
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _remove_empty_dirs(base: Path) -> None:
    if not base.exists():
        return
    for path in sorted(base.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass


def cleanup_old_logs(runtime: bool = True) -> int:
    """所有类型日志统一按「保留历史日志文件数」清理，返回删除的文件数。"""
    settings = _effective_settings(runtime)
    keep = int(getattr(settings, "log_backup_count", 14) or 0)
    if keep <= 0:
        return 0
    root = _log_root()
    removed = 0
    app_files = [path for path in root.glob("app.log*") if path.is_file()]
    removed += _prune_files(app_files, keep)
    for subdir in ("tasks", "collectors", "system_logs"):
        base = root / subdir
        removed += _prune_files(_iter_files(base), keep)
        _remove_empty_dirs(base)
    return removed
