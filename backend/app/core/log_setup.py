"""日志配置：后端统一运行日志写入文件并按时间/大小轮转。

- 后端运行日志：logs/backend/app.log，由 RotatingFileHandler / TimedRotatingFileHandler 轮转；
  支持 time（时间）、size（大小）和 time+size（同时）；API、独立服务器、Celery、看门狗
  等后端服务均写入该文件（前端 Vite 日志单独写入 logs/frontend/frontend.log）。
- 任务日志统一归档：logs/task/<任务类型>/<YYYY-MM-DD_HH-mm-ss>/<任务目录>/<日志文件>
  - 批量下发：logs/task/batch_deploy/<YYYY-MM-DD_HH-mm-ss>/task_<id>/target_<id>.log
  - 信息采集：logs/task/collector/<YYYY-MM-DD_HH-mm-ss>/collector_<id>/run_<id>.log

任务日志先按任务类型、再按执行时间（精确到秒）分目录存放，便于按类型排查与统一清理；
数据库只保存日志文件相对路径。
"""

from __future__ import annotations

import calendar
import logging
import os
import shutil
import threading
import time
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler, TimedRotatingFileHandler
from pathlib import Path

from app.core.config import get_settings
from app.core.timeutil import format_local, local_tz, now_local

# 后端统一运行日志目录与文件名：logs/backend/app.log
BACKEND_LOG_DIR_NAME = "backend"
APP_LOG_FILENAME = "app.log"
# 环境变量：子进程 stdout 已被看门狗重定向写入 app.log 时置为 1，
# 避免控制台日志处理器与重定向输出重复写入同一文件
STDOUT_CAPTURED_ENV = "NETAUTO_LOG_STDOUT_CAPTURED"
# 需要直接挂载应用文件处理器的 Uvicorn 日志器（uvicorn.error 会向 uvicorn 传播，无需重复挂载）
_UVICORN_FILE_HANDLER_LOGGERS = ("uvicorn", "uvicorn.access")
# 任务日志统一归档根目录名（logs/task/<任务类型>/<时间>/...）
TASK_LOG_ROOT = "task"
# 当前已接入任务日志归档的任务类型目录名
TASK_LOG_TYPE_BATCH_DEPLOY = "batch_deploy"
TASK_LOG_TYPE_COLLECTOR = "collector"
_APP_HANDLER_FLAG = "_netauto_app_file_handler"
_CONSOLE_FLAG = "_netauto_console_handler"
_LOCK = threading.Lock()
# 任务/采集日志文件写入锁：同一进程内多线程追加避免内容交错；
# 截断写（append=False）也在此锁内执行，避免并发写入时互相截断丢失内容
_LOG_FILE_LOCKS: dict[str, threading.Lock] = {}
_LOG_FILE_LOCKS_GUARD = threading.Lock()
_FORMAT = "%(asctime)s %(levelname)s %(name)s - %(message)s"


def _log_file_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _LOG_FILE_LOCKS_GUARD:
        lock = _LOG_FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOG_FILE_LOCKS[key] = lock
        return lock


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


def _app_log_dir() -> Path:
    """返回后端统一日志目录 logs/backend 并确保目录存在。"""
    path = _log_root() / BACKEND_LOG_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _stdout_captured() -> bool:
    """判断当前进程 stdout 是否已被看门狗统一重定向写入 app.log。"""
    return os.environ.get(STDOUT_CAPTURED_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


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
    log_file = _app_log_dir() / APP_LOG_FILENAME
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


def _configure_uvicorn_logging(formatter: logging.Formatter) -> None:
    """统一 Uvicorn 自带日志的输出格式，补上与业务日志一致的本地时间戳。

    Uvicorn 在加载应用前就配置了自己的日志器且 propagate=False，默认格式只有
    "INFO: ..." 没有时间；这里在 setup_logging 时接管其已有 handler 的格式，
    不改变日志级别、输出目标与 /health 访问日志过滤逻辑。
    """
    seen: set[int] = set()
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        for handler in logging.getLogger(name).handlers:
            if id(handler) in seen:
                continue
            seen.add(id(handler))
            handler.setFormatter(formatter)


def _remove_app_file_handlers(loggers: tuple[logging.Logger, ...]) -> None:
    """移除并关闭已挂载的应用文件处理器（root 与 Uvicorn 日志器可能共享同一实例）。"""
    closed: set[int] = set()
    for logger_obj in loggers:
        for handler in list(logger_obj.handlers):
            if not getattr(handler, _APP_HANDLER_FLAG, False):
                continue
            logger_obj.removeHandler(handler)
            if id(handler) not in closed:
                closed.add(id(handler))
                handler.close()


def setup_logging(runtime: bool = False) -> None:
    """配置控制台和文件日志；runtime=True 时读取数据库中的运行期设置。

    看门狗启动子进程时会把其 stdout/stderr 统一重定向到 logs/backend/app.log，
    并通过 NETAUTO_LOG_STDOUT_CAPTURED 标记；此时不再添加控制台处理器，
    也不重复给 Uvicorn 挂文件处理器（其控制台输出已被重定向落盘），避免日志重复。
    非重定向场景（Docker 容器、手动启动）则保留控制台输出，并把文件处理器
    同时挂到 Uvicorn 日志器上，使 Uvicorn 日志也进入 app.log。
    """
    settings = _effective_settings(runtime)
    level = logging.DEBUG if settings.debug else logging.INFO
    formatter = _TimezoneFormatter(_FORMAT)
    stdout_captured = _stdout_captured()
    # Uvicorn 日志器不向 root 传播，需要单独设置 formatter 才能带上时间戳
    _configure_uvicorn_logging(formatter)

    with _LOCK:
        root = logging.getLogger()
        root.setLevel(level)
        managed_loggers = (
            root,
            *(logging.getLogger(name) for name in _UVICORN_FILE_HANDLER_LOGGERS),
        )
        _remove_app_file_handlers(managed_loggers)

        if stdout_captured:
            # stdout 已由看门狗重定向写入 app.log，移除控制台处理器避免同一行重复落盘
            for handler in list(root.handlers):
                if getattr(handler, _CONSOLE_FLAG, False):
                    root.removeHandler(handler)
        elif not any(
            getattr(handler, _CONSOLE_FLAG, False) for handler in root.handlers
        ):
            console = logging.StreamHandler()
            console.setFormatter(formatter)
            setattr(console, _CONSOLE_FLAG, True)
            root.addHandler(console)

        file_handler = _build_file_handler(settings)
        file_handler.setFormatter(formatter)
        setattr(file_handler, _APP_HANDLER_FLAG, True)
        root.addHandler(file_handler)
        if not stdout_captured:
            # Uvicorn 日志器 propagate=False，需直接挂载文件处理器才能写入 app.log
            for name in _UVICORN_FILE_HANDLER_LOGGERS:
                logging.getLogger(name).addHandler(file_handler)


def build_app_file_handler() -> logging.Handler:
    """构造写入 logs/backend/app.log 的轮转文件处理器。

    供看门狗等独立进程复用与业务进程一致的日志文件路径、格式与轮转配置；
    仅读取环境配置（不访问数据库），以便看门狗在未挂载数据目录时也能使用。
    """
    handler = _build_file_handler(_effective_settings(runtime=False))
    handler.setFormatter(_TimezoneFormatter(_FORMAT))
    return handler


def app_log_path() -> Path:
    """返回后端统一运行日志文件路径：logs/backend/app.log。"""
    return _app_log_dir() / APP_LOG_FILENAME


def _task_time_dir(moment: datetime | None = None) -> str:
    """生成任务日志时间目录名（系统时区，精确到秒：YYYY-MM-DD_HH-mm-ss）。"""
    value = moment if moment is not None else now_local()
    return format_local(value, "%Y-%m-%d_%H-%M-%S")


def task_log_relpath(
    task_id: int, target_id: int, started_at: datetime | None = None
) -> str:
    """批量下发单设备任务日志相对路径：task/batch_deploy/<时间>/task_<id>/target_<id>.log。

    started_at 为任务开始时间（UTC 或带时区时间），同一批量下发任务的所有目标设备
    共用同一个时间目录；为空时使用当前本地时间。
    """
    stamp = _task_time_dir(started_at)
    return (
        f"{TASK_LOG_ROOT}/{TASK_LOG_TYPE_BATCH_DEPLOY}/{stamp}"
        f"/task_{task_id}/target_{target_id}.log"
    )


def collector_log_relpath(
    collector_id: int, run_id: int, started_at: datetime | None = None
) -> str:
    """采集运行日志相对路径：task/collector/<时间>/collector_<id>/run_<id>.log。

    started_at 为采集开始时间，为空时使用当前本地时间（精确到秒）。
    """
    stamp = _task_time_dir(started_at)
    return (
        f"{TASK_LOG_ROOT}/{TASK_LOG_TYPE_COLLECTOR}/{stamp}"
        f"/collector_{collector_id}/run_{run_id}.log"
    )


def resolve_log_path(relpath: str) -> Path:
    """把相对日志路径解析到日志根目录内；绝对路径与越界路径一律限制在日志根目录下。"""
    root = _log_root().resolve()
    path = Path(relpath)
    if path.is_absolute():
        resolved = path.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError("日志路径必须位于日志根目录内") from exc
        return resolved
    resolved = (root / path).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("日志路径不能越出日志根目录") from exc
    return resolved


def write_log(relpath: str, text: str, append: bool = True) -> str:
    path = resolve_log_path(relpath)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 同一文件写入串行化，避免并发追加交错与截断覆盖
    with _log_file_lock(path):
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
    """追加设备原始输出（命令与回显），不添加时间戳。"""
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
    now = time.time()
    for path in files[keep:]:
        try:
            # 跳过 1 分钟内仍在写入的活跃日志，避免清理并发任务正在追加的文件
            if now - _mtime(path) < 60:
                continue
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def prune_empty_task_dirs(relpath: str) -> None:
    """删除任务日志文件所在的空目录并逐级向上清理，仅限 logs/task 目录内部。

    任务日志删除后（历史任务清理等场景）调用，保持 task/<任务类型>/<时间>/<任务目录>
    中不再被占用的空目录不残留；非 task 目录下的路径不做处理。
    """
    if not relpath:
        return
    try:
        path = resolve_log_path(relpath)
    except ValueError:
        return
    root = _log_root().resolve()
    task_root = (root / TASK_LOG_ROOT).resolve()
    parent = path.parent
    # 仅处理位于 logs/task/ 之下且不是 task 根目录本身的空目录
    while parent != task_root and task_root in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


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
    # 后端统一运行日志及其轮转文件位于 logs/backend/app.log*
    backend_dir = root / BACKEND_LOG_DIR_NAME
    app_files = [
        path for path in backend_dir.glob(f"{APP_LOG_FILENAME}*") if path.is_file()
    ]
    removed += _prune_files(app_files, keep)
    # 清理空目录前稍微等待，避免与正在创建子目录的写入线程竞争
    should_prune_dirs = (
        time.time() - getattr(cleanup_old_logs, "_last_dir_prune", 0.0) > 300
    )
    # task：统一任务日志归档目录；tasks/collectors 为旧版本遗留目录，仅参与清理避免残留文件永久占用磁盘
    for subdir in (TASK_LOG_ROOT, "tasks", "collectors", "system_logs"):
        base = root / subdir
        removed += _prune_files(_iter_files(base), keep)
        if should_prune_dirs:
            _remove_empty_dirs(base)
    if should_prune_dirs:
        cleanup_old_logs._last_dir_prune = time.time()
    return removed
