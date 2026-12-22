"""日志配置：所有日志文件采用“最新条目在最上方”的写入方式，并支持轮转。

- 后端运行日志：logs/backend.log/<服务名>/<服务名>.log，按 time / size / time+size 轮转；
  每个后端服务（api、file-server、radius-server、celery-worker、celery-beat、watchdog）
  写入各自的服务日志文件，不再写入统一的 app.log；前端 Vite 日志写入
  logs/frontend.log/frontend.log。
- 多进程写入安全：所有日志写入均先获取进程间文件锁，再以“临时文件 + 原子替换”方式
  头插写入，不长期持有目标日志文件句柄，因此 Windows 下多进程轮转不会再因文件被
  其他进程打开而重命名失败；日志按批次刷新（默认 0.5 秒），避免每条日志重写整个文件。
- 轮转策略热同步：API 启动及保存系统设置时把运行期轮转策略原子写入
  logs/.state/.log_rotation_policy.json；各进程的共享写入器在刷新时按文件修改时间
  检测并自动切换策略，watchdog、独立服务、Celery 与前端日志无需重启即可应用最新配置。
- 运行期状态统一收纳：日志轮转策略快照、进程间锁文件统一收进 logs/.state/
  （locks/、.log_rotation_policy.json），服务心跳与看门狗单实例锁也位于该隐藏目录；
  旧版本 logs/.log_rotation_policy.json、logs/.locks/、logs/.heartbeat/、logs/.runtime/
  与 logs/watchdog.lock 在升级后兼容读取并迁移 / 清理。
- 孤儿锁清理：日志清理任务会删除没有对应目标日志文件的进程间锁文件（跳过仍被
  占用或刚创建的锁），避免清理任务日志后 logs/.state/locks/ 中残留无效锁文件。
- 任务日志统一归档：logs/task/<任务类型>/<YYYY-MM-DD_HH-mm-ss>/<任务目录>/<日志文件>
  - 批量下发：logs/task/batch_deploy/<YYYY-MM-DD_HH-mm-ss>/task_<id>/target_<id>.log
  - 信息采集：logs/task/collector/<YYYY-MM-DD_HH-mm-ss>/collector_<id>/run_<id>.log

任务日志先按任务类型、再按执行时间（精确到秒）分目录存放，便于按类型排查与统一清理；
数据库只保存日志文件相对路径。
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from app.core.config import get_settings
from app.core.runtime_status import LEGACY_RUNTIME_STATUS_DIR_NAMES, STATE_DIR_NAME
from app.core.timeutil import format_local, local_tz, now_local

# 后端服务运行日志目录与文件名：logs/backend.log/<服务名>/<服务名>.log
BACKEND_LOG_DIR_NAME = "backend.log"
# 后端服务名称列表，与 watchdog / docker-compose / start_servers.sh 中的服务标识保持一致
BACKEND_LOG_SERVICES = (
    "api",
    "file-server",
    "radius-server",
    "celery-worker",
    "celery-beat",
    "watchdog",
)
DEFAULT_BACKEND_LOG_SERVICE = "api"
# 环境变量：指定当前进程所属后端服务，用于选择 logs/backend.log/<服务名>/<服务名>.log
LOG_SERVICE_ENV = "NETAUTO_LOG_SERVICE"
# 前端运行日志目录与文件名：logs/frontend.log/frontend.log
FRONTEND_LOG_DIR_NAME = "frontend.log"
FRONTEND_LOG_FILENAME = "frontend.log"
NETWORK_LOG_DIR_NAME = "network"
NETWORK_LOG_FILENAME = "deploy.log"
# 跨进程共享的轮转策略快照文件名（位于 logs/.state/，由 API 进程发布）
SHARED_ROTATION_POLICY_FILENAME = ".log_rotation_policy.json"
# logs/.state/ 下跨进程日志写入锁目录名
INTERPROCESS_LOCK_DIR_NAME = "locks"
# 孤儿锁保留宽限期（秒）：刚创建但目标日志尚未落盘的锁不立即删除，避免与并发写入竞争
_ORPHAN_LOCK_GRACE_SECONDS = 300.0
# 环境变量：子进程输出已由看门狗通过管道统一写入对应服务日志时置为 1；
# 此时子进程只把日志写到控制台流（stdout/stderr），不再自行打开服务日志文件，避免多进程持有同一文件句柄
STDOUT_CAPTURED_ENV = "NETAUTO_LOG_STDOUT_CAPTURED"
# 需要直接挂载应用文件处理器的 Uvicorn 日志器（uvicorn.error 会向 uvicorn 传播，无需重复挂载）
_UVICORN_FILE_HANDLER_LOGGERS = ("uvicorn", "uvicorn.access")
# 任务日志统一归档根目录名（logs/task/<任务类型>/<时间>/...）
TASK_LOG_ROOT = "task"
# 当前已接入任务日志归档的任务类型目录名
TASK_LOG_TYPE_BATCH_DEPLOY = "batch_deploy"
TASK_LOG_TYPE_COLLECTOR = "collector"
_SERVICE_HANDLER_FLAG = "_netauto_service_file_handler"
_CONSOLE_FLAG = "_netauto_console_handler"
_LOCK = threading.Lock()
# 日志文件写入锁：同一进程内多线程串行访问，避免内容交错；
# 截断写（append=False）也在此锁内执行，避免并发写入时互相截断丢失内容
_LOG_FILE_LOCKS: dict[str, threading.RLock] = {}
_LOG_FILE_LOCKS_GUARD = threading.Lock()
_FORMAT = "%(asctime)s %(levelname)s %(name)s - %(message)s"
# 最新日志置顶的批量刷新间隔与单批上限：避免每条日志都读写整个文件
_LOG_FLUSH_INTERVAL_SECONDS = 0.5
_LOG_FLUSH_MAX_PENDING_CHARS = 256 * 1024
# 进程间文件锁等待上限（秒）
_INTERPROCESS_LOCK_TIMEOUT_SECONDS = 5.0
# 共享轮转策略文件读取缓存：按 (路径, mtime_ns, size) 判断是否需要重新读取
_POLICY_CACHE_LOCK = threading.Lock()
_POLICY_CACHE_KEY: tuple[str, int, int] | None = None
_POLICY_CACHE_VALUE: _RotationPolicy | None = None


def _log_file_lock(path: Path) -> threading.RLock:
    key = str(path)
    with _LOG_FILE_LOCKS_GUARD:
        lock = _LOG_FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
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


def backend_log_dir() -> Path:
    """返回后端服务日志总目录 logs/backend.log。"""
    return _log_root() / BACKEND_LOG_DIR_NAME


def _normalize_log_service(value: str | None) -> str:
    """规范化服务名；无法识别的服务名返回空字符串，避免创建任意目录。"""
    text = str(value or "").strip().lower()
    return text if text in BACKEND_LOG_SERVICES else ""


def detect_log_service(argv: list[str] | None = None) -> str:
    """判断当前进程所属后端服务。

    优先读取 NETAUTO_LOG_SERVICE（watchdog / Docker Compose / start_servers.sh 注入），
    未设置时按启动参数自动识别独立服务与 Celery Worker/Beat，其余默认按 API 处理。
    """
    configured = _normalize_log_service(os.environ.get(LOG_SERVICE_ENV))
    if configured:
        return configured
    joined = " ".join(str(item).lower() for item in (argv if argv is not None else sys.argv))
    if "app.servers.file_server" in joined:
        return "file-server"
    if "app.servers.radius_server" in joined:
        return "radius-server"
    if "app.watchdog" in joined:
        return "watchdog"
    if "celery" in joined and "beat" in joined:
        return "celery-beat"
    if "celery" in joined and "worker" in joined:
        return "celery-worker"
    return DEFAULT_BACKEND_LOG_SERVICE


def resolve_log_service() -> str:
    """返回当前进程应写入的服务日志名称。"""
    return detect_log_service()


def service_log_dir(service: str) -> Path:
    """返回单个后端服务日志目录 logs/backend.log/<服务名>。"""
    normalized = _normalize_log_service(service)
    if not normalized:
        raise ValueError(f"未知的后端日志服务：{service}")
    return backend_log_dir() / normalized


def service_log_path(service: str | None = None) -> Path:
    """返回单个后端服务日志文件 logs/backend.log/<服务名>/<服务名>.log。

    service 为空时按 NETAUTO_LOG_SERVICE / 启动参数自动识别当前进程所属服务。
    """
    resolved = _normalize_log_service(service) if service else ""
    if not resolved:
        resolved = resolve_log_service()
    return service_log_dir(resolved) / f"{resolved}.log"


def frontend_log_path() -> Path:
    """返回前端日志文件 logs/frontend.log/frontend.log。"""
    return _log_root() / FRONTEND_LOG_DIR_NAME / FRONTEND_LOG_FILENAME


def stdout_captured_to_log() -> bool:
    """判断当前进程输出是否已由看门狗捕获并统一写入对应服务日志。"""
    return os.environ.get(STDOUT_CAPTURED_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


# 兼容旧内部调用名
_stdout_captured = stdout_captured_to_log


_LOG_ROTATION_MODES = ("time", "size", "time+size")


@dataclass(frozen=True)
class _RotationPolicy:
    """日志轮转策略快照。"""

    mode: str
    when: str
    monthly: bool
    max_bytes: int
    backup_count: int


def _resolve_when(raw) -> tuple[str, bool]:
    """把界面上的 daily/weekly/monthly 映射为 handler 参数 (when, 是否按月)。"""
    value = str(raw or "daily").strip()
    lowered = value.lower()
    if lowered in ("daily", "day"):
        # 每天 00:00 轮转（按日期分桶）
        return "midnight", False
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


def _rotation_policy_from_settings(settings) -> _RotationPolicy:
    """从系统/环境配置生成轮转策略。"""
    mode = str(getattr(settings, "log_rotation", "time") or "time").lower()
    if mode not in _LOG_ROTATION_MODES:
        mode = "time"
    backup_count = int(getattr(settings, "log_backup_count", 90) or 0)
    max_bytes = 0
    if mode in ("size", "time+size"):
        max_bytes = int(getattr(settings, "log_max_bytes", 1024 * 1024) or 0)
        max_bytes = max(1024, max_bytes)
    when, monthly = _resolve_when(getattr(settings, "log_when", "daily"))
    return _RotationPolicy(
        mode=mode,
        when=when,
        monthly=monthly,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )


def log_rotation_policy(settings=None) -> _RotationPolicy:
    """返回当前运行日志轮转策略（供看门狗统一日志写入器复用）。"""
    return _rotation_policy_from_settings(
        settings if settings is not None else _effective_settings(runtime=False)
    )


def size_rotation_policy(max_bytes: int, backup_count: int) -> _RotationPolicy:
    """构造仅按大小轮转的策略（供业务日志 deploy.log 等复用统一写入器）。"""
    return _RotationPolicy(
        mode="size",
        when="midnight",
        monthly=False,
        max_bytes=max(1024, int(max_bytes or 0)),
        backup_count=max(0, int(backup_count or 0)),
    )


def log_state_dir() -> Path:
    """返回日志根目录下统一的隐藏运行期状态目录 logs/.state（按需创建）。"""
    path = _log_root() / STATE_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def rotation_policy_file() -> Path:
    """返回跨进程共享的日志轮转策略快照路径：logs/.state/.log_rotation_policy.json。"""
    return _log_root() / STATE_DIR_NAME / SHARED_ROTATION_POLICY_FILENAME


def _legacy_rotation_policy_file() -> Path:
    """返回旧版本位于 logs 根目录的轮转策略快照路径（仅用于兼容读取与迁移）。"""
    return _log_root() / SHARED_ROTATION_POLICY_FILENAME


def _interprocess_lock_dir() -> Path:
    """返回跨进程日志写入锁目录 logs/.state/locks（按需创建）。"""
    path = log_state_dir() / INTERPROCESS_LOCK_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _lock_digest_for_target(target: Path) -> str:
    """计算目标日志绝对路径的锁文件摘要名（与锁文件名一致）。"""
    return hashlib.sha1(
        str(target.resolve(strict=False)).encode("utf-8")
    ).hexdigest()[:20]


def _same_lock_file(handle, lock_path: Path) -> bool:
    """校验已打开的锁句柄是否仍指向路径上的同一个文件（防止锁文件被清理后失效）。"""
    try:
        handle_stat = os.fstat(handle.fileno())
        path_stat = lock_path.stat()
    except OSError:
        return False
    # 文件标识可用时比对设备号与 inode / 文件索引；锁文件被删除或替换后必须重新打开
    if handle_stat.st_ino and path_stat.st_ino:
        if handle_stat.st_ino != path_stat.st_ino:
            return False
    if handle_stat.st_dev and path_stat.st_dev:
        if handle_stat.st_dev != path_stat.st_dev:
            return False
    return True


def _encode_lock_metadata(target: Path) -> bytes:
    """生成锁文件目标元数据：日志目录内的文件记录相对路径，天然兼容 Docker 容器路径。"""
    resolved = target.resolve(strict=False)
    try:
        relative = resolved.relative_to(_log_root().resolve(strict=False))
    except ValueError:
        payload = {"kind": "abs", "path": str(resolved)}
    else:
        payload = {"kind": "logs", "path": relative.as_posix()}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def _decode_lock_metadata(lock_path: Path) -> tuple[str, str] | None:
    """解析锁文件首字节后的目标元数据，兼容旧版绝对路径文本；无法识别时返回 None。

    - 新格式（JSON）：{"kind":"logs","path":"backend.log/api/api.log"} 或 {"kind":"abs","path":"..."}；
    - 旧版（7b115b2 前）：首字节 0 后直接跟目标日志绝对路径文本，按 abs 兼容识别；
    - 仅 1 字节占位 / 损坏内容返回 None，由孤儿锁清理在宽限期后回收。
    """
    try:
        raw = lock_path.read_bytes()
    except OSError:
        return None
    if len(raw) <= 2 or raw[0:1] != b"\x00":
        return None
    try:
        text = raw[1:].decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        # 兼容旧版路径文本锁文件：目标必须为绝对路径，后续仍会校验摘要与文件存在性
        legacy_path = Path(text)
        if legacy_path.is_absolute():
            return ("abs", text)
        return None
    if not isinstance(data, dict):
        return None
    kind = str(data.get("kind") or "")
    path_value = str(data.get("path") or "").strip()
    if kind == "logs":
        if not path_value or path_value.startswith("/") or path_value.startswith("\\"):
            return None
        if "\\" in path_value and path_value[1:2] == ":":
            return None
        return (kind, path_value)
    if kind == "abs" and path_value:
        return (kind, path_value)
    return None


def _try_lock_handle(handle) -> bool:
    """尝试非阻塞获取锁文件首字节锁；已占用返回 False，不等待。"""
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_handle(handle) -> None:
    """释放锁文件首字节锁，忽略已关闭 / 已释放情况。"""
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _open_lock_file_for_cleanup(lock_path: Path):
    """以清理目的打开锁文件并尝试非阻塞加锁；占用中 / 失败返回 None。"""
    try:
        handle = open(lock_path, "a+b")
    except OSError:
        return None
    try:
        if handle.tell() == 0:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
        if not _try_lock_handle(handle):
            handle.close()
            return None
    except OSError:
        try:
            handle.close()
        except OSError:
            pass
        return None
    return handle


def _release_cleanup_handle(handle) -> None:
    """释放清理阶段获取的非阻塞锁句柄。"""
    if handle is None:
        return
    _unlock_handle(handle)
    try:
        handle.close()
    except OSError:
        pass


def _encode_rotation_policy(policy: _RotationPolicy) -> bytes:
    """把轮转策略序列化为 UTF-8 JSON，供各进程共享读取。"""
    payload = {
        "mode": policy.mode,
        "when": policy.when,
        "monthly": policy.monthly,
        "max_bytes": policy.max_bytes,
        "backup_count": policy.backup_count,
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _decode_rotation_policy(raw: bytes) -> _RotationPolicy | None:
    """解析并校验共享策略文件内容，格式异常时返回 None 回退旧策略。"""
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        mode = str(data.get("mode") or "").strip().lower()
        if mode not in _LOG_ROTATION_MODES:
            return None
        monthly = bool(data.get("monthly", False))
        when = str(data.get("when") or "W0").strip() or "W0"
        if monthly:
            when = "midnight"
        backup_count = max(0, int(data.get("backup_count", 0) or 0))
        raw_max = int(data.get("max_bytes", 0) or 0)
        max_bytes = (
            max(1024, raw_max) if mode in ("size", "time+size") else 0
        )
    except (UnicodeDecodeError, ValueError, TypeError):
        return None
    return _RotationPolicy(
        mode=mode,
        when=when,
        monthly=monthly,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )


def publish_rotation_policy(policy: _RotationPolicy) -> None:
    """原子发布轮转策略快照，其他进程在下次刷新日志时自动检测并生效。"""
    global _POLICY_CACHE_KEY, _POLICY_CACHE_VALUE
    _migrate_legacy_runtime_state()
    path = rotation_policy_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _encode_rotation_policy(policy)
    with _log_file_lock(path):
        with _interprocess_file_lock(path):
            _write_bytes_atomic(path, payload)
    # 同一进程内发布后立即失效缓存，无需等待文件 mtime 变化
    with _POLICY_CACHE_LOCK:
        _POLICY_CACHE_KEY = None
        _POLICY_CACHE_VALUE = None


def _migrate_legacy_runtime_state() -> None:
    """把旧版本散落在 logs 根目录的运行期状态迁移到 logs/.state/ 并清理残留。

    兼容滚动升级 / 旧进程仍读取旧路径的场景：
    - 旧 logs/.log_rotation_policy.json 仅在新位置不存在时复制到 logs/.state/，
      随后删除旧文件；读取逻辑同时兼容旧位置，不会因迁移失败丢失策略；
    - 旧 logs/.locks/ 中当前无人占用的锁文件直接清理，仍被旧版本进程持有的锁保留到
      其释放后由下一次清理回收，全部清理完成后删除空目录；
    - 旧 logs/.heartbeat/ 与 logs/.runtime/ 中过期（超过宽限期未更新）的状态文件直接
      清理、空目录删除；最新状态由新版本进程写入 logs/.state/heartbeat/，读取兼容旧路径；
    - 旧 logs/watchdog.lock 仅在可立即非阻塞加锁（证明无旧版本看门狗占用）时删除，
      看门狗启动时也会同时检查旧锁文件，防止旧实例仍在运行时重复启动。
    该函数只在 API/清理任务启动与清理周期中调用，执行失败不影响日志主流程。
    """
    root = _log_root()
    old_policy = root / SHARED_ROTATION_POLICY_FILENAME
    new_policy = rotation_policy_file()
    try:
        if old_policy.is_file() and not new_policy.exists():
            new_policy.parent.mkdir(parents=True, exist_ok=True)
            _write_bytes_atomic(new_policy, old_policy.read_bytes())
        if old_policy.exists():
            old_policy.unlink(missing_ok=True)
    except OSError:
        pass

    # 旧 logs/.locks/：锁文件是有状态的进程间锁，不能简单复制到新目录（新旧进程会持有
    # 不同 inode / 路径的锁而失去互斥），因此逐个尝试非阻塞加锁，只删除当前无人占用的
    # 旧锁文件；仍被旧版本进程持有的旧锁保留到其释放后由下一次清理回收，全部清理完删除目录。
    old_locks = root / ".locks"
    if old_locks.is_dir():
        try:
            for old_lock in old_locks.glob("*.lock"):
                if not old_lock.is_file():
                    continue
                handle = _open_lock_file_for_cleanup(old_lock)
                if handle is None:
                    continue
                deleted = False
                try:
                    old_lock.unlink(missing_ok=True)
                    deleted = True
                except OSError:
                    deleted = False
                _release_cleanup_handle(handle)
                if not deleted:
                    try:
                        old_lock.unlink(missing_ok=True)
                    except OSError:
                        pass
            try:
                old_locks.rmdir()
            except OSError:
                pass
        except OSError:
            pass

    # 旧服务状态目录（.heartbeat/.runtime）：不复制迁移活跃状态文件（避免滚动升级期间
    # 新目录旧快照掩盖旧版本进程持续刷新的心跳），只清理超过宽限期未更新的过期残留，
    # 旧目录清空后删除；新版本进程写入统一落到 .state/heartbeat/，读取兼容旧目录。
    now = time.time()
    for dirname in LEGACY_RUNTIME_STATUS_DIR_NAMES:
        legacy_dir = root / dirname
        if not legacy_dir.is_dir():
            continue
        try:
            for legacy_file in legacy_dir.glob("*.json"):
                if not legacy_file.is_file():
                    continue
                try:
                    if now - legacy_file.stat().st_mtime >= _ORPHAN_LOCK_GRACE_SECONDS:
                        legacy_file.unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                legacy_dir.rmdir()
            except OSError:
                pass
        except OSError:
            pass

    # 旧 logs/watchdog.lock：仅在能够立即非阻塞加锁（证明没有旧版本看门狗占用）时删除，
    # 仍被旧实例占用则保留，由新看门狗启动时拒绝并行运行并提示用户处理。
    old_watchdog_lock = root / "watchdog.lock"
    if old_watchdog_lock.is_file():
        handle = _open_lock_file_for_cleanup(old_watchdog_lock)
        if handle is not None:
            # Windows 必须先关闭句柄才能删除；先释放再删，Windows 删除失败在 finally 中重试
            removed_old_lock = False
            try:
                _unlock_handle(handle)
                try:
                    old_watchdog_lock.unlink(missing_ok=True)
                    removed_old_lock = True
                except OSError:
                    pass
            finally:
                try:
                    handle.close()
                except OSError:
                    pass
            if not removed_old_lock:
                try:
                    old_watchdog_lock.unlink(missing_ok=True)
                except OSError:
                    pass


def publish_rotation_policy_from_settings(settings) -> _RotationPolicy:
    """根据运行期设置生成并发布共享轮转策略（API 启动与保存设置时调用）。"""
    policy = _rotation_policy_from_settings(settings)
    publish_rotation_policy(policy)
    return policy


def load_shared_rotation_policy(
    fallback: _RotationPolicy | None = None,
) -> _RotationPolicy | None:
    """读取共享轮转策略（按 mtime/size 缓存）；优先新位置，兼容旧路径，缺失或损坏时返回 fallback。"""
    global _POLICY_CACHE_KEY, _POLICY_CACHE_VALUE
    candidates = [rotation_policy_file(), _legacy_rotation_policy_file()]
    path = candidates[0]
    for candidate in candidates:
        try:
            stat = candidate.stat()
        except OSError:
            continue
        path = candidate
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        with _POLICY_CACHE_LOCK:
            if key == _POLICY_CACHE_KEY:
                cached = _POLICY_CACHE_VALUE
                return cached if cached is not None else fallback
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        decoded = _decode_rotation_policy(raw)
        with _POLICY_CACHE_LOCK:
            _POLICY_CACHE_KEY = key
            _POLICY_CACHE_VALUE = decoded
        if decoded is not None:
            return decoded
    return fallback


def _rotation_time_bucket(timestamp: float, when: str, monthly: bool):
    """把时间戳映射到轮转周期桶，分桶变化即触发按时间轮转。"""
    moment = datetime.fromtimestamp(timestamp, local_tz())
    if monthly:
        return (moment.year, moment.month)
    value = when.upper()
    if value == "S":
        return moment.replace(microsecond=0)
    if value == "M":
        return moment.replace(second=0, microsecond=0)
    if value == "H":
        return moment.replace(minute=0, second=0, microsecond=0)
    if value in ("D", "MIDNIGHT"):
        return moment.date()
    if len(value) == 2 and value[0] == "W" and value[1].isdigit():
        # W0~W6 分别对应周一~周日，按目标星期几的零点划分周期
        target = int(value[1])
        days_since = (moment.weekday() - target) % 7
        return (moment - timedelta(days=days_since)).date()
    return moment.date()


@contextmanager
def _interprocess_file_lock(target: Path):
    """跨进程日志文件锁：锁文件位于 logs/.state/locks/，Windows 使用 msvcrt，POSIX 使用 flock。

    清理任务可能删除无主的孤儿锁文件：POSIX 下删除已打开的锁文件会让后续进程在
    新文件上加锁而破坏互斥，因此拿到锁后校验句柄仍指向路径上的同一文件，不一致
    则关闭重新打开并重试，直到超时。
    """
    lock_dir = _interprocess_lock_dir()
    digest = _lock_digest_for_target(target)
    lock_path = lock_dir / f"{digest}.lock"
    deadline = time.monotonic() + _INTERPROCESS_LOCK_TIMEOUT_SECONDS
    metadata = _encode_lock_metadata(target)
    while True:
        handle = open(lock_path, "a+b")
        try:
            # 锁文件首字节为固定 1 字节锁占位字节（msvcrt / flock 均只锁首字节）
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            if os.name == "nt":
                import msvcrt

                acquired = False
                while True:
                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"等待日志文件锁超时：{target}")
                        time.sleep(0.01)
                if not acquired:
                    continue
            else:
                import fcntl

                while True:
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"等待日志文件锁超时：{target}")
                        time.sleep(0.01)
            if not _same_lock_file(handle, lock_path):
                # 持有的锁文件已被清理 / 替换，释放后重新打开当前路径上的锁文件
                _unlock_handle(handle)
                handle.close()
                handle = None
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"等待日志文件锁超时：{target}")
                continue
            # 已持有进程间锁后再补写目标日志元数据（位于锁占位字节之后），
            # 供清理任务判断锁是否仍对应真实日志文件（孤儿锁清理）并提供排障信息；
            # 写入失败不影响加锁本身，旧版本仅 1 字节的锁文件也能正常锁定。
            try:
                handle.seek(0, os.SEEK_END)
                if handle.tell() <= 1:
                    handle.write(b"\n" + metadata + b"\n")
                    handle.flush()
            except OSError:
                pass
            try:
                yield
            finally:
                _unlock_handle(handle)
            break
        finally:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass


def _replace_with_retry(
    source: Path, destination: Path, *, retries: int = 25, delay: float = 0.04
) -> None:
    """原子替换文件；Windows 下目标被短暂读取占用时重试，避免轮转直接失败。"""
    last_error: OSError | None = None
    for attempt in range(retries):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            last_error = exc
            if attempt + 1 >= retries:
                raise
            time.sleep(delay)
    if last_error is not None:
        raise last_error


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    """把完整内容写入同目录临时文件后原子替换目标日志，避免读到半截内容。"""
    temp_path = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
    )
    try:
        with temp_path.open("wb") as handle:
            handle.write(data)
        _replace_with_retry(temp_path, path)
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def _backup_path_for(path: Path) -> Path:
    """生成唯一的轮转备份文件名：<源日志名>_<YYYY-MM-DD_HH-MM-SS>.log。

    例如 api.log 轮转后生成 api_2026-12-22_00-15-47.log；同一秒内多次轮转时
    追加 _1、_2 等序号避免覆盖已有备份。
    """
    stamp = now_local().strftime("%Y-%m-%d_%H-%M-%S")
    candidate = path.with_name(f"{path.stem}_{stamp}{path.suffix}")
    index = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}_{stamp}_{index}{path.suffix}")
        index += 1
    return candidate


def _new_backup_pattern(base: Path) -> re.Pattern[str]:
    """匹配新命名格式的轮转备份：<源日志名>_<时间戳>[_序号]<后缀>。"""
    return re.compile(
        rf"^{re.escape(base.stem)}_(\d{{4}}-\d{{2}}-\d{{2}}_\d{{2}}-\d{{2}}-\d{{2}})"
        rf"(?:_(\d+))?{re.escape(base.suffix)}$"
    )


def _log_backup_meta_key(base: Path, item: Path) -> tuple[int, object, int, str]:
    """生成轮转备份的新旧排序键：按文件名内时间戳与同秒序号排序。

    备份文件重命名不会刷新文件修改时间，同一秒内多次轮转的 mtime 可能相同；
    按名称中的时间戳和序号排序可稳定区分新旧，避免清理时误删较新的备份。
    """
    new_match = _new_backup_pattern(base).match(item.name)
    if new_match:
        return (
            1,
            new_match.group(1),
            int(new_match.group(2)) if new_match.group(2) else 0,
            item.name,
        )
    return (0, 0, 0, item.name)


def _sorted_log_backups(base: Path, backups: list[Path]) -> list[Path]:
    """按新旧倒序排列轮转备份（最新的在最前）。"""
    return sorted(
        backups,
        key=lambda item: _log_backup_meta_key(base, item),
        reverse=True,
    )


def _prune_rotation_backups(path: Path, backup_count: int) -> None:
    """轮转后仅保留最近 backup_count 个历史备份文件。"""
    if backup_count <= 0:
        return
    backups = _sorted_log_backups(path, _log_backup_files(path))
    for old in backups[backup_count:]:
        try:
            old.unlink()
        except OSError:
            pass


def _needs_rotation(
    path: Path, policy: _RotationPolicy, incoming_bytes: int, now_ts: float | None = None
) -> bool:
    """判断写入前是否需要轮转：满足时间周期变化或超过大小上限任一条件。"""
    try:
        stat = path.stat()
    except OSError:
        return False
    if not path.is_file() or stat.st_size <= 0:
        return False
    if policy.mode in ("size", "time+size") and policy.max_bytes > 0:
        if stat.st_size + incoming_bytes > policy.max_bytes:
            return True
    if policy.mode in ("time", "time+size"):
        current = time.time() if now_ts is None else now_ts
        return _rotation_time_bucket(
            stat.st_mtime, policy.when, policy.monthly
        ) != _rotation_time_bucket(current, policy.when, policy.monthly)
    return False


def _rotate_if_needed_locked(
    path: Path, policy: _RotationPolicy, incoming_bytes: int
) -> bool:
    """在已持有进程间锁的前提下按策略轮转；失败时跳过并等待下次重试。"""
    if not _needs_rotation(path, policy, incoming_bytes):
        return False
    backup = _backup_path_for(path)
    try:
        _replace_with_retry(path, backup)
    except OSError:
        # 文件被外部程序持续占用时跳过本次轮转，不丢失新日志，下一次刷新再尝试
        return False
    _prune_rotation_backups(path, policy.backup_count)
    return True


def _prepend_text_locked(
    path: Path, text: str, rotation: _RotationPolicy | None
) -> None:
    """在已持有进程间锁的前提下把文本块插到文件最上方。"""
    data = text.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = b""
    if path.exists():
        # 读取失败时直接抛出，避免把旧内容误判为空而覆盖丢失历史日志
        existing = path.read_bytes()
    if rotation is not None and _rotate_if_needed_locked(path, rotation, len(data)):
        existing = b""
    payload = data + existing
    try:
        _write_bytes_atomic(path, payload)
    except OSError:
        # 外部程序长时间占用导致无法原子替换时退回原地覆写，保证日志不丢失
        with path.open("wb") as handle:
            handle.write(payload)


def prepend_file_text(
    path: Path, text: str, *, rotation: _RotationPolicy | None = None
) -> None:
    """把文本块头插到日志文件最上方（块内顺序不变），多进程串行且可按需轮转。"""
    if not text:
        return
    target = Path(path)
    with _log_file_lock(target):
        with _interprocess_file_lock(target):
            _prepend_text_locked(target, text, rotation)


class NewestFirstLogWriter:
    """最新日志在上的批量文件写入器。

    日志先进入内存缓冲，后台线程按固定间隔把一批日志合并为“新→旧”顺序的文本块
    头插到文件顶部；批内每条记录内部的多行内容（如异常堆栈）顺序保持不变。
    """

    def __init__(
        self,
        path: Path,
        *,
        rotation: _RotationPolicy | None = None,
        follow_shared_policy: bool = False,
        flush_interval: float = _LOG_FLUSH_INTERVAL_SECONDS,
        max_pending_chars: int = _LOG_FLUSH_MAX_PENDING_CHARS,
    ) -> None:
        self.path = Path(path)
        # 显式传入/环境默认策略作为共享策略文件缺失或异常时的兜底
        self._base_rotation = rotation
        self._follow_shared_policy = follow_shared_policy
        self._rotation = rotation
        if follow_shared_policy:
            self._current_rotation()
        self._flush_interval = max(0.05, float(flush_interval))
        self._max_pending_chars = max(1024, int(max_pending_chars))
        self._pending: list[str] = []
        self._pending_chars = 0
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._closed = False

    def _current_rotation(self) -> _RotationPolicy | None:
        """返回当前应使用的轮转策略；启用共享策略时每次按文件变更自动刷新。"""
        if self._follow_shared_policy:
            self._rotation = load_shared_rotation_policy(self._base_rotation)
        return self._rotation

    @property
    def rotation(self) -> _RotationPolicy | None:
        return self._current_rotation()

    def set_rotation(self, rotation: _RotationPolicy | None) -> None:
        """更新兜底轮转策略（系统设置变更后由新的 handler 同步过来）。"""
        self._base_rotation = rotation
        if not self._follow_shared_policy:
            self._rotation = rotation
        else:
            self._current_rotation()

    def enable_shared_policy(self, enabled: bool = True) -> None:
        """开启/关闭跟随共享轮转策略文件（所有运行日志写入器默认开启）。"""
        self._follow_shared_policy = bool(enabled)
        if self._follow_shared_policy:
            self._current_rotation()

    def _ensure_thread_locked(self) -> None:
        if self._closed:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        thread = threading.Thread(
            target=self._run,
            name=f"netauto-log-writer-{self.path.name}",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def write(self, text: str) -> None:
        """缓冲一段日志文本；单批超过阈值时立即刷新。"""
        if not text:
            return
        closed = False
        with self._lock:
            if self._closed:
                closed = True
            else:
                self._pending.append(text)
                self._pending_chars += len(text)
            need_flush = self._pending_chars >= self._max_pending_chars
        if closed:
            try:
                prepend_file_text(self.path, text, rotation=self._current_rotation())
            except Exception:
                pass
            return
        with self._state_lock:
            self._ensure_thread_locked()
        if need_flush:
            try:
                self.flush()
            except Exception:
                pass

    def _run(self) -> None:
        while not self._stop_event.wait(self._flush_interval):
            try:
                self.flush()
            except Exception:
                pass

    def flush(self) -> None:
        """把当前缓冲合并为一个“新→旧”文本块，头插写入文件。"""
        with self._flush_lock:
            with self._lock:
                if not self._pending:
                    return
                pending = self._pending
                self._pending = []
                self._pending_chars = 0
            # 缓冲按时间顺序收集（旧→新），头插时需要翻转为新→旧；每条文本内部行序不变；
            # 每次刷新前检查共享策略文件，API 保存设置后无需重启即可自动应用新轮转参数
            text = "".join(reversed(pending))
            rotation = self._current_rotation()
            try:
                prepend_file_text(self.path, text, rotation=rotation)
            except Exception:
                # 写入失败（如外部程序长时间独占文件）时把本批放回缓冲头部，等待下次刷新重试
                with self._lock:
                    if not self._closed:
                        self._pending = pending + self._pending
                        self._pending_chars = sum(len(item) for item in self._pending)
                raise

    def close(self) -> None:
        """停止后台线程并刷新剩余日志（幂等）。"""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
            self._thread = None
            self._stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        try:
            self.flush()
        except Exception:
            pass


class _NewestFirstFileHandler(logging.Handler):
    """logging.Handler 适配器：格式化后的日志交给 NewestFirstLogWriter 头插写入。"""

    def __init__(self, writer: NewestFirstLogWriter) -> None:
        super().__init__()
        self.writer = writer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.writer.write(self.format(record) + "\n")
        except Exception:  # noqa: BLE001 - 日志写入失败不能影响业务
            self.handleError(record)

    def flush(self) -> None:
        try:
            self.writer.flush()
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        try:
            self.writer.flush()
        except Exception:  # noqa: BLE001
            pass
        super().close()


_SHARED_WRITERS: dict[str, NewestFirstLogWriter] = {}
_SHARED_WRITERS_LOCK = threading.Lock()


def get_shared_log_writer(
    path: Path,
    *,
    rotation: _RotationPolicy | None = None,
    follow_shared_policy: bool = False,
) -> NewestFirstLogWriter:
    """获取按路径共享的日志写入器，使同进程内日志与子进程输出共用同一缓冲区。

    follow_shared_policy=True 时写入器会动态跟随 logs/.state/.log_rotation_policy.json，
    使 watchdog、独立服务、Celery 等非 API 进程无需重启即可应用页面保存的轮转设置。
    """
    target = Path(path)
    key = str(target.resolve(strict=False))
    with _SHARED_WRITERS_LOCK:
        writer = _SHARED_WRITERS.get(key)
        if writer is None:
            writer = NewestFirstLogWriter(
                target,
                rotation=rotation,
                follow_shared_policy=follow_shared_policy,
            )
            _SHARED_WRITERS[key] = writer
        else:
            if rotation is not None:
                writer.set_rotation(rotation)
            if follow_shared_policy:
                writer.enable_shared_policy(True)
        return writer


def flush_shared_log_writers() -> None:
    """立即刷新当前进程内所有共享日志写入器的缓冲。"""
    with _SHARED_WRITERS_LOCK:
        writers = list(_SHARED_WRITERS.values())
    for writer in writers:
        try:
            writer.flush()
        except Exception:  # noqa: BLE001
            pass


def close_shared_log_writers() -> None:
    """停止并关闭所有共享写入器（供测试或进程退出时调用）。"""
    with _SHARED_WRITERS_LOCK:
        writers = list(_SHARED_WRITERS.values())
        _SHARED_WRITERS.clear()
    for writer in writers:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


atexit.register(flush_shared_log_writers)


def _build_file_handler(settings, service: str | None = None) -> logging.Handler:
    """构造写入 logs/backend.log/<服务名>/<服务名>.log 的最新日志置顶文件处理器（跟随共享轮转策略）。"""
    log_file = service_log_path(service)
    policy = _rotation_policy_from_settings(settings)
    writer = get_shared_log_writer(
        log_file,
        rotation=policy,
        follow_shared_policy=True,
    )
    return _NewestFirstFileHandler(writer)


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


def _remove_service_file_handlers(loggers: tuple[logging.Logger, ...]) -> None:
    """移除并关闭已挂载的服务文件处理器（root 与 Uvicorn 日志器可能共享同一实例）。"""
    closed: set[int] = set()
    for logger_obj in loggers:
        for handler in list(logger_obj.handlers):
            if not getattr(handler, _SERVICE_HANDLER_FLAG, False):
                continue
            logger_obj.removeHandler(handler)
            if id(handler) not in closed:
                closed.add(id(handler))
                handler.close()


def setup_logging(runtime: bool = False, service: str | None = None) -> None:
    """配置控制台和文件日志；runtime=True 时读取数据库中的运行期设置。

    service 用于显式指定服务名（api / file-server / radius-server / celery-worker /
    celery-beat / watchdog）；为空时按 NETAUTO_LOG_SERVICE 与启动参数自动识别。
    看门狗启动子进程时会通过 NETAUTO_LOG_SERVICE 注入服务名，并把子进程
    stdout/stderr 通过管道统一写入 logs/backend.log/<服务>/<服务>.log，同时通过
    NETAUTO_LOG_STDOUT_CAPTURED 标记；此时子进程只保留控制台日志处理器（输出经管道
    由看门狗唯一的写入器落盘），不再自行打开服务日志文件，避免多进程同时持有同一
    日志文件句柄导致 Windows 轮转重命名失败。
    非重定向场景（Docker 容器、手动启动）则保留控制台输出，并把文件处理器挂到当前
    服务日志文件上，同时挂到 Uvicorn 日志器使 Uvicorn 日志也进入 API 服务日志。
    """
    settings = _effective_settings(runtime)
    if runtime:
        # API 启动/保存设置时把数据库中的最新轮转参数发布到共享策略文件，
        # 供 watchdog、独立服务、Celery、前端等进程动态读取
        try:
            publish_rotation_policy_from_settings(settings)
        except Exception:  # noqa: BLE001 - 策略发布失败不应阻断进程启动
            pass
    level = logging.DEBUG if settings.debug else logging.INFO
    formatter = _TimezoneFormatter(_FORMAT)
    stdout_captured = stdout_captured_to_log()
    # Uvicorn 日志器不向 root 传播，需要单独设置 formatter 才能带上时间戳
    _configure_uvicorn_logging(formatter)

    with _LOCK:
        root = logging.getLogger()
        root.setLevel(level)
        managed_loggers = (
            root,
            *(logging.getLogger(name) for name in _UVICORN_FILE_HANDLER_LOGGERS),
        )
        _remove_service_file_handlers(managed_loggers)

        # 控制台处理器始终保留：看门狗捕获场景下它就是日志进入对应服务日志的通道
        if not any(
            getattr(handler, _CONSOLE_FLAG, False) for handler in root.handlers
        ):
            console = logging.StreamHandler()
            console.setFormatter(formatter)
            setattr(console, _CONSOLE_FLAG, True)
            root.addHandler(console)

        if not stdout_captured:
            file_handler = _build_file_handler(settings, service)
            file_handler.setFormatter(formatter)
            setattr(file_handler, _SERVICE_HANDLER_FLAG, True)
            root.addHandler(file_handler)
            # Uvicorn 日志器 propagate=False，需直接挂载文件处理器才能写入 API 服务日志
            for name in _UVICORN_FILE_HANDLER_LOGGERS:
                logging.getLogger(name).addHandler(file_handler)


def build_log_formatter() -> logging.Formatter:
    """返回与后端统一日志一致的本地时间格式化器，供独立日志器复用。"""
    return _TimezoneFormatter(_FORMAT)


def build_service_file_handler(service: str | None = None) -> logging.Handler:
    """构造写入 logs/backend.log/<服务名>/<服务名>.log 的最新日志置顶文件处理器。

    供看门狗、Celery 汇总日志等独立日志器复用与业务进程一致的服务日志路径、
    格式与轮转配置；不访问数据库，而是通过 logs/.state/.log_rotation_policy.json 跟随
    API 发布的最新轮转策略，因此页面保存设置后无需重启即可生效。处理器通过共享
    写入器批量头插写入，不长期持有文件句柄。
    """
    handler = _build_file_handler(_effective_settings(runtime=False), service)
    handler.setFormatter(build_log_formatter())
    setattr(handler, _SERVICE_HANDLER_FLAG, True)
    return handler


def ensure_service_file_handler(
    logger_obj: logging.Logger,
    service: str | None = None,
    *,
    handler: logging.Handler | None = None,
) -> logging.Handler | None:
    """确保日志器已挂载当前进程的服务文件处理器（幂等）。

    看门狗管道捕获模式下子进程日志经控制台流由看门狗统一落盘，因此直接返回 None；
    Docker 容器或手动启动（未设置捕获标记）时为日志器补挂服务文件处理器，供 Celery
    接管 root 日志器后继续把日志写入当前服务文件。
    """
    if stdout_captured_to_log():
        return None
    for existing in logger_obj.handlers:
        if getattr(existing, _SERVICE_HANDLER_FLAG, False):
            existing.setFormatter(build_log_formatter())
            return existing
    if handler is None:
        handler = build_service_file_handler(service)
    handler.setFormatter(build_log_formatter())
    setattr(handler, _SERVICE_HANDLER_FLAG, True)
    logger_obj.addHandler(handler)
    return handler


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
    """写入任务日志文件。

    append=True 时把新文本块放到文件最上方（最新日志在最前，块内多行顺序不变）；
    append=False 时清空并覆盖文件（任务开始时初始化日志）。
    """
    path = resolve_log_path(relpath)
    path.parent.mkdir(parents=True, exist_ok=True)
    if append:
        # 进程内锁 + 进程间锁 + 原子替换，多进程/多线程写入也不会交错或破坏文件
        prepend_file_text(path, text)
    else:
        with _log_file_lock(path):
            with _interprocess_file_lock(path):
                with path.open("w", encoding="utf-8") as handle:
                    handle.write(text)
    return relpath


def append_log(relpath: str, text: str) -> str:
    """写入一条或多行带时间戳的执行日志（新条目置顶，块内行序保持不变）。"""
    stamp = now_local().strftime("%Y-%m-%d %H:%M:%S")
    lines = (text or "").splitlines() or [""]
    payload = "".join(f"[{stamp}] {line}\n" for line in lines)
    return write_log(relpath, payload, append=True)


def append_raw_log(relpath: str, text: str) -> str:
    """写入设备原始输出块（命令与回显，新块置顶，块内输出顺序保持不变）。"""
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


def _log_backup_files(path: Path) -> list[Path]:
    """返回指定日志文件的历史备份（仅匹配 <源日志名>_<时间戳>[_序号].log）。"""
    try:
        new_pattern = _new_backup_pattern(path)
        return [
            item
            for item in path.parent.glob(f"{path.stem}_*{path.suffix}")
            if item.is_file()
            and item != path
            and not item.name.startswith(".")
            and new_pattern.match(item.name)
        ]
    except OSError:
        return []


def _prune_log_backups(path: Path, keep: int) -> int:
    """清理运行日志历史备份，始终保留活跃日志本身，返回删除的文件数。"""
    if keep <= 0:
        return 0
    backups = _sorted_log_backups(path, _log_backup_files(path))
    if len(backups) <= keep:
        return 0
    removed = 0
    now = time.time()
    for old in backups[keep:]:
        try:
            # 跳过 1 分钟内刚生成的备份，避免与并发轮转竞争
            if now - old.stat().st_mtime < 60:
                continue
            old.unlink()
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


def _lock_target_exists(root: Path, lock_path: Path, metadata: tuple[str, str]) -> bool:
    """判断锁文件元数据指向的日志目标是否仍存在（相对 logs 记录兼容 Docker 容器路径）。"""
    kind, value = metadata
    if kind == "logs":
        candidate = root / value
        try:
            resolved = candidate.resolve(strict=False)
            resolved.relative_to(root.resolve(strict=False))
        except (OSError, ValueError):
            return False
        return candidate.exists()
    if kind == "abs":
        try:
            # 旧格式 / 外部绝对路径锁文件：摘要必须与目标绝对路径一致，目标存在则保留
            target_path = Path(value)
            if not target_path.is_absolute():
                return False
            return (
                lock_path.stem == _lock_digest_for_target(target_path)
                and target_path.exists()
            )
        except (OSError, ValueError):
            return False
    return False


def _cleanup_orphan_lock_files(root: Path) -> int:
    """清理 logs/.state/locks/ 中没有对应日志源的孤儿锁文件，返回删除数量。

    安全约束：
    - 跳过修改时间在宽限期内的锁文件，避免误删并发写入刚创建、目标日志尚未落盘的锁；
    - 尝试非阻塞加锁，仍被进程持有的锁一律跳过；
    - 新格式锁文件校验摘要与内部记录的目标日志路径一致，目标不存在才判定孤儿；
    - 旧格式（仅 1 字节占位、无目标路径）锁文件在超过宽限期且未被占用时视为无效锁清理。
    """
    lock_dir = root / STATE_DIR_NAME / INTERPROCESS_LOCK_DIR_NAME
    if not lock_dir.is_dir():
        return 0
    removed = 0
    now = time.time()
    try:
        lock_files = list(lock_dir.glob("*.lock"))
    except OSError:
        return 0
    for lock_path in lock_files:
        try:
            if not lock_path.is_file():
                continue
            stat = lock_path.stat()
        except OSError:
            continue
        if now - stat.st_mtime < _ORPHAN_LOCK_GRACE_SECONDS:
            continue
        metadata = _decode_lock_metadata(lock_path)
        if metadata is None:
            # 旧格式 / 损坏锁文件：无目标信息，仅清理长期未被占用的残留
            orphan = True
        else:
            orphan = not _lock_target_exists(root, lock_path, metadata)
        if not orphan:
            continue
        handle = _open_lock_file_for_cleanup(lock_path)
        if handle is None:
            continue
        # 持锁状态下先尝试删除（POSIX 可直接删除，避免释放与删除之间被并发写入抢占）；
        # Windows 打开中的文件无法删除，需释放并关闭句柄后再删，删除失败留待下次清理重试
        deleted = False
        try:
            lock_path.unlink()
            deleted = True
        except OSError:
            deleted = False
        if deleted:
            removed += 1
        _release_cleanup_handle(handle)
        if not deleted:
            try:
                lock_path.unlink()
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
    """所有类型日志统一按「保留历史日志文件数」清理，并迁移旧状态、清理孤儿锁，返回删除的文件数。"""
    settings = _effective_settings(runtime)
    keep = int(getattr(settings, "log_backup_count", 90) or 0)
    root = _log_root()
    # 每次清理前先迁移旧版本散落在 logs 根目录的状态文件 / 锁文件，兼容滚动升级
    _migrate_legacy_runtime_state()
    removed = 0
    if keep > 0:
        # 运行日志家族按“保留历史日志文件数”清理历史备份，活跃文件本身不参与删除；
        # 覆盖各后端服务日志、前端 frontend.log、业务日志 network/deploy.log 的轮转备份
        log_families = [
            *(service_log_path(name) for name in BACKEND_LOG_SERVICES),
            frontend_log_path(),
            root / NETWORK_LOG_DIR_NAME / NETWORK_LOG_FILENAME,
        ]
        # 兼容清理历史目录：旧版 logs/backend/app_*.log 与旧版 logs/frontend/frontend_*.log
        # 仍按保留历史文件数清理备份，避免升级后遗留文件永久占用磁盘
        legacy_runtime_logs = (
            root / "backend" / "app.log",
            root / "frontend" / FRONTEND_LOG_FILENAME,
        )
        for base_path in (*log_families, *legacy_runtime_logs):
            removed += _prune_log_backups(base_path, keep)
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
    # 孤儿锁清理放在日志删除之后，使本次清理删除任务日志后产生的锁也能同批回收；
    # 该步骤与历史日志保留数无关，即使“保留历史日志文件数”为 0 也会执行
    removed += _cleanup_orphan_lock_files(root)
    return removed
