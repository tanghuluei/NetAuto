"""NetAuto 本地 API 看门狗。

仅用于本地部署（Docker 部署不使用本模块）：由本地启动脚本拉起，与 API 一起启动；
API 卡死或异常退出后停止前端、RADIUS、FTP/TFTP、Celery Worker / Beat 以及 API 本身，
看门狗随后退出，不自动重启业务，也不触碰数据库和 Redis。

看门狗核心逻辑只依赖 Python 标准库，便于在本地虚拟环境中直接运行；
日志配置优先复用 app.core.log_setup 的轮转设置写入 logs/backend.log/watchdog/watchdog.log，
导入失败时退化为标准库头插处理器写同一文件。

本地模式下看门狗通过管道捕获所有子进程 stdout/stderr，由看门狗进程内的共享写入器
统一按“最新条目在最上方”写入 logs/backend.log/<服务>/<服务>.log 与
logs/frontend.log/frontend.log；子进程通过 NETAUTO_LOG_SERVICE 获得自己的服务名，
不再直接打开日志文件，避免 Windows 下多进程持有同一文件句柄导致轮转重命名失败。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

# app/watchdog.py -> backend -> 项目根目录
BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT_DIR = BACKEND_DIR.parent

# 退出码约定：
# 0：正常停止（用户按 Ctrl+C 或终端关闭）
# 1：本地模式检测到 API 异常并完成业务进程清理
# 2：看门狗自身配置或启动错误
EXIT_OK = 0
EXIT_API_FAILURE = 1
EXIT_WATCHDOG_ERROR = 2


def get_log_dir() -> Path:
    """返回日志目录：优先使用 LOG_DIR，本地默认项目根目录 logs。"""
    configured = os.environ.get("LOG_DIR", "").strip()
    if configured:
        return Path(configured)
    # 与项目根目录脱节时（例如只拷贝了 backend 运行）回退到 backend/logs
    if (ROOT_DIR / "frontend").exists() or (ROOT_DIR / ".venv").exists():
        return ROOT_DIR / "logs"
    return BACKEND_DIR / "logs"


# 后端服务运行日志：logs/backend.log/<服务名>/<服务名>.log（与 app.core.log_setup 保持一致），
# API、独立文件服务器、RADIUS、Celery Worker / Beat 与看门狗各自写入独立文件；
# 前端 Vite 开发服务器日志单独写入 logs/frontend.log/frontend.log。
BACKEND_LOG_DIR_NAME = "backend.log"
BACKEND_LOG_SERVICES = (
    "api",
    "file-server",
    "radius-server",
    "celery-worker",
    "celery-beat",
    "watchdog",
)
FRONTEND_LOG_DIR_NAME = "frontend.log"
FRONTEND_LOG_FILENAME = "frontend.log"


def backend_service_log_path(service: str) -> Path:
    """返回指定后端服务的日志文件：logs/backend.log/<服务名>/<服务名>.log。"""
    normalized = str(service or "").strip().lower()
    if normalized not in BACKEND_LOG_SERVICES:
        raise ValueError(f"未知的后端日志服务：{service}")
    return (
        get_log_dir()
        / BACKEND_LOG_DIR_NAME
        / normalized
        / f"{normalized}.log"
    )


def frontend_log_path() -> Path:
    """返回前端 Vite 开发服务器日志文件：logs/frontend.log/frontend.log。"""
    return get_log_dir() / FRONTEND_LOG_DIR_NAME / FRONTEND_LOG_FILENAME


# ---------------------------------------------------------------------------
# 配置解析
# ---------------------------------------------------------------------------


def _env_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    *,
    allow_zero: bool = False,
) -> float:
    """读取浮点环境变量并校验范围，错误时抛出带变量名的 ValueError。"""
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是数字，当前值：{raw!r}") from exc
    if value < 0 or (value == 0 and not allow_zero):
        relation = "大于等于 0" if allow_zero else "大于 0"
        raise ValueError(f"{name} 必须{relation}，当前值：{raw!r}")
    return value


def _env_int(env: Mapping[str, str], name: str, default: int, *, minimum: int = 1) -> int:
    """读取整数环境变量并校验最小值。"""
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是整数，当前值：{raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} 必须大于等于 {minimum}，当前值：{raw!r}")
    return value


@dataclass(frozen=True)
class WatchdogConfig:
    """看门狗运行参数，均支持通过 WATCHDOG_* 环境变量覆盖。"""

    api_health_url: str
    # 默认每 3 秒探测一次 API /health，兼顾异常发现速度与日志/请求开销
    poll_interval: float = 3.0
    http_timeout: float = 2.0
    failure_threshold: int = 3
    startup_grace: float = 120.0
    stop_timeout: float = 20.0

    @classmethod
    def from_env(
        cls,
        api_health_url: str,
        environ: Mapping[str, str] | None = None,
    ) -> "WatchdogConfig":
        """从环境变量构造配置，非法配置直接抛出 ValueError 由入口输出。"""
        env = os.environ if environ is None else environ
        return cls(
            api_health_url=api_health_url,
            poll_interval=_env_float(env, "WATCHDOG_POLL_INTERVAL", 3.0),
            http_timeout=_env_float(env, "WATCHDOG_HTTP_TIMEOUT", 2.0),
            failure_threshold=_env_int(env, "WATCHDOG_FAILURE_THRESHOLD", 3, minimum=1),
            startup_grace=_env_float(env, "WATCHDOG_STARTUP_GRACE", 120.0),
            stop_timeout=_env_float(env, "WATCHDOG_STOP_TIMEOUT", 20.0),
        )


# ---------------------------------------------------------------------------
# API 健康状态机
# ---------------------------------------------------------------------------


def probe_health(url: str, timeout: float) -> bool:
    """请求 API /health 并校验返回 JSON 的 status 字段。

    显式绕过系统代理，避免 HTTP_PROXY 截获 127.0.0.1 请求。
    任何网络错误、超时、非 200 或非预期 JSON 都视为 API 不健康。
    """
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as response:
            if getattr(response, "status", 200) != 200:
                return False
            raw = response.read(4096)
        payload = json.loads(raw.decode("utf-8"))
        return isinstance(payload, dict) and payload.get("status") == "ok"
    except urllib.error.HTTPError as exc:
        # 关闭 HTTPError 持有的响应，避免连接与临时文件泄漏
        try:
            exc.close()
        except Exception:
            pass
        return False
    except Exception:
        return False


@dataclass(frozen=True)
class GuardDecision:
    """一次健康探测后的状态机决策。"""

    just_became_healthy: bool = False
    failure_reason: str | None = None


class ApiGuard:
    """API 健康判定状态机。

    STARTING：启动宽限期内只等待，不因偶发探测失败触发清理；但 API 进程/容器
    已经退出时立即判定失败。首次健康后进入 MONITORING 并通知调用方启动依赖服务。
    MONITORING：连续失败达到阈值，或进程/容器退出时判定失败；任一次成功都会
    清零连续失败计数。
    """

    PHASE_STARTING = "starting"
    PHASE_MONITORING = "monitoring"

    def __init__(self, config: WatchdogConfig, clock: Callable[[], float] = time.monotonic):
        self._config = config
        self._clock = clock
        self.phase = self.PHASE_STARTING
        self._first_observed_at: float | None = None
        self.consecutive_failures = 0

    def observe(
        self,
        healthy: bool,
        process_exited: bool = False,
        now: float | None = None,
    ) -> GuardDecision:
        """输入一次探测结果并返回是否需要启动依赖服务或触发异常处理。"""
        current = self._clock() if now is None else now
        if self._first_observed_at is None:
            self._first_observed_at = current

        # 进程/容器明确退出时无需等待连续失败阈值，直接按异常处理
        if process_exited:
            return GuardDecision(failure_reason="API 进程/容器已退出")

        if self.phase == self.PHASE_STARTING:
            if healthy:
                self.phase = self.PHASE_MONITORING
                self.consecutive_failures = 0
                return GuardDecision(just_became_healthy=True)
            elapsed = current - self._first_observed_at
            if elapsed >= self._config.startup_grace:
                return GuardDecision(
                    failure_reason=(
                        f"API 在启动宽限期 {self._config.startup_grace:g} 秒内未通过健康检查"
                    )
                )
            return GuardDecision()

        if healthy:
            self.consecutive_failures = 0
            return GuardDecision()

        self.consecutive_failures += 1
        if self.consecutive_failures >= self._config.failure_threshold:
            return GuardDecision(
                failure_reason=(
                    f"API 连续 {self.consecutive_failures} 次健康检查失败"
                    f"（阈值 {self._config.failure_threshold}）"
                )
            )
        return GuardDecision()


# ---------------------------------------------------------------------------
# 日志与信号处理
# ---------------------------------------------------------------------------


def setup_logging(mode: str) -> logging.Logger:
    """配置同时输出到控制台与 logs/backend.log/watchdog/watchdog.log 的看门狗日志器。

    正常情况下复用 app.core.log_setup 的服务日志处理器与统一格式，使看门狗日志与
    其余后端服务一样按系统日志轮转设置写入自己的服务日志；若导入失败（极端环境下
    缺少依赖）则退化为直接头插 watchdog.log，保证看门狗仍可独立运行。
    """
    logger = logging.getLogger(f"netauto.watchdog.{mode}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if logger.handlers:
        return logger
    try:
        from app.core.log_setup import build_service_file_handler

        file_handler = build_service_file_handler("watchdog")
        formatter = file_handler.formatter
    except Exception:  # noqa: BLE001 - 无法加载应用日志配置时使用标准库兜底
        log_path = backend_service_log_path("watchdog")
        formatter = logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s - %(message)s",
            "%Y-%m-%d %H:%M:%S",
        )
        # 兜底处理器同样按“最新条目置顶”写入且不长期持有文件句柄
        file_handler = _FallbackPrependLogHandler(log_path)
        file_handler.setFormatter(formatter)
    # 日志器名称带运行模式（netauto.watchdog.<mode>），便于在 watchdog.log 中区分来源
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    logger.addHandler(file_handler)
    return logger


def install_stop_handlers(stop_event: threading.Event) -> None:
    """把 Ctrl+C / SIGTERM / 关闭终端（SIGHUP）转为停止事件，让主循环完成清理后退出。"""

    def _handle_stop(signum: int, _frame: Any) -> None:
        # 信号处理器中只设置事件，实际清理放在主循环，避免重入
        stop_event.set()

    # POSIX 关闭终端会发送 SIGHUP，若不捕获则看门狗直接退出、新会话中的子进程会遗留；
    # SIGBREAK 仅 Windows 存在，getattr 在缺失的平台返回 None 自动跳过
    for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle_stop)
        except (ValueError, OSError):
            # 非主线程或平台不支持时忽略
            pass


# ---------------------------------------------------------------------------
# 跨平台进程树管理（本地模式）
# ---------------------------------------------------------------------------

if os.name == "nt":
    from ctypes import wintypes

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _JobBasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JobExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobBasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _JobBasicAccountingInformation(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _KERNEL32.CreateJobObjectW.restype = wintypes.HANDLE
    _KERNEL32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _KERNEL32.SetInformationJobObject.restype = wintypes.BOOL
    _KERNEL32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _KERNEL32.AssignProcessToJobObject.restype = wintypes.BOOL
    _KERNEL32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _KERNEL32.QueryInformationJobObject.restype = wintypes.BOOL
    _KERNEL32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _KERNEL32.TerminateJobObject.restype = wintypes.BOOL
    _KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
    _KERNEL32.CloseHandle.restype = wintypes.BOOL

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS = 9
    _JOB_OBJECT_BASIC_ACCOUNTING_INFO_CLASS = 1


class _WindowsJob:
    """Windows 作业对象：把整个子进程树放进作业，看门狗退出或强杀时一并回收。"""

    def __init__(self, handle: int):
        self._handle = handle

    @classmethod
    def create(cls) -> "_WindowsJob | None":
        """创建带 KILL_ON_JOB_CLOSE 的作业对象，失败时返回 None 走 taskkill 兜底。"""
        if os.name != "nt":
            return None
        handle = _KERNEL32.CreateJobObjectW(None, None)
        if not handle:
            return None
        info = _JobExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _KERNEL32.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            _KERNEL32.CloseHandle(handle)
            return None
        return cls(handle)

    def assign(self, process_handle: int) -> bool:
        """把新建子进程加入作业对象。"""
        return bool(_KERNEL32.AssignProcessToJobObject(self._handle, wintypes.HANDLE(process_handle)))

    def active_processes(self) -> int | None:
        """查询作业中仍存活的进程数，失败返回 None。"""
        info = _JobBasicAccountingInformation()
        returned = wintypes.DWORD(0)
        ok = _KERNEL32.QueryInformationJobObject(
            self._handle,
            _JOB_OBJECT_BASIC_ACCOUNTING_INFO_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
            ctypes.byref(returned),
        )
        return int(info.ActiveProcesses) if ok else None

    def terminate(self, exit_code: int = 1) -> None:
        """强制结束作业内全部进程。"""
        _KERNEL32.TerminateJobObject(self._handle, exit_code)

    def close(self) -> None:
        """关闭句柄；KILL_ON_JOB_CLOSE 会顺带清理残余子进程。"""
        if self._handle:
            _KERNEL32.CloseHandle(self._handle)
            self._handle = 0


class _FallbackPrependWriter:
    """log_setup 无法导入时的最小兜底写入器：加锁读取后把新文本头插到文件顶部。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def write(self, text: str) -> None:
        if not text:
            return
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            existing = b""
            try:
                existing = self.path.read_bytes()
            except OSError:
                pass
            self.path.write_bytes(text.encode("utf-8") + existing)

    def flush(self) -> None:
        return


class _FallbackPrependLogHandler(logging.Handler):
    """log_setup 不可用时的兜底日志处理器：直接读取并把新记录写回文件顶部。"""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.writer = _FallbackPrependWriter(path)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.writer.write(self.format(record) + "\n")
        except Exception:  # noqa: BLE001 - 日志失败不影响看门狗运行
            self.handleError(record)


def _log_writer_for(log_path: Path):
    """获取日志共享写入器。

    各后端服务日志与前端 frontend.log 均遵循系统设置中的日志轮转策略，并动态跟随
    API 发布的共享轮转策略文件。
    """
    try:
        from app.core.log_setup import get_shared_log_writer, log_rotation_policy

        policy = log_rotation_policy()
        return get_shared_log_writer(
            log_path,
            rotation=policy,
            follow_shared_policy=True,
        )
    except Exception:  # noqa: BLE001 - 极端环境下退回最小兜底写入器
        return _FallbackPrependWriter(log_path)


# 子进程带时间戳的日志记录起始行（用于把多行异常堆栈合并为同一日志块，避免块内行序被反转）
_PIPE_RECORD_START_RE = re.compile(
    r"^(?:\x1b\[[0-9;]*m)*\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}"
)


def _pump_process_output(stream: Any, writer: Any) -> None:
    """持续读取子进程输出并交给共享日志写入器，子进程不直接打开日志文件。

    带完整时间戳的日志行作为新记录起点，其后的无时间戳续行（如异常堆栈）归入同一
    记录块整体交给写入器，保证块内顺序不变；普通无时间戳输出仍逐行作为独立条目，
    从而保持“最新条目在最上方”。
    """
    pending_record: list[str] = []

    def flush_record() -> None:
        if pending_record:
            writer.write("".join(pending_record))
            pending_record.clear()

    try:
        while True:
            raw = stream.readline()
            if not raw:
                break
            if isinstance(raw, bytes):
                text = raw.decode("utf-8", errors="replace")
            else:
                text = str(raw)
            if not text:
                continue
            if not text.endswith("\n") and not text.endswith("\r"):
                text += "\n"
            if _PIPE_RECORD_START_RE.match(text):
                flush_record()
                pending_record.append(text)
            elif pending_record:
                pending_record.append(text)
            else:
                writer.write(text)
        flush_record()
    except Exception:  # noqa: BLE001 - 管道读取失败不能影响进程托管
        pass
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            writer.flush()
        except Exception:  # noqa: BLE001
            pass


class ManagedProcess:
    """受看门狗托管的单个本地子进程（包含进程树清理能力）。"""

    def __init__(
        self,
        name: str,
        popen: subprocess.Popen[bytes],
        log_writer: Any,
        *,
        pgid: int | None = None,
        job: Any = None,
        log_path: Path | None = None,
    ):
        self.name = name
        self.popen = popen
        self.log_writer = log_writer
        self.reader_thread: threading.Thread | None = None
        self.pgid = pgid
        self.job = job
        self.log_path = log_path
        self._closed = False

    @property
    def pid(self) -> int:
        return int(self.popen.pid)

    def poll(self) -> int | None:
        """返回主进程退出码，None 表示主进程仍在运行。"""
        return self.popen.poll()

    def is_active(self) -> bool:
        """判断进程或其后代是否仍存活，用于等待优雅退出和兜底强杀。"""
        if os.name == "nt":
            if self.job is not None:
                count = self.job.active_processes()
                if count is not None:
                    return count > 0
            return self.popen.poll() is None
        # POSIX：主进程可能已退出但进程组中仍有子进程（如 reloader / npm 启动的 node）
        self.popen.poll()
        if self.pgid is None:
            return self.popen.poll() is None
        try:
            os.killpg(self.pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def request_stop(self) -> None:
        """发送优雅停止信号；POSIX 发给整个进程组，Windows 尝试 CTRL_BREAK。"""
        if not self.is_active():
            return
        if os.name == "nt":
            try:
                os.kill(self.pid, signal.CTRL_BREAK_EVENT)
            except (OSError, ValueError, AttributeError):
                pass
            return
        if self.pgid is None:
            try:
                self.popen.terminate()
            except OSError:
                pass
            return
        try:
            os.killpg(self.pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    def force_kill(self) -> None:
        """超时后强制结束整个进程树。"""
        if os.name == "nt":
            # 先按进程树精准结束，覆盖根进程加入作业对象前极短时间内已派生的后代；
            # 再结束作业对象，覆盖根进程已退出但后代仍在作业内的情况。
            # taskkill 仅按本看门狗托管的根 PID 递归结束，不按 python/node 进程名清理。
            subprocess.run(
                ["taskkill", "/PID", str(self.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if self.job is not None:
                self.job.terminate(1)
            return
        if self.pgid is None:
            try:
                self.popen.kill()
            except OSError:
                pass
            return
        try:
            os.killpg(self.pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def close(self) -> None:
        """回收进程句柄、作业对象并等待输出管道读取结束，可重复调用。"""
        if self._closed:
            return
        self._closed = True
        try:
            self.popen.wait(timeout=5)
        except Exception:
            # 极端情况下进程仍未退出，保留句柄交给操作系统回收，不阻塞看门狗退出
            pass
        try:
            if self.job is not None:
                self.job.close()
        except Exception:
            pass
        reader = self.reader_thread
        if reader is not None and reader is not threading.current_thread():
            try:
                reader.join(timeout=2.0)
            except Exception:
                pass
        try:
            self.log_writer.flush()
        except Exception:
            pass


def stop_managed_processes(
    processes: Sequence[ManagedProcess],
    timeout: float,
    logger: logging.Logger,
    *,
    label: str = "业务进程",
) -> None:
    """先并行广播优雅停止，统一等待超时后强杀仍存活的进程树并关闭句柄。"""
    if not processes:
        return
    active = [proc for proc in processes if proc.is_active()]
    if not active:
        for proc in processes:
            proc.close()
        return

    logger.info("正在停止%s：%s", label, "、".join(proc.name for proc in active))
    for proc in active:
        proc.request_stop()

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(proc.is_active() for proc in active):
            break
        time.sleep(0.1)

    forced = [proc for proc in active if proc.is_active()]
    if forced:
        logger.warning(
            "以下进程在 %.0f 秒内未退出，执行强制结束：%s",
            timeout,
            "、".join(proc.name for proc in forced),
        )
        for proc in forced:
            proc.force_kill()
        # 强杀后再给系统一点回收时间，避免端口尚未释放
        kill_deadline = time.monotonic() + 5.0
        while time.monotonic() < kill_deadline:
            if not any(proc.is_active() for proc in forced):
                break
            time.sleep(0.1)

    for proc in processes:
        proc.close()


class LocalStack:
    """本地业务进程集合：负责启动 API、依赖服务及统一清理。"""

    def __init__(self, logger: logging.Logger):
        self.logger = logger
        self.api: ManagedProcess | None = None
        self.dependents: list[ManagedProcess] = []
        self._dependents_started = False
        self._all_processes: list[ManagedProcess] = []

    def _start(
        self,
        name: str,
        command: Sequence[str],
        cwd: Path,
        log_path: Path,
        *,
        service: str | None = None,
    ) -> ManagedProcess:
        """启动单个子进程并通过管道把 stdout/stderr 交给共享日志写入器。

        后端服务按 service 写入 logs/backend.log/<服务名>/<服务名>.log，前端 Vite 写入
        logs/frontend.log/frontend.log；写文件只由看门狗进程内的共享写入器完成，
        子进程不直接打开日志文件，避免多进程句柄导致轮转重命名失败，
        同时把最新输出头插到日志文件最上方。
        """
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_writer = _log_writer_for(log_path)

        env = os.environ.copy()
        # 让 Python 子进程日志立即刷新并按 UTF-8 输出，避免 Windows 管道乱码
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        if service is not None:
            # 注入服务名并标记输出由看门狗管道统一写入对应服务日志，
            # 子进程只保留控制台流日志，不再自行打开服务日志文件
            env["NETAUTO_LOG_SERVICE"] = service
            env["NETAUTO_LOG_STDOUT_CAPTURED"] = "1"

        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            # 独立进程组让子进程不接收终端的 Ctrl+C，由看门狗统一清理
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            # 新会话同时形成独立进程组，便于按组优雅停止和强杀
            popen_kwargs["start_new_session"] = True

        popen = subprocess.Popen(list(command), **popen_kwargs)

        job = None
        if os.name == "nt":
            job = _WindowsJob.create()
            if job is not None:
                # Popen._handle 是 Windows 进程句柄；加入失败时退回 taskkill /T
                if not job.assign(int(popen._handle)):
                    job.close()
                    job = None

        pgid = None if os.name == "nt" else popen.pid
        proc = ManagedProcess(
            name,
            popen,
            log_writer,
            pgid=pgid,
            job=job,
            log_path=log_path,
        )
        reader = threading.Thread(
            target=_pump_process_output,
            args=(popen.stdout, log_writer),
            name=f"netauto-log-pump-{name}",
            daemon=True,
        )
        proc.reader_thread = reader
        reader.start()
        self._all_processes.append(proc)
        self.logger.info("已启动%s（PID=%s，日志=%s）", name, proc.pid, log_path)
        return proc

    def start_api(self) -> None:
        """按原开发脚本参数启动 API（保留 --reload 热更新）。"""
        host = os.environ.get("BACKEND_HOST", "0.0.0.0")
        port = os.environ.get("BACKEND_PORT", "8000")
        self.api = self._start(
            "API",
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--reload",
                "--reload-dir",
                "app",
                "--host",
                host,
                "--port",
                port,
                "--timeout-graceful-shutdown",
                "5",
                # Uvicorn 日志统一带本地时间戳，--reload 父进程启动日志也带时间
                "--log-config",
                "uvicorn_log_config.json",
            ],
            BACKEND_DIR,
            backend_service_log_path("api"),
            service="api",
        )

    def start_dependents(self) -> None:
        """在 API 第一次健康后启动独立服务器、可选 Celery 进程和前端开发服务器。"""
        if self._dependents_started:
            return
        self._dependents_started = True

        # 后端服务按服务名写入 logs/backend.log/<服务名>/<服务名>.log，
        # 前端 Vite 日志单独写入 logs/frontend.log/frontend.log
        specs: list[tuple[str, Sequence[str], Path, Path, str | None]] = [
            (
                "文件服务器",
                [sys.executable, "-m", "app.servers.file_server"],
                BACKEND_DIR,
                backend_service_log_path("file-server"),
                "file-server",
            ),
            (
                "RADIUS 服务",
                [sys.executable, "-m", "app.servers.radius_server"],
                BACKEND_DIR,
                backend_service_log_path("radius-server"),
                "radius-server",
            ),
        ]
        if os.environ.get("TASK_MODE", "").strip().lower() == "celery":
            specs.extend(
                [
                    (
                        "Celery Worker",
                        [
                            sys.executable,
                            "-m",
                            "celery",
                            "-A",
                            "app.workers.celery_app.celery_app",
                            "worker",
                            "--pool=threads",
                            "--concurrency=4",
                            "-l",
                            "info",
                        ],
                        BACKEND_DIR,
                        backend_service_log_path("celery-worker"),
                        "celery-worker",
                    ),
                    (
                        "Celery Beat",
                        [
                            sys.executable,
                            "-m",
                            "celery",
                            "-A",
                            "app.workers.celery_app.celery_app",
                            "beat",
                            "-l",
                            "info",
                            "--schedule",
                            "data/celerybeat-schedule",
                        ],
                        BACKEND_DIR,
                        backend_service_log_path("celery-beat"),
                        "celery-beat",
                    ),
                ]
            )

        npm = shutil.which("npm.cmd" if os.name == "nt" else "npm") or shutil.which("npm")
        if not npm:
            raise RuntimeError("未找到 npm，无法启动前端开发服务器")
        specs.append(
            ("前端 Vite", [npm, "run", "dev"], ROOT_DIR / "frontend", frontend_log_path(), None)
        )

        for name, command, cwd, log_path, service in specs:
            self.dependents.append(
                self._start(name, command, cwd, log_path, service=service)
            )

    def stop_all(self, timeout: float) -> None:
        """统一清理：先停依赖服务（倒序），最后停止 API。"""
        # 倒序即前端、Beat、Worker、RADIUS、文件服务器优先于 API
        stop_managed_processes(list(reversed(self.dependents)), timeout, self.logger, label="依赖服务")
        if self.api is not None:
            stop_managed_processes([self.api], timeout, self.logger, label="API")
        # 清理可能因启动失败尚未归类到 dependents 的进程
        leftovers = [p for p in self._all_processes if not p._closed and p not in self.dependents and p is not self.api]
        if leftovers:
            stop_managed_processes(leftovers, timeout, self.logger, label="残余进程")
        # 立即把缓冲中的日志刷新到头插文件，确保停止后仍能马上看到最新日志
        try:
            from app.core.log_setup import flush_shared_log_writers

            flush_shared_log_writers()
        except Exception:  # noqa: BLE001
            pass


class SingleInstanceLock:
    """本地看门狗单实例锁：进程退出（包括崩溃）后由操作系统自动释放。"""

    def __init__(self, path: Path):
        self.path = path
        self._handle: Any = None

    def acquire(self) -> None:
        """尝试非阻塞加锁，已有实例时抛出 RuntimeError。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            handle.seek(0)
            if handle.read(1) == b"":
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise RuntimeError(f"已有看门狗实例在运行（锁文件：{self.path}）") from exc
        self._handle = handle

    def release(self) -> None:
        """释放锁并关闭文件句柄；保留锁文件避免删除与新建之间的竞态。"""
        if self._handle is None:
            return
        try:
            self._handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._handle.close()
        finally:
            self._handle = None


# ---------------------------------------------------------------------------
# 本地运行入口
# ---------------------------------------------------------------------------


def _log_local_commands(logger: logging.Logger) -> None:
    """输出本地模式启动摘要，提示日志位置与停止行为。"""
    port = os.environ.get("BACKEND_PORT", "8000")
    vite_port = os.environ.get("VITE_PORT") or os.environ.get("FRONTEND_PORT") or "5173"
    logger.info("本地 API 地址：http://localhost:%s ，前端地址：http://localhost:%s", port, vite_port)
    logger.info(
        "后端服务日志按服务写入 %s/<服务名>/<服务名>.log，前端日志写入 %s",
        get_log_dir() / BACKEND_LOG_DIR_NAME,
        frontend_log_path(),
    )
    logger.info("按 Ctrl+C 正常停止全部服务；API 异常时看门狗会自动清理并退出，不保留")


def run_local(
    config: WatchdogConfig,
    logger: logging.Logger,
    *,
    probe: Callable[[str, float], bool] = probe_health,
) -> int:
    """本地部署模式：异常停机后看门狗退出，不自动重启业务。"""
    lock = SingleInstanceLock(get_log_dir() / "watchdog.lock")
    try:
        lock.acquire()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return EXIT_WATCHDOG_ERROR

    stop_event = threading.Event()
    install_stop_handlers(stop_event)
    stack = LocalStack(logger)
    guard = ApiGuard(config)
    exit_code = EXIT_OK
    _log_local_commands(logger)

    try:
        stack.start_api()
        while not stop_event.is_set():
            now = time.monotonic()
            api_exited = stack.api is None or stack.api.poll() is not None
            healthy = False
            if not api_exited:
                healthy = probe(config.api_health_url, config.http_timeout)
            decision = guard.observe(healthy, api_exited, now)

            if decision.just_became_healthy and not stop_event.is_set():
                logger.info("API 健康检查通过，开始启动依赖服务（独立服务器、Celery、前端）")
                try:
                    stack.start_dependents()
                except Exception as exc:  # noqa: BLE001 - 启动失败也要走统一清理
                    logger.exception("启动依赖服务失败：%s", exc)
                    exit_code = EXIT_WATCHDOG_ERROR
                    break

            if decision.failure_reason:
                logger.error("检测到 API 异常：%s", decision.failure_reason)
                exit_code = EXIT_API_FAILURE
                break

            stop_event.wait(config.poll_interval)

        if stop_event.is_set():
            logger.info("收到停止信号，开始停止本地业务进程")
            exit_code = EXIT_OK
    except Exception as exc:  # noqa: BLE001 - 保证异常退出前清理子进程并释放锁
        logger.exception("本地看门狗运行失败：%s", exc)
        exit_code = EXIT_WATCHDOG_ERROR
    finally:
        try:
            stack.stop_all(config.stop_timeout)
        except Exception:  # noqa: BLE001
            logger.exception("清理本地业务进程时发生错误")
        lock.release()

    if exit_code == EXIT_API_FAILURE:
        logger.error(
            "全部业务进程已停止（数据库和 Redis 不受看门狗管理），看门狗退出且不保留；"
            "请排查后重新运行启动脚本"
        )
    elif exit_code == EXIT_OK:
        logger.info("本地业务进程已全部停止，看门狗退出")
    else:
        logger.error("本地看门狗异常退出（退出码=%d）", exit_code)
    return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口：python -m app.watchdog local（仅支持本地部署模式）。"""
    parser = argparse.ArgumentParser(description="NetAuto 本地 API 看门狗")
    parser.add_argument(
        "mode",
        nargs="?",
        default="local",
        choices=("local",),
        help="运行模式（仅支持 local）",
    )
    args = parser.parse_args(argv)

    port = os.environ.get("BACKEND_PORT", "8000")
    default_url = f"http://127.0.0.1:{port}/health"
    api_health_url = os.environ.get("WATCHDOG_API_URL", "").strip() or default_url

    try:
        config = WatchdogConfig.from_env(api_health_url)
    except ValueError as exc:
        print(f"[watchdog] 配置错误：{exc}", file=sys.stderr)
        return EXIT_WATCHDOG_ERROR

    logger = setup_logging(args.mode)
    logger.info(
        "启动参数：url=%s interval=%gs timeout=%gs threshold=%d startup_grace=%gs stop_timeout=%gs",
        config.api_health_url,
        config.poll_interval,
        config.http_timeout,
        config.failure_threshold,
        config.startup_grace,
        config.stop_timeout,
    )
    return run_local(config, logger)


if __name__ == "__main__":
    raise SystemExit(main())
