"""NetAuto 本地看门狗。

仅用于本地部署（Docker 部署不使用本模块）：由本地启动脚本拉起，先启动 API，
API 健康后启动文件服务器、RADIUS、Celery Worker / Beat（RUNTIME_MODE=celery 时）与前端 Vite。
运行期间逐服务监控业务进程：进程退出或端口 / 健康检查失败时只自动拉起该服务，
不影响其他服务；每个服务使用独立后台恢复线程执行“停止旧进程 → 指数退避 → 拉起”，
主循环不被停止 / 拉起阻塞，探测并发执行。每个服务在 1 小时滑动窗口内最多自动拉起 2 次，
窗口满额时记录告警并等待窗口释放后继续重试（不再永久停止自动拉起）；连续失败或拉起失败
按 3s→10s→30s→1min→2min→5min 退避，稳定运行 10 分钟重置退避层级，稳定运行满 24 小时
清空该服务的窗口拉起计数。
Celery Worker / Beat 额外检查各自主循环写入的本地心跳文件（logs/.state/heartbeat/celery-*.json，
每 5 秒刷新；看门狗每 3 秒检查一次，默认超过 15 秒未刷新记为一次失败，连续失败 2 次判定主循环挂死），
心跳优先按单调时钟 heartbeat_mono 判定，避免系统时间调整与休眠唤醒误判；主循环检测到墙钟
间隔远超探测周期（系统休眠恢复或看门狗被冻结）时为各服务开启恢复宽限，宽限期内不计健康失败
（进程退出仍立即判定）；API lifespan 在关闭阶段写 logs/.state/api.reloading 标记，看门狗在
reload 宽限内不因 uvicorn --reload 热重载窗口误判 API 故障。
心跳读取失败时先间隔 500ms 复查一次，降低 Windows 下临时替换文件导致的误判；
进程仍存活但事件循环 / 调度循环卡死时同样会触发单服务自动拉起。
看门狗单实例锁与全部隐藏运行期状态统一位于 logs/.state/（单实例锁 logs/.state/watchdog.lock）。
系统设置页「重启服务」由 API 原子写入 logs/.state/watchdog.restart 请求文件，看门狗主循环
消费后只重启 API 与前端 Web（后台恢复线程执行，不占自动拉起配额，不影响其他服务）。
数据库和 Redis 不在看门狗监控与拉起范围内。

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
import errno
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import uuid
import urllib.request
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from app.core.runtime_status import (
    INSTANCE_TOKEN_ENV,
    api_reload_in_progress,
    clear_api_reload_marker,
    FRONTEND_LOG_DIR_NAME,
    FRONTEND_LOG_FILENAME,
    frontend_log_path as _runtime_frontend_log_path,
    heartbeat_age_from_status,
    read_service_status,
    resolve_log_dir,
    service_status_path,
    status_matches_process,
    watchdog_lock_path,
    watchdog_pid_path,
    watchdog_restart_path,
    watchdog_stop_path,
)

# app/watchdog.py -> backend -> 项目根目录
BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT_DIR = BACKEND_DIR.parent


def celerybeat_schedule_path() -> Path:
    """返回本地 Celery Beat 调度文件路径，统一落在 DATA_DIR（默认根目录 data/）。

    延迟导入配置模块，保证看门狗停止 / 状态检查等基础命令不依赖后端配置初始化。
    """
    from app.core.config import get_settings

    return get_settings().data_path / "celerybeat-schedule"

# 退出码约定：
# 0：正常停止（用户按 Ctrl+C 或终端关闭，或正常清理后退出）
# 2：看门狗自身配置或运行错误（异常退出）
EXIT_OK = 0
EXIT_WATCHDOG_ERROR = 2

# Windows 进程创建标志：看门狗与每个受托管服务各自运行在独立隐藏控制台中。
# CREATE_NEW_CONSOLE 让进程拥有独立控制台，API 热重载在 Windows 上发出的控制台事件
# 只作用于自身控制台，不会广播到看门狗或其他服务；STARTF_USESHOWWINDOW + SW_HIDE
# 隐藏控制台窗口。相比 CREATE_NO_WINDOW，保留独立控制台句柄是为了让看门狗仍可通过
# 附加控制台的方式向单个服务发送 CTRL_BREAK 做优雅停止。
CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
STARTF_USESHOWWINDOW = getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
SW_HIDE = getattr(subprocess, "SW_HIDE", 0)


def windows_hidden_console_kwargs() -> dict[str, Any]:
    """返回 Windows 子进程“独立隐藏控制台”创建参数；非 Windows 返回空字典。

    Windows 下看门狗自身、API、独立服务器、Celery 与前端都通过该参数启动，
    使各进程控制台彼此隔离；POSIX 平台由 start_new_session 隔离会话与进程组。
    """
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = SW_HIDE
    return {
        "creationflags": CREATE_NEW_CONSOLE,
        "startupinfo": startupinfo,
    }


def _console_break_helper(target_pid: int) -> int:
    """隐藏辅助进程入口：附加到目标 PID 的独立控制台并广播 CTRL_BREAK。

    看门狗与每个服务各自拥有独立控制台，看门狗进程内调用
    GenerateConsoleCtrlEvent 无法跨控制台生效，因此由该辅助进程先分离自身控制台，
    再附加到目标服务控制台广播 CTRL_BREAK。返回 0 表示信号已发出。
    """
    if os.name != "nt":
        return 1
    from ctypes import wintypes

    ctrl_break_event = 1
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def _ignore_ctrl(_ctrl_type: int) -> bool:
        # 辅助进程收到自己广播的 CTRL_BREAK 时返回 TRUE 忽略，避免被默认处理终止；
        # 注意不能使用 SetConsoleCtrlHandler(None, TRUE)，该方式只忽略 CTRL_C
        return True

    ignore_handler = handler_type(_ignore_ctrl)
    kernel32.FreeConsole.argtypes = []
    kernel32.FreeConsole.restype = wintypes.BOOL
    kernel32.AttachConsole.argtypes = [wintypes.DWORD]
    kernel32.AttachConsole.restype = wintypes.BOOL
    kernel32.GenerateConsoleCtrlEvent.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.GenerateConsoleCtrlEvent.restype = wintypes.BOOL
    kernel32.SetConsoleCtrlHandler.argtypes = [handler_type, wintypes.BOOL]
    kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
    kernel32.SetConsoleCtrlHandler(ignore_handler, True)
    kernel32.FreeConsole()
    if not kernel32.AttachConsole(int(target_pid)):
        return 1
    kernel32.SetConsoleCtrlHandler(ignore_handler, True)
    try:
        ok = kernel32.GenerateConsoleCtrlEvent(ctrl_break_event, 0)
        if ok:
            # 保持附加状态短暂等待系统完成控制台事件分发，避免 FreeConsole / 退出竞态
            time.sleep(0.2)
    finally:
        kernel32.FreeConsole()
    return 0 if ok else 1


def _send_windows_console_break(target_pid: int, *, timeout: float = 5.0) -> bool:
    """通过隐藏辅助进程向目标服务独立控制台发送 CTRL_BREAK（Windows 优雅停止）。"""
    if os.name != "nt":
        return False
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.watchdog",
                "_console-break",
                str(int(target_pid)),
            ],
            cwd=str(BACKEND_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def get_log_dir() -> Path:
    """返回日志目录：优先使用 LOG_DIR，本地默认项目根目录 logs。"""
    return resolve_log_dir()


# 后端服务运行日志：logs/backend.log/<服务名>/<服务名>.log（与 app.core.log_setup 保持一致），
# API、独立文件服务器、RADIUS、Celery Worker / Beat 与看门狗各自写入独立文件；
# 前端 Vite 开发服务器日志单独写入 logs/frontend.log/frontend.log（常量与路径拼接复用 runtime_status）。
BACKEND_LOG_DIR_NAME = "backend.log"
BACKEND_LOG_SERVICES = (
    "api",
    "file-server",
    "radius-server",
    "celery-worker",
    "celery-beat",
    "watchdog",
)
# 需要额外检查本地主循环心跳的 Celery 服务标识
CELERY_SERVICE_KEYS: tuple[str, ...] = ("celery-worker", "celery-beat")

# 心跳文件单次读取失败后的复查间隔（秒）：
# Windows 下心跳写端采用“临时文件 + os.replace”，看门狗读取可能短暂撞上文件占用或替换瞬间，
# 先等待 500ms 后复查一次可降低瞬时 I/O 竞争造成的误判。
CELERY_HEARTBEAT_READ_RETRY_DELAY_SECONDS = 0.5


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
    return _runtime_frontend_log_path(get_log_dir())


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


def _env_positive_float_tuple(
    env: Mapping[str, str],
    name: str,
    default: tuple[float, ...],
) -> tuple[float, ...]:
    """读取逗号分隔的正浮点序列环境变量，用于配置重启退避秒数序列。"""
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    values: list[float] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            value = float(item)
        except ValueError as exc:
            raise ValueError(f"{name} 必须是逗号分隔的数字，当前值：{raw!r}") from exc
        if value <= 0:
            raise ValueError(f"{name} 中每个值必须大于 0，当前值：{raw!r}")
        values.append(value)
    if not values:
        raise ValueError(f"{name} 不能为空，当前值：{raw!r}")
    return tuple(values)


@dataclass(frozen=True)
class WatchdogConfig:
    """看门狗运行参数，均支持通过 WATCHDOG_* 环境变量覆盖。"""

    api_health_url: str
    # 默认每 3 秒探测一次 API /health，兼顾异常发现速度与日志/请求开销
    poll_interval: float = 3.0
    http_timeout: float = 2.0
    # 所有服务统一的连续失败阈值：默认连续 2 次健康检查失败才判定异常
    failure_threshold: int = 2
    # Celery Worker / Beat 主循环心跳超时判定：5 秒写一次，3 秒轮询，超过 15 秒未刷新视为一次失败，
    # 连续失败达到 failure_threshold（默认 2 次）才判定挂死
    celery_heartbeat_timeout: float = 15.0
    # 系统休眠 / 待机恢复或看门狗主循环被冻结检测：主循环墙钟间隔达到该阈值判定为恢复，
    # 进入 resume_grace 秒恢复宽限（宽限内暂停健康失败计数，进程退出仍立即处理）
    resume_detect_gap: float = 10.0
    resume_grace: float = 30.0
    # API 热重载宽限：lifespan 关闭阶段写入 logs/.state/api.reloading 后，
    # 看门狗在该时长内把 /health 失败视为热重载窗口而不累计失败
    reload_grace: float = 30.0
    # 启动宽限期：单服务启动后最多等待 20 秒健康检查通过，超时判定启动失败并拉起/报错
    startup_grace: float = 20.0
    stop_timeout: float = 20.0
    # 单服务自动拉起滑动窗口限频：窗口内最多 2 次；满额时等待窗口释放后继续重试，不永久停用
    restart_limit: int = 2
    restart_window: float = 3600.0
    # 连续失败 / 拉起失败指数退避序列与稳定运行后重置退避层级的时长
    restart_backoff_seconds: tuple[float, ...] = (3.0, 10.0, 30.0, 60.0, 120.0, 300.0)
    stable_backoff_reset: float = 600.0
    # 稳定运行多久清空窗口内自动拉起计数
    stable_reset: float = 86400.0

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
            failure_threshold=_env_int(env, "WATCHDOG_FAILURE_THRESHOLD", 2, minimum=1),
            celery_heartbeat_timeout=_env_float(env, "WATCHDOG_CELERY_HEARTBEAT_TIMEOUT", 15.0),
            resume_detect_gap=_env_float(env, "WATCHDOG_RESUME_DETECT_GAP", 10.0),
            resume_grace=_env_float(env, "WATCHDOG_RESUME_GRACE", 30.0, allow_zero=True),
            reload_grace=_env_float(env, "WATCHDOG_RELOAD_GRACE", 30.0, allow_zero=True),
            startup_grace=_env_float(env, "WATCHDOG_STARTUP_GRACE", 20.0),
            stop_timeout=_env_float(env, "WATCHDOG_STOP_TIMEOUT", 20.0),
            restart_limit=_env_int(env, "WATCHDOG_RESTART_LIMIT", 2, minimum=1),
            restart_window=_env_float(env, "WATCHDOG_RESTART_WINDOW", 3600.0),
            restart_backoff_seconds=_env_positive_float_tuple(
                env,
                "WATCHDOG_RESTART_BACKOFF_SECONDS",
                (3.0, 10.0, 30.0, 60.0, 120.0, 300.0),
            ),
            stable_backoff_reset=_env_float(env, "WATCHDOG_STABLE_BACKOFF_RESET", 600.0),
            stable_reset=_env_float(env, "WATCHDOG_STABLE_RESET", 86400.0),
        )


# ---------------------------------------------------------------------------
# 健康探测与状态机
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


def probe_tcp_port(host: str, port: int, timeout: float) -> bool:
    """通过实际 TCP 连接检查端口是否可连接（用于前端 Vite 开发服务器）。"""
    if port <= 0 or port > 65535:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_host_and_family(host: str) -> tuple[str, int]:
    """把服务监听地址转换为本地探活绑定地址与地址族。"""
    value = str(host or "").strip()
    if value in ("", "0.0.0.0", "*"):
        return "0.0.0.0", socket.AF_INET
    if value in ("::", "[::]"):
        return "::", socket.AF_INET6
    if value.lower() == "localhost":
        return "127.0.0.1", socket.AF_INET
    value = value.strip("[]")
    return value, socket.AF_INET6 if ":" in value else socket.AF_INET


def probe_port_listening(host: str, port: int, *, udp: bool = False) -> bool:
    """不向业务端口发起连接或发送数据，通过端口占用判断服务是否已监听。

    先尝试绑定与业务服务相同的地址 / 端口：绑定成功说明端口空闲（未监听）；
    收到 EADDRINUSE 说明已有服务占用（已监听）。TCP 在权限不足时退化为实际连接探测，
    UDP 无法做无副作用连接探测时认为进程存活即端口正常。
    """
    if not isinstance(port, int) or port <= 0 or port > 65535:
        return False
    bind_host, family = _probe_host_and_family(host)
    sock_type = socket.SOCK_DGRAM if udp else socket.SOCK_STREAM
    sock = socket.socket(family, sock_type)
    try:
        sock.bind((bind_host, port))
        return False
    except OSError as exc:
        code = getattr(exc, "winerror", None) or exc.errno
        if code in (errno.EADDRINUSE, 10048):
            return True
        if code in (errno.EACCES, 13, 10013):
            if not udp:
                return probe_tcp_port(bind_host, port, 1.0)
            return True
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _frontend_port() -> int:
    """返回本地 Vite 开发服务器监听端口，与启动脚本保持同一优先级。"""
    raw = os.environ.get("VITE_PORT") or os.environ.get("FRONTEND_PORT") or "5173"
    try:
        return int(str(raw).strip())
    except ValueError:
        return 5173


def probe_file_server_health(
    process_pid: int, instance_token: str | None = None
) -> bool:
    """检查文件服务器运行时状态以及已启用的 FTP/TFTP 监听端口。

    instance_token 为看门狗当前启动实例令牌；提供时按令牌识别状态文件归属，
    兼容 Windows venv 启动器 / 子进程导致实际写入 PID 与托管 PID 不一致。
    """
    status = read_service_status("file-server")
    if not status_matches_process(
        status, expected_pid=process_pid, expected_token=instance_token
    ):
        return False
    host = str(status.get("bind_host") or "0.0.0.0")
    for key, udp in (("ftp", False), ("tftp", True)):
        item = status.get(key)
        if not isinstance(item, dict):
            return False
        if not bool(item.get("enabled")):
            continue
        if not bool(item.get("running")):
            return False
        try:
            port = int(item.get("port") or 0)
        except (TypeError, ValueError):
            return False
        if not probe_port_listening(host, port, udp=udp):
            return False
    return True


def probe_radius_health(
    process_pid: int, instance_token: str | None = None
) -> bool:
    """检查 RADIUS 运行时状态以及认证 / 计费 UDP 监听端口。"""
    status = read_service_status("radius-server")
    if not status_matches_process(
        status, expected_pid=process_pid, expected_token=instance_token
    ):
        return False
    host = str(status.get("bind_host") or "0.0.0.0")
    for key in ("auth_port", "acct_port"):
        try:
            port = int(status.get(key) or 0)
        except (TypeError, ValueError):
            return False
        if not probe_port_listening(host, port, udp=True):
            return False
    return True


def probe_frontend_health(
    process_pid: int,
    instance_token: str | None = None,
    *,
    timeout: float = 1.0,
) -> bool:
    """检查前端 Vite 运行时状态并对其实际监听端口发起本地 TCP 连接探测。

    Vite 启动成功后由配置插件把 node 进程 PID / 实例令牌 / 实际端口原子写入
    logs/.state/heartbeat/frontend.json；按实例令牌校验归属可避免旧进程占用默认端口
    或端口自动顺延造成误判。
    """
    status = read_service_status("frontend")
    if not status_matches_process(
        status, expected_pid=process_pid, expected_token=instance_token
    ):
        return False
    try:
        port = int(status.get("port") or 0)
    except (TypeError, ValueError):
        return False
    if port <= 0 or port > 65535:
        return False
    return probe_tcp_port("localhost", port, timeout)


def celery_loop_heartbeat_status(
    key: str,
    process_pid: int,
    *,
    instance_token: str | None = None,
    timeout: float | None = None,
    now: float | None = None,
    now_mono: float | None = None,
) -> tuple[bool, str]:
    """检查 Celery Worker / Beat 本地主循环心跳，返回 (是否健康, 失败原因)。

    状态文件位于 logs/.state/heartbeat/<服务>.json，由服务主循环每 5 秒刷新；
    文件缺失、实例令牌不匹配或心跳超过阈值未刷新都判定主循环异常。
    心跳年龄优先按单调时钟 heartbeat_mono 计算，避开系统时间调整影响；旧状态文件
    或显式注入墙钟 now 时回退墙钟 heartbeat_at。读取失败（返回 None）时先间隔 500ms
    再读一次，避免 Windows 下写端原子替换瞬间或文件短暂占用造成单次误判；归属校验与
    心跳时长基于同一次读取结果计算，避免二次读文件。
    """
    if key not in CELERY_SERVICE_KEYS:
        raise ValueError(f"不是 Celery 心跳服务：{key}")
    label = SERVICE_LABELS.get(key, key)
    threshold = 15.0 if timeout is None else max(float(timeout), 0.1)
    path = service_status_path(key)
    status = read_service_status(key)
    if not isinstance(status, dict):
        # 单次读取失败：间隔 500ms 复查一次（若读到了合法状态字典但不属于当前实例则不重试）
        time.sleep(CELERY_HEARTBEAT_READ_RETRY_DELAY_SECONDS)
        status = read_service_status(key)
    if not status_matches_process(
        status, expected_pid=process_pid, expected_token=instance_token
    ):
        return (
            False,
            f"{label} 主循环心跳状态文件缺失、损坏或不属于当前托管实例（{path}）",
        )
    age = heartbeat_age_from_status(
        status,
        process_pid,
        expected_token=instance_token,
        now=now,
        now_mono=now_mono,
    )
    if age is None:
        return False, f"{label} 主循环心跳时间无效（{path}）"
    if age > threshold:
        return (
            False,
            f"{label} 主循环心跳超时：已 {age:.1f} 秒未刷新"
            f"（阈值 {threshold:g} 秒，{path}）",
        )
    return True, ""


def probe_celery_loop_heartbeat(
    key: str,
    process_pid: int,
    *,
    instance_token: str | None = None,
    timeout: float = 15.0,
    now: float | None = None,
    now_mono: float | None = None,
) -> bool:
    """Celery Worker / Beat 主循环心跳健康检查布尔封装。"""
    return celery_loop_heartbeat_status(
        key,
        process_pid,
        instance_token=instance_token,
        timeout=timeout,
        now=now,
        now_mono=now_mono,
    )[0]


@dataclass(frozen=True)
class GuardDecision:
    """一次健康探测后的状态机决策。"""

    just_became_healthy: bool = False
    failure_reason: str | None = None


class ApiGuard:
    """通用服务健康判定状态机（名称保留 ApiGuard 以兼容已有调用与测试）。

    STARTING：启动宽限期内只等待，不因偶发探测失败触发清理；但服务进程
    已经退出时立即判定失败。首次健康后进入 MONITORING。
    MONITORING：连续失败达到阈值，或进程退出时判定失败；任一次成功都会
    清零连续失败计数。
    """

    PHASE_STARTING = "starting"
    PHASE_MONITORING = "monitoring"

    def __init__(
        self,
        config: WatchdogConfig,
        clock: Callable[[], float] = time.monotonic,
        *,
        service_name: str = "API",
        failure_threshold: int | None = None,
    ):
        self._config = config
        self._clock = clock
        self._service_name = service_name
        # 默认使用全局连续失败阈值（默认 2 次），仍支持单服务显式覆盖（供特殊场景 / 测试使用）
        self._failure_threshold = max(
            1,
            int(config.failure_threshold if failure_threshold is None else failure_threshold),
        )
        self.phase = self.PHASE_STARTING
        self._first_observed_at: float | None = None
        self.consecutive_failures = 0

    def reset_failures(self) -> None:
        """清零连续失败计数并保留当前阶段。

        用于系统休眠恢复宽限与 API 热重载宽限：避免宽限结束后的首次探测基于宽限前
        残留的失败计数过早触发自动拉起。
        """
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

        # 进程明确退出时无需等待连续失败阈值，直接按异常处理
        if process_exited:
            return GuardDecision(failure_reason=f"{self._service_name} 进程已退出")

        if self.phase == self.PHASE_STARTING:
            if healthy:
                self.phase = self.PHASE_MONITORING
                self.consecutive_failures = 0
                return GuardDecision(just_became_healthy=True)
            elapsed = current - self._first_observed_at
            if elapsed >= self._config.startup_grace:
                return GuardDecision(
                    failure_reason=(
                        f"{self._service_name} 在启动宽限期 {self._config.startup_grace:g} 秒内未通过健康检查"
                    )
                )
            return GuardDecision()

        if healthy:
            self.consecutive_failures = 0
            return GuardDecision()

        self.consecutive_failures += 1
        if self.consecutive_failures >= self._failure_threshold:
            return GuardDecision(
                failure_reason=(
                    f"{self._service_name} 连续 {self.consecutive_failures} 次健康检查失败"
                    f"（阈值 {self._failure_threshold}）"
                )
            )
        return GuardDecision()


class RestartBudget:
    """单个服务的自动拉起限频与指数退避状态。

    - 按服务独立统计，任意滑动窗口（默认 1 小时）内最多自动拉起 N 次（默认 2 次）；
    - 窗口内达到上限时返回不允许，但不再永久停用，调用方按 window_retry_delay() 等待
      窗口释放后继续重试；
    - 每次确认失败或拉起失败推进退避层级，按 backoff_seconds 序列等待后再尝试，
      稳定运行达到 stable_backoff_reset（默认 10 分钟）后清零退避层级；
    - 稳定运行达到 stable_reset（默认 24 小时）后清空窗口内自动拉起计数。
    """

    def __init__(
        self,
        limit: int,
        window: float,
        stable_reset: float,
        *,
        backoff_seconds: Sequence[float] = (3.0, 10.0, 30.0, 60.0, 120.0, 300.0),
        stable_backoff_reset: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = max(1, int(limit))
        self.window = max(float(window), 0.0)
        self.stable_reset = max(float(stable_reset), 0.0)
        self.backoff_seconds = tuple(max(float(v), 0.0) for v in backoff_seconds) or (0.0,)
        self.stable_backoff_reset = max(float(stable_backoff_reset), 0.0)
        self._clock = clock
        self._restarts: deque[float] = deque()
        self._backoff_level = 0
        self.stable_since: float | None = None

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        while self._restarts and self._restarts[0] <= cutoff:
            self._restarts.popleft()

    @property
    def restart_count(self) -> int:
        return len(self._restarts)

    @property
    def backoff_level(self) -> int:
        return self._backoff_level

    def peek_restart(self, now: float | None = None) -> tuple[bool, int]:
        """只检查窗口额度（不占用），返回 (当前是否允许拉起, 窗口内已记录次数)。"""
        current = self._clock() if now is None else now
        self._prune(current)
        return len(self._restarts) < self.limit, len(self._restarts)

    def record_restart(self, now: float | None = None) -> int:
        """记录一次已实际执行的自动拉起，返回记录后的窗口内次数。"""
        current = self._clock() if now is None else now
        self._prune(current)
        self._restarts.append(current)
        self.stable_since = None
        return len(self._restarts)

    def request_restart(self, now: float | None = None) -> tuple[bool, int]:
        """原子尝试占用一次自动拉起额度，返回 (是否允许, 当前窗口已使用次数)。

        窗口内次数达到上限时返回 (False, limit)；窗口推进后额度会自动释放。
        """
        allowed, _ = self.peek_restart(now)
        if not allowed:
            return False, self.limit
        return True, self.record_restart(now)

    def window_retry_delay(self, now: float | None = None) -> float:
        """返回窗口内额度已满时距离最早一次拉起滑出窗口的等待秒数（未满返回 0）。"""
        current = self._clock() if now is None else now
        self._prune(current)
        if len(self._restarts) < self.limit or self.window <= 0:
            return 0.0
        return max(0.0, self._restarts[0] + self.window - current)

    def register_failure(self) -> float:
        """记录一次确认失败或拉起失败，推进退避层级并返回本次应等待的退避秒数。"""
        self.stable_since = None
        index = min(self._backoff_level, len(self.backoff_seconds) - 1)
        delay = self.backoff_seconds[index]
        self._backoff_level += 1
        return delay

    def current_backoff_delay(self) -> float:
        """返回当前退避层级对应的等待秒数（尚未失败时为 0）。"""
        if self._backoff_level <= 0:
            return 0.0
        index = min(self._backoff_level - 1, len(self.backoff_seconds) - 1)
        return self.backoff_seconds[index]

    def note_healthy(self, now: float | None = None) -> bool:
        """记录服务健康；稳定达到重置时长时重置退避层级 / 清空窗口计数并返回 True。"""
        current = self._clock() if now is None else now
        if self.stable_since is None:
            self.stable_since = current
            return False
        elapsed = current - self.stable_since
        reset = False
        if self._backoff_level > 0 and elapsed >= self.stable_backoff_reset:
            self._backoff_level = 0
            reset = True
        if self._restarts and elapsed >= self.stable_reset:
            self._restarts.clear()
            reset = True
        if reset:
            self.stable_since = current
        return reset

    def note_unhealthy(self) -> None:
        """确认异常时中断稳定运行计时，重新健康后需重新累计。"""
        self.stable_since = None


# ---------------------------------------------------------------------------
# 日志与信号处理
# ---------------------------------------------------------------------------


def setup_logging(mode: str) -> logging.Logger:
    """配置同时输出到控制台与 logs/backend.log/watchdog/watchdog.log 的看门狗日志器。

    正常情况下复用 app.core.log_setup 的服务日志处理器与统一格式，使看门狗日志与
    其余后端服务一样固定每天 00:00 按天轮转并共享保留日志天数策略；若导入失败（极端环境下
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
    except Exception:  # noqa: BLE001 - 无法加载服务日志配置时使用标准库兜底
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

    各后端服务日志与前端 frontend.log 均固定每天 00:00 按天轮转，并动态跟随
    API 发布的共享保留天数策略文件。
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
        instance_token: str = "",
    ):
        self.name = name
        self.popen = popen
        self.log_writer = log_writer
        self.reader_thread: threading.Thread | None = None
        self.pgid = pgid
        self.job = job
        self.log_path = log_path
        # 本次启动实例令牌：写入子进程环境，用于状态文件 / 心跳归属校验
        self.instance_token = instance_token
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
        """发送优雅停止信号；POSIX 发给整个进程组，Windows 附加目标控制台发送 CTRL_BREAK。"""
        if not self.is_active():
            return
        if os.name == "nt":
            # 每个服务使用独立隐藏控制台，通过辅助进程附加到目标控制台发送 CTRL_BREAK；
            # 失败时极少数场景退化为同控制台进程组信号，最终仍由超时后的强制结束兜底
            if _send_windows_console_break(self.pid):
                return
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
    # 已关闭句柄的进程不再重复停止：第二次兜底清理只处理恢复线程新拉起或尚未关闭的进程
    active = [
        proc
        for proc in processes
        if not getattr(proc, "_closed", False) and proc.is_active()
    ]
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


SERVICE_LABELS: dict[str, str] = {
    "api": "API",
    "file-server": "文件服务器",
    "radius-server": "RADIUS 服务",
    "celery-worker": "Celery Worker",
    "celery-beat": "Celery Beat",
    "frontend": "前端 Vite",
}


def configured_runtime_mode(environ: dict[str, str] | os._Environ[str] | None = None) -> str:
    """读取运行模式（RUNTIME_MODE），未配置时兼容旧环境变量 TASK_MODE。"""
    env = os.environ if environ is None else environ
    raw = env.get("RUNTIME_MODE") or env.get("TASK_MODE") or ""
    return raw.strip().lower()


def available_service_keys() -> tuple[str, ...]:
    """返回当前本地部署实际启用的业务服务标识（不含数据库和 Redis）。"""
    keys = ["api", "file-server", "radius-server"]
    if configured_runtime_mode() == "celery":
        keys.extend(["celery-worker", "celery-beat"])
    keys.append("frontend")
    return tuple(keys)


class LocalStack:
    """本地业务进程集合：负责按服务启动 / 单独重启进程及统一清理。"""

    def __init__(self, logger: logging.Logger):
        self.logger = logger
        self.api: ManagedProcess | None = None
        self.dependents: list[ManagedProcess] = []
        self.processes: dict[str, ManagedProcess] = {}
        self._all_processes: list[ManagedProcess] = []
        # 已从托管集合分离、正在由后台恢复线程停止的旧进程；停止全部服务时避免并发重复清理
        self._detached: list[ManagedProcess] = []
        # 各服务后台恢复线程会并发启动 / 分离进程，状态容器修改统一加锁避免丢失更新
        self._lock = threading.RLock()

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
        # 每次启动生成独立实例令牌：即便 venv 启动器 / Celery spawn 子进程实际 PID 与
        # 看门狗托管 PID 不同，也能区分状态文件属于本次启动还是旧进程遗留
        instance_token = uuid.uuid4().hex

        env = os.environ.copy()
        env[INSTANCE_TOKEN_ENV] = instance_token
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
            # 每个服务使用独立隐藏控制台：API 热重载的控制台事件不会广播到看门狗或
            # 其他服务；停止时由看门狗通过辅助进程附加到服务自己的控制台发送 CTRL_BREAK
            popen_kwargs.update(windows_hidden_console_kwargs())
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
            instance_token=instance_token,
        )
        reader = threading.Thread(
            target=_pump_process_output,
            args=(popen.stdout, log_writer),
            name=f"netauto-log-pump-{name}",
            daemon=True,
        )
        proc.reader_thread = reader
        reader.start()
        with self._lock:
            self._all_processes.append(proc)
        self.logger.info("已启动%s（PID=%s，日志=%s）", name, proc.pid, log_path)
        return proc

    def start_service(self, key: str) -> ManagedProcess:
        """启动指定业务服务并登记到进程集合，供首次启动与异常后单独重新拉起复用。"""
        label = SERVICE_LABELS.get(key)
        if label is None:
            raise ValueError(f"未知的本地服务：{key}")

        if key == "api":
            host = os.environ.get("BACKEND_HOST", "0.0.0.0")
            port = os.environ.get("BACKEND_PORT", "8000")
            proc = self._start(
                label,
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
                    # 与看门狗 reload 宽限配合：缩短 SSE 长连接等待，避免热重载停服窗口过长
                    "--timeout-graceful-shutdown",
                    "2",
                    # Uvicorn 应用日志由 app.core.log_setup 在应用导入时统一配置为本地时间戳格式，
                    # 不再依赖额外的 --log-config 文件，避免相对路径缺失导致 API 启动失败
                ],
                BACKEND_DIR,
                backend_service_log_path("api"),
                service="api",
            )
        elif key == "file-server":
            proc = self._start(
                label,
                [sys.executable, "-m", "app.servers.file_server"],
                BACKEND_DIR,
                backend_service_log_path("file-server"),
                service="file-server",
            )
        elif key == "radius-server":
            proc = self._start(
                label,
                [sys.executable, "-m", "app.servers.radius_server"],
                BACKEND_DIR,
                backend_service_log_path("radius-server"),
                service="radius-server",
            )
        elif key == "celery-worker":
            proc = self._start(
                label,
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
                service="celery-worker",
            )
        elif key == "celery-beat":
            proc = self._start(
                label,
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
                    # 调度文件统一落在 DATA_DIR（默认项目根目录 data/），与数据库及运行数据保持一致
                    str(celerybeat_schedule_path()),
                ],
                BACKEND_DIR,
                backend_service_log_path("celery-beat"),
                service="celery-beat",
            )
        else:
            npm = shutil.which("npm.cmd" if os.name == "nt" else "npm") or shutil.which("npm")
            if not npm:
                raise RuntimeError("未找到 npm，无法启动前端开发服务器")
            proc = self._start(
                label,
                [npm, "run", "dev"],
                ROOT_DIR / "frontend",
                frontend_log_path(),
                service=None,
            )

        with self._lock:
            self.processes[key] = proc
            if key == "api":
                self.api = proc
            else:
                self.dependents.append(proc)
        return proc

    def detach_service(self, key: str) -> ManagedProcess | None:
        """从托管集合中移除指定服务（停止与重启前调用），保留已关闭进程记录。

        分离出的进程记入 _detached，由后台恢复线程负责停止，避免统一停止时并发清理同一进程。
        """
        with self._lock:
            proc = self.processes.pop(key, None)
            if key == "api":
                if self.api is proc:
                    self.api = None
            elif proc is not None:
                self.dependents = [item for item in self.dependents if item is not proc]
            if proc is not None and proc not in self._detached:
                self._detached.append(proc)
        return proc

    def start_api(self) -> ManagedProcess:
        """按原开发脚本参数启动 API（保留 --reload 热更新）。"""
        return self.start_service("api")

    def start_dependents(self) -> None:
        """在 API 第一次健康后启动独立服务器、可选 Celery 进程和前端开发服务器。"""
        for key in available_service_keys():
            if key != "api":
                self.start_service(key)

    def stop_all(self, timeout: float, *, include_detached: bool = True) -> None:
        """统一清理：先停依赖服务（倒序），最后停止 API。

        include_detached=False 时暂不处理已分离给后台恢复线程的旧进程，避免并发清理竞争；
        调用方在恢复线程结束后应以 include_detached=True 再兜底清理一次。
        """
        with self._lock:
            dependents = list(reversed(self.dependents))
            api = self.api
            all_processes = list(self._all_processes)
            detached = list(self._detached)
        # 倒序即前端、Beat、Worker、RADIUS、文件服务器优先于 API
        stop_managed_processes(dependents, timeout, self.logger, label="依赖服务")
        if api is not None:
            stop_managed_processes([api], timeout, self.logger, label="API")
        # 清理可能因启动失败尚未归类到 dependents 的进程
        leftovers = [
            p
            for p in all_processes
            if not p._closed
            and p not in dependents
            and p not in self.dependents
            and p is not api
            and (include_detached or p not in detached)
        ]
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


def _process_creation_time(pid: int) -> int | str | None:
    """返回进程创建时间标识，用于避免 PID 复用后误把其他进程当作看门狗。

    Windows 使用 GetProcessTimes 的 FILETIME（100ns 整数）；Linux 读取 /proc/<pid>/stat
    的 starttime 字段；其他 POSIX 退化到 ps -o lstart= 文本。无法获取时返回 None。
    """
    if pid <= 0:
        return None
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        get_process_times = kernel32.GetProcessTimes
        get_process_times.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        get_process_times.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        # PROCESS_QUERY_LIMITED_INFORMATION 足以读取 GetProcessTimes
        handle = open_process(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_time = wintypes.FILETIME()
            kernel_time = wintypes.FILETIME()
            user_time = wintypes.FILETIME()
            if not get_process_times(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            ):
                return None
            return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        finally:
            close_handle(handle)
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        raw = ""
    if raw:
        try:
            # 进程名可能包含空格与右括号，从最后一个 ')' 之后按字段拆分；starttime 为第 22 字段
            fields = raw.rsplit(")", 1)[1].split()
            return int(fields[19])
        except (IndexError, ValueError):
            pass
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    return None


def _read_watchdog_pid_record(path: Path) -> dict[str, Any] | None:
    """读取看门狗 PID 记录（包含 pid 与进程创建时间标识），无效时返回 None。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        pid = int(data.get("pid"))
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    record = dict(data)
    record["pid"] = pid
    return record


def _read_watchdog_pid(path: Path) -> int | None:
    """读取看门狗 PID 记录文件，缺失或内容非法时返回 None。"""
    record = _read_watchdog_pid_record(path)
    return int(record["pid"]) if record is not None else None


def _watchdog_record_alive(record: dict[str, Any] | None) -> bool:
    """校验 PID 记录是否仍指向记录中的看门狗进程（防 PID 被复用后误判 / 误发信号）。

    旧版 PID 文件没有 process_created_at 字段时退化为仅检查进程是否存活；
    新版本如记录创建时间则必须与当前同 PID 进程创建时间一致。
    """
    if not record:
        return False
    try:
        pid = int(record.get("pid"))
    except (TypeError, ValueError):
        return False
    if not _process_alive(pid):
        return False
    expected = record.get("process_created_at")
    if expected is None:
        return True
    actual = _process_creation_time(pid)
    return actual is not None and str(actual) == str(expected)


def _read_live_watchdog_pid(path: Path) -> int | None:
    """返回仍存活的看门狗 PID；记录过期、PID 被复用或不存在时返回 None。"""
    record = _read_watchdog_pid_record(path)
    if record is None or not _watchdog_record_alive(record):
        return None
    return int(record["pid"])


def live_watchdog_pid(log_dir: Path | None = None) -> int | None:
    """返回当前仍存活的本地看门狗 PID；供 API 判断是否支持页面手动重启。"""
    return _read_live_watchdog_pid(watchdog_pid_path(log_dir))


def _write_watchdog_pid(path: Path) -> None:
    """原子写入当前看门狗 PID 与进程创建时间标识，供停止命令安全定位进程。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    created = _process_creation_time(os.getpid())
    payload: dict[str, Any] = {"pid": os.getpid(), "started_at": time.time()}
    if created is not None:
        payload["process_created_at"] = created
    try:
        temp_path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temp_path, path)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _remove_watchdog_pid(path: Path, expected_pid: int | None = None) -> None:
    """删除看门狗 PID 记录文件；传入 expected_pid 时只删除属于该进程的文件。"""
    if expected_pid is not None and _read_watchdog_pid(path) != expected_pid:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _process_alive(pid: int) -> bool:
    """跨平台判断指定 PID 进程是否仍存活（不复用信号，避免误发终止）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE：仅查询状态，不请求终止权限
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        wait_for_single_object = kernel32.WaitForSingleObject
        wait_for_single_object.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait_for_single_object.restype = wintypes.DWORD
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        handle = open_process(0x1000 | 0x00100000, False, int(pid))
        if not handle:
            # 进程存在但权限不足时按仍存活处理，避免误判后重复启动看门狗
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED
        try:
            # WAIT_TIMEOUT 表示进程仍存活；WAIT_OBJECT_0 表示已退出
            return wait_for_single_object(handle, 0) == 0x00000102
        finally:
            close_handle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def start_watchdog_detached(*, startup_timeout: float = 10.0) -> int:
    """以后台独立隐藏控制台方式启动本地看门狗（供 Windows 启动脚本调用）。

    Windows 下通过 windows_hidden_console_kwargs() 为看门狗创建独立隐藏控制台，
    启动脚本退出或关闭终端不会影响看门狗及其托管的服务；等待看门狗写入 PID 文件
    确认启动成功后返回 0，若子进程提前退出则返回非 0 并提示查看 watchdog.log。
    POSIX 下使用 start_new_session 脱离当前终端会话，行为一致。
    """
    log_dir = get_log_dir()
    pid_path = watchdog_pid_path(log_dir)
    stop_request_path = watchdog_stop_path(log_dir)
    existing_record = _read_watchdog_pid_record(pid_path)
    if existing_record is not None:
        existing_pid = int(existing_record["pid"])
        if _watchdog_record_alive(existing_record):
            print(
                f"[watchdog] 已有看门狗实例在运行（PID={existing_pid}），"
                "如需重启请先执行停止命令",
                file=sys.stderr,
            )
            return EXIT_WATCHDOG_ERROR
        # 进程已退出或 PID 已被复用（创建时间不匹配）：清理过期记录后继续启动
        _remove_watchdog_pid(pid_path, existing_pid)
    try:
        stop_request_path.unlink(missing_ok=True)
    except OSError:
        pass

    popen_kwargs: dict[str, Any] = {
        "cwd": str(BACKEND_DIR),
        "env": os.environ.copy(),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs.update(windows_hidden_console_kwargs())
    else:
        popen_kwargs["start_new_session"] = True
    try:
        child = subprocess.Popen(
            [sys.executable, "-m", "app.watchdog", "local"],
            **popen_kwargs,
        )
    except OSError as exc:
        print(f"[watchdog] 启动看门狗进程失败：{exc}", file=sys.stderr)
        return EXIT_WATCHDOG_ERROR

    deadline = time.monotonic() + max(startup_timeout, 0.1)
    while time.monotonic() < deadline:
        pid = _read_live_watchdog_pid(pid_path)
        if pid is not None:
            print(f"[watchdog] 看门狗已在后台独立隐藏控制台启动（PID={pid}）")
            print(f"[watchdog] 看门狗日志：{backend_service_log_path('watchdog')}")
            print(
                "[watchdog] 停止全部服务：运行 stop_windows.bat 或执行 "
                ".venv\\Scripts\\python.exe -m app.watchdog stop"
                if os.name == "nt"
                else "[watchdog] 停止全部服务：执行 .venv/bin/python -m app.watchdog stop"
            )
            return EXIT_OK
        # venv 启动器可能单独退出：先检查 PID 文件是否已由真实看门狗进程写入
        exit_code = child.poll()
        if exit_code is not None:
            pid = _read_live_watchdog_pid(pid_path)
            if pid is not None:
                continue
            print(
                f"[watchdog] 看门狗启动失败（退出码={exit_code}），"
                f"请查看 {backend_service_log_path('watchdog')}",
                file=sys.stderr,
            )
            return exit_code if exit_code != 0 else EXIT_WATCHDOG_ERROR
        time.sleep(0.05)
    print(
        f"[watchdog] 等待看门狗启动超时（{startup_timeout:g} 秒），"
        f"请查看 {backend_service_log_path('watchdog')}",
        file=sys.stderr,
    )
    return EXIT_WATCHDOG_ERROR


def stop_watchdog(*, timeout: float = 60.0) -> int:
    """请求正在运行的本地看门狗优雅停止全部服务并退出。

    同时写入停止请求文件（logs/.state/watchdog.stop）并向看门狗进程发送停止信号：
    Windows 通过辅助进程附加看门狗独立隐藏控制台发送 CTRL_BREAK，POSIX 发送
    SIGTERM；停止请求文件作为兜底，即使控制台信号失败也能在下一个轮询周期生效。
    等待看门狗停止服务并释放进程后返回 0；超时返回 EXIT_WATCHDOG_ERROR。
    """
    log_dir = get_log_dir()
    pid_path = watchdog_pid_path(log_dir)
    stop_request_path = watchdog_stop_path(log_dir)
    record = _read_watchdog_pid_record(pid_path)
    if record is None:
        print("[watchdog] 看门狗未运行")
        return EXIT_OK
    pid = int(record["pid"])
    if not _watchdog_record_alive(record):
        # PID 已退出或已被其他进程复用（创建时间不一致）：不要向无关进程发送控制台信号
        print(f"[watchdog] 看门狗未运行（清理残留 PID 记录：{pid}）")
        _remove_watchdog_pid(pid_path, pid)
        try:
            stop_request_path.unlink(missing_ok=True)
        except OSError:
            pass
        return EXIT_OK

    stop_request_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        stop_request_path.write_text(
            json.dumps({"requested_at": time.time(), "pid": pid}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass
    if os.name == "nt":
        _send_windows_console_break(pid)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    deadline = time.monotonic() + max(timeout, 0.1)
    while time.monotonic() < deadline:
        # 每轮同时校验 PID 存活与创建时间，避免看门狗退出后 PID 被复用导致空等超时
        if not _watchdog_record_alive(record):
            _remove_watchdog_pid(pid_path, pid)
            try:
                stop_request_path.unlink(missing_ok=True)
            except OSError:
                pass
            print(f"[watchdog] 看门狗已停止（PID={pid}）")
            return EXIT_OK
        time.sleep(0.1)
    print(
        f"[watchdog] 已发送停止请求，但看门狗在 {timeout:g} 秒内未退出（PID={pid}），"
        f"请查看 {backend_service_log_path('watchdog')}",
        file=sys.stderr,
    )
    return EXIT_WATCHDOG_ERROR


# ---------------------------------------------------------------------------
# 本地运行入口
# ---------------------------------------------------------------------------


@dataclass
class _ServiceRuntime:
    """单个受监控服务的运行时状态（隔离各服务的健康状态与自动拉起配额）。"""

    key: str
    label: str
    budget: RestartBudget
    guard: ApiGuard
    activated: bool = True
    started_once: bool = False
    process: ManagedProcess | None = None
    # 是否已有后台恢复线程在负责停止旧进程 → 退避 / 窗口判断 → 拉起；主循环期间跳过该服务
    recovering: bool = False
    last_failure_reason: str = ""
    reloading_noted: bool = False


def _resume_gap_detected(
    previous_wall: float | None, current_wall: float, detect_gap: float
) -> bool:
    """判断主循环相邻两轮的墙钟间隔是否达到休眠恢复 / 主循环冻结阈值。"""
    if previous_wall is None or detect_gap <= 0:
        return False
    return current_wall - previous_wall >= detect_gap


def _probe_service_health(
    key: str,
    process: ManagedProcess,
    config: WatchdogConfig,
    *,
    api_probe: Callable[[str, float], bool] = probe_health,
) -> bool:
    """按服务类型执行健康检查：API 检查 /health，其余检查端口、状态文件或主循环心跳。"""
    if key == "api":
        return api_probe(config.api_health_url, config.http_timeout)
    instance_token = getattr(process, "instance_token", None)
    if key == "frontend":
        # 按 Vite 写入的运行时状态（实例令牌 + 实际端口）探测，避免旧进程占用端口假健康
        return probe_frontend_health(
            process.pid, instance_token, timeout=config.http_timeout
        )
    if key == "file-server":
        return probe_file_server_health(process.pid, instance_token)
    if key == "radius-server":
        return probe_radius_health(process.pid, instance_token)
    if key in CELERY_SERVICE_KEYS:
        # Celery Worker / Beat 不监听业务端口，检查主循环每 5 秒刷新的本地心跳文件
        return probe_celery_loop_heartbeat(
            key,
            process.pid,
            instance_token=instance_token,
            timeout=config.celery_heartbeat_timeout,
        )
    return True


def _probe_service_with_detail(
    key: str,
    process: ManagedProcess,
    config: WatchdogConfig,
    api_probe: Callable[[str, float], bool],
) -> tuple[bool, str | None]:
    """在探测线程内执行健康检查，并在 Celery 心跳失败时补充详细原因。

    该函数在探测线程池中运行，可能涉及网络超时与状态文件读取重试，不阻塞看门狗主循环。
    """
    healthy = _probe_service_health(key, process, config, api_probe=api_probe)
    detail: str | None = None
    if not healthy and key in CELERY_SERVICE_KEYS:
        try:
            _, detail = celery_loop_heartbeat_status(
                key,
                process.pid,
                instance_token=getattr(process, "instance_token", None),
                timeout=config.celery_heartbeat_timeout,
            )
        except Exception:  # noqa: BLE001 - 详情读取失败不影响主判定
            detail = None
    return healthy, detail


# 页面手动重启允许的服务集合：只重启后端 API 与前端 Web，不波及数据库 / 独立服务器 / Celery
_MANUAL_RESTART_SERVICES = ("api", "frontend")


def _read_manual_restart_request(path: Path) -> tuple[str, list[str], float] | None:
    """读取并校验手动重启请求文件，返回 (request_id, services, not_before)。

    文件缺失、损坏、服务列表为空或仅包含不支持的服务时返回 None，由调用方按
    非法请求清理，避免坏文件在看门狗主循环内反复触发。
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw_services = data.get("services")
    if not isinstance(raw_services, list):
        return None
    services: list[str] = []
    for item in raw_services:
        key = str(item or "").strip().lower()
        if key in _MANUAL_RESTART_SERVICES and key not in services:
            services.append(key)
    if not services:
        return None
    request_id = str(data.get("request_id") or "").strip() or path.name
    try:
        not_before = float(data.get("not_before") or 0.0)
    except (TypeError, ValueError):
        not_before = 0.0
    return request_id, services, not_before


def _log_local_commands(logger: logging.Logger) -> None:
    """输出本地模式启动摘要，提示日志位置与停止行为。"""
    port = os.environ.get("BACKEND_PORT", "8000")
    vite_port = _frontend_port()
    logger.info("本地 API 地址：http://localhost:%s ，前端地址：http://localhost:%s", port, vite_port)
    logger.info(
        "后端服务日志按服务写入 %s/<服务名>/<服务名>.log，前端日志写入 %s",
        get_log_dir() / BACKEND_LOG_DIR_NAME,
        frontend_log_path(),
    )
    logger.info(
        "正常停止全部服务：后台模式执行 python -m app.watchdog stop（Windows 也可运行 stop_windows.bat），"
        "前台运行 local 时可按 Ctrl+C；各服务异常时由看门狗单独自动拉起（每服务默认 1 小时内最多 2 次，"
        "超过后等待窗口释放自动重试；连续失败按指数退避 3s→10s→30s→1min→2min→5min，"
        "稳定运行 10 分钟重置退避层级、满 24 小时清空窗口计数；系统休眠恢复与 API 热重载有宽限期）"
    )
    if os.name == "nt":
        logger.info(
            "Windows 下看门狗与 API、文件服务器、RADIUS、Celery、前端各自使用独立隐藏控制台，"
            "API 热重载或关闭任一窗口不影响其他服务"
        )


def run_local(
    config: WatchdogConfig,
    logger: logging.Logger,
    *,
    probe: Callable[[str, float], bool] = probe_health,
) -> int:
    """本地部署主循环：并发探测、每服务独立后台恢复，直到收到停止信号或自身异常。"""
    log_dir = get_log_dir()
    # 单实例锁统一位于 logs/.state/watchdog.lock
    lock = SingleInstanceLock(watchdog_lock_path(log_dir))
    try:
        lock.acquire()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return EXIT_WATCHDOG_ERROR

    pid_path = watchdog_pid_path(log_dir)
    stop_request_path = watchdog_stop_path(log_dir)
    restart_request_path = watchdog_restart_path(log_dir)
    # 清理上次异常退出可能遗留的停止 / 手动重启请求文件，避免本次启动后立即退出或误重启
    for stale_request_path in (stop_request_path, restart_request_path):
        try:
            stale_request_path.unlink(missing_ok=True)
        except OSError:
            pass
    _write_watchdog_pid(pid_path)
    # 清理上一轮看门狗停止时 API 优雅关闭遗留的热重载标记，避免本轮 API 预热阶段
    # 被误判为旧重载窗口而延后故障判定；本轮 API 运行期产生的新标记不受影响
    clear_api_reload_marker()

    stop_event = threading.Event()
    install_stop_handlers(stop_event)
    stack = LocalStack(logger)
    exit_code = EXIT_OK
    _log_local_commands(logger)

    service_keys = available_service_keys()
    runtimes: dict[str, _ServiceRuntime] = {}
    for key in service_keys:
        label = SERVICE_LABELS[key]
        runtimes[key] = _ServiceRuntime(
            key=key,
            label=label,
            budget=RestartBudget(
                config.restart_limit,
                config.restart_window,
                config.stable_reset,
                backoff_seconds=config.restart_backoff_seconds,
                stable_backoff_reset=config.stable_backoff_reset,
            ),
            guard=ApiGuard(config, service_name=label),
            activated=(key == "api"),
        )
    dependents_activated = False
    recovery_threads: list[threading.Thread] = []
    recovery_threads_lock = threading.Lock()

    def _wait_interruptible(seconds: float) -> bool:
        """等待指定秒数；期间收到停止事件立即返回 False（继续执行返回 True）。"""
        if seconds <= 0:
            return not stop_event.is_set()
        return not stop_event.wait(seconds)

    def _recovery_worker(
        runtime: _ServiceRuntime,
        reason: str,
        is_restart: bool,
        old_proc: ManagedProcess | None,
        initial_delay: float,
    ) -> None:
        """单服务后台恢复线程：停止旧进程 → 退避 / 窗口等待 → 拉起，直到成功或收到停止信号。

        - 运行期故障（is_restart=True）消耗滑动窗口配额，失败后按指数退避继续重试；
        - 首次启动 / 启动失败重试（is_restart=False）只按退避重试，不计入自动拉起配额；
        - 窗口满额时按窗口释放剩余时间等待，不永久停止自动拉起；
        - 等待使用 stop_event.wait 可中断，停止时不会遗留刚拉起的进程。
        """
        try:
            if old_proc is not None:
                try:
                    stop_managed_processes(
                        [old_proc],
                        config.stop_timeout,
                        logger,
                        label=f"{runtime.label}旧进程",
                    )
                except Exception:  # noqa: BLE001 - 清理旧进程失败仍需继续恢复流程
                    logger.exception("停止%s旧进程时发生错误", runtime.label)
            if stop_event.is_set():
                return
            if initial_delay > 0 and not _wait_interruptible(initial_delay):
                return
            if is_restart:
                # 确认异常后的首次退避（默认 3 秒），后续拉起失败继续推进退避层级
                delay = runtime.budget.register_failure()
                logger.warning(
                    "%s 异常：%s；将在 %.1f 秒后尝试自动拉起",
                    runtime.label,
                    reason,
                    delay,
                )
                if not _wait_interruptible(delay):
                    return
            while not stop_event.is_set():
                used = 0
                if is_restart:
                    # 滑动窗口满额时等待最早一次拉起滑出窗口（不永久停用）
                    while not stop_event.is_set():
                        now_mono = time.monotonic()
                        allowed, _ = runtime.budget.peek_restart(now_mono)
                        if allowed:
                            break
                        window_delay = runtime.budget.window_retry_delay(now_mono)
                        if window_delay <= 0:
                            window_delay = 0.05
                        logger.error(
                            "%s 在 %.0f 秒滑动窗口内自动拉起次数已达上限 %d 次（原因：%s）；"
                            "将在 %.0f 秒后窗口释放自动重试，看门狗继续监控其他服务",
                            runtime.label,
                            config.restart_window,
                            config.restart_limit,
                            reason,
                            window_delay,
                        )
                        if not _wait_interruptible(window_delay):
                            return
                    if stop_event.is_set():
                        return
                    used = runtime.budget.record_restart(time.monotonic())
                    logger.warning(
                        "%s 异常：%s；开始第 %d/%d 次自动拉起（窗口 %.0f 秒）",
                        runtime.label,
                        reason,
                        used,
                        config.restart_limit,
                        config.restart_window,
                    )
                # 每次启动尝试使用全新健康状态机，避免继承旧进程的连续失败计数
                runtime.guard = ApiGuard(config, service_name=runtime.label)
                try:
                    proc = stack.start_service(runtime.key)
                except Exception as exc:  # noqa: BLE001 - 启动失败进入退避重试
                    runtime.process = None
                    action = f"第 {used} 次自动拉起" if is_restart else "启动"
                    logger.exception("%s %s失败：%s", runtime.label, action, exc)
                    delay = runtime.budget.register_failure()
                    logger.warning(
                        "%s 将在 %.1f 秒后重试%s",
                        runtime.label,
                        delay,
                        "自动拉起" if is_restart else "启动",
                    )
                    if not _wait_interruptible(delay):
                        return
                    continue
                if stop_event.is_set():
                    # 启动与停止信号竞争：立即清理刚拉起的进程，避免看门狗退出后残留服务
                    try:
                        stop_managed_processes(
                            [proc],
                            config.stop_timeout,
                            logger,
                            label=f"{runtime.label}新进程",
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception("停止%s新进程时发生错误", runtime.label)
                    runtime.process = None
                    return
                runtime.process = proc
                runtime.started_once = True
                runtime.last_failure_reason = ""
                if reason == "手动重启":
                    logger.info("%s 手动重启完成（PID=%s）", runtime.label, proc.pid)
                return
        except Exception:  # noqa: BLE001 - 后台恢复线程异常不能拖垮主循环
            logger.exception("%s 后台恢复线程异常", runtime.label)
        finally:
            runtime.recovering = False

    def _start_recovery_worker(
        runtime: _ServiceRuntime,
        reason: str,
        *,
        is_restart: bool,
        old_proc: ManagedProcess | None = None,
        initial_delay: float = 0.0,
    ) -> None:
        """为指定服务启动（或继续）后台恢复线程；同一服务同时最多一个恢复线程。"""
        if stop_event.is_set() or runtime.recovering:
            return
        runtime.recovering = True
        thread = threading.Thread(
            target=_recovery_worker,
            args=(runtime, reason, is_restart, old_proc, initial_delay),
            name=f"netauto-watchdog-recover-{runtime.key}",
            daemon=True,
        )
        with recovery_threads_lock:
            recovery_threads.append(thread)
        thread.start()

    def activate_dependents() -> None:
        """API 首次健康后启动全部依赖服务；失败由各服务后台恢复线程按退避自动重试。"""
        nonlocal dependents_activated
        if dependents_activated:
            return
        dependents_activated = True
        logger.info("API 健康检查通过，开始启动依赖服务（独立服务器、Celery、前端）")
        for key in service_keys:
            if key == "api":
                continue
            runtime = runtimes[key]
            runtime.activated = True
            _start_recovery_worker(runtime, "首次启动", is_restart=False)

    def handle_manual_restart(services: Sequence[str]) -> None:
        """处理页面手动重启请求：在独立后台恢复线程重启 API / 前端 Web。

        手动重启不计入自动拉起滑动窗口配额，也不触发退避等待；其他服务与恢复中
        的服务保持原状，避免并发恢复线程操作同一服务。
        """
        for key in services:
            runtime = runtimes.get(key)
            if runtime is None or not runtime.activated:
                logger.warning("手动重启忽略未启用或未启动的服务：%s", key)
                continue
            if runtime.recovering:
                logger.warning("%s 正在恢复中，忽略本次手动重启请求", runtime.label)
                continue
            old_proc = stack.detach_service(key) if runtime.process is not None else None
            runtime.process = None
            runtime.last_failure_reason = ""
            runtime.reloading_noted = False
            runtime.guard = ApiGuard(config, service_name=runtime.label)
            logger.info("收到手动重启请求，开始重启%s（不计入自动拉起配额）", runtime.label)
            _start_recovery_worker(
                runtime,
                "手动重启",
                is_restart=False,
                old_proc=old_proc,
            )

    def handle_service_failure(
        runtime: _ServiceRuntime,
        reason: str,
        proc: ManagedProcess | None,
    ) -> None:
        """确认服务异常：在后台线程完成旧进程停止、退避 / 窗口等待与自动拉起。

        主循环只负责分离旧进程并启动恢复线程，不在主线程阻塞等待停止或拉起结果。
        """
        # 用户已按 Ctrl+C / 关闭终端时只交给 finally 统一停止，绝不再触发自动拉起
        if stop_event.is_set() or runtime.recovering:
            return
        detached = stack.detach_service(runtime.key) if proc is not None else None
        runtime.process = None
        runtime.last_failure_reason = reason
        runtime.reloading_noted = False
        runtime.budget.note_unhealthy()
        _start_recovery_worker(
            runtime,
            reason,
            is_restart=True,
            old_proc=detached,
        )

    probe_executor = ThreadPoolExecutor(
        max_workers=max(1, len(service_keys)),
        thread_name_prefix="netauto-watchdog-probe",
    )
    resume_grace_until = 0.0
    last_loop_wall = time.time()
    probe_wait_timeout = max(5.0, config.http_timeout + 3.0)
    last_manual_restart_id = ""

    try:
        api_runtime = runtimes["api"]
        api_runtime.activated = True
        try:
            api_runtime.process = stack.start_service("api")
            api_runtime.started_once = True
        except Exception as exc:  # noqa: BLE001 - 初始启动失败进入后台退避重试
            logger.exception("初始启动 API 失败：%s", exc)
            api_runtime.process = None
            delay = api_runtime.budget.register_failure()
            logger.warning("API 初始启动失败，将在 %.1f 秒后重试启动", delay)
            _start_recovery_worker(
                api_runtime,
                "初始启动 API 失败",
                is_restart=False,
                initial_delay=delay,
            )

        while not stop_event.is_set():
            # 后台模式通过 watchdog.stop 请求文件兜底触发停止（控制台信号不可用时仍可停止）
            try:
                if stop_request_path.exists():
                    logger.info("检测到看门狗停止请求，开始停止本地业务进程")
                    stop_event.set()
                    break
            except OSError:
                pass

            # 页面「重启服务」请求：API 原子写入 watchdog.restart，看门狗到达 not_before 后消费
            try:
                if restart_request_path.exists():
                    parsed_request = _read_manual_restart_request(restart_request_path)
                    if parsed_request is None:
                        logger.warning(
                            "检测到非法手动重启请求文件，已忽略并清理：%s",
                            restart_request_path,
                        )
                        restart_request_path.unlink(missing_ok=True)
                    else:
                        request_id, restart_services, not_before = parsed_request
                        if time.time() >= not_before:
                            if request_id == last_manual_restart_id:
                                # 上次已处理但文件因 Windows 占用未删除成功，本次只补清理不重复重启
                                restart_request_path.unlink(missing_ok=True)
                            else:
                                last_manual_restart_id = request_id
                                try:
                                    restart_request_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                                logger.info(
                                    "检测到手动重启请求（服务=%s），交由后台线程重启",
                                    "、".join(restart_services),
                                )
                                handle_manual_restart(restart_services)
            except OSError:
                pass

            now_wall = time.time()
            if _resume_gap_detected(
                last_loop_wall, now_wall, config.resume_detect_gap
            ):
                now_mono = time.monotonic()
                if config.resume_grace > 0:
                    resume_grace_until = max(
                        resume_grace_until, now_mono + config.resume_grace
                    )
                # 休眠唤醒或主循环冻结后清零所有服务连续失败计数，避免把冻结时间误判为主循环卡死
                for runtime in runtimes.values():
                    runtime.guard.reset_failures()
                    runtime.budget.note_unhealthy()
                logger.warning(
                    "检测到系统休眠恢复或看门狗主循环被冻结（墙钟间隔 %.1f 秒），"
                    "清零连续失败计数并开启 %.0f 秒恢复宽限",
                    now_wall - last_loop_wall,
                    config.resume_grace,
                )
            last_loop_wall = now_wall
            now = time.monotonic()

            # 第一轮：进程退出立即判定（任何宽限期都不豁免），存活服务并发提交健康探测
            futures: dict[Future[tuple[bool, str | None]], tuple[_ServiceRuntime, ManagedProcess]] = {}
            for key in service_keys:
                if stop_event.is_set():
                    break
                runtime = runtimes[key]
                if not runtime.activated or runtime.recovering:
                    continue
                proc = runtime.process
                if proc is None:
                    if runtime.started_once:
                        handle_service_failure(
                            runtime,
                            runtime.last_failure_reason or f"{runtime.label} 未在运行",
                            None,
                        )
                    continue
                exit_code = proc.poll()
                if exit_code is not None:
                    handle_service_failure(
                        runtime,
                        f"{runtime.label} 进程已退出（退出码={exit_code}）",
                        proc,
                    )
                    continue
                future = probe_executor.submit(
                    _probe_service_with_detail, key, proc, config, probe
                )
                futures[future] = (runtime, proc)

            if futures and not stop_event.is_set():
                pending = set(futures)
                done: set[Future[tuple[bool, str | None]]] = set()
                deadline = time.monotonic() + probe_wait_timeout
                while pending and not stop_event.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    completed, pending = wait(
                        pending,
                        timeout=min(0.1, remaining),
                        return_when=FIRST_COMPLETED,
                    )
                    done.update(completed)
                for future, (runtime, proc) in futures.items():
                    if stop_event.is_set():
                        break
                    if runtime.recovering or runtime.process is not proc:
                        continue
                    if future in done:
                        try:
                            healthy, detail = future.result()
                        except Exception as exc:  # noqa: BLE001 - 单服务探测异常按失败处理
                            logger.exception("%s 健康探测执行异常", runtime.label)
                            healthy, detail = False, f"{runtime.label} 健康探测异常：{exc}"
                    else:
                        # 探测超过等待上限：取消未开始的 future，本次按失败处理；线程受超时约束不会无限挂起
                        future.cancel()
                        healthy, detail = False, f"{runtime.label} 健康探测超时"
                    now = time.monotonic()
                    if healthy:
                        runtime.reloading_noted = False
                        decision = runtime.guard.observe(True, now=now)
                        if decision.just_became_healthy:
                            logger.info("%s 健康检查通过", runtime.label)
                            if runtime.key == "api" and not dependents_activated:
                                activate_dependents()
                        if runtime.budget.note_healthy(now):
                            logger.info(
                                "%s 已连续稳定运行，自动拉起退避层级 / 窗口计数已重置",
                                runtime.label,
                            )
                    else:
                        # 休眠恢复宽限：暂停累计健康失败（进程退出已在上面立即判定）
                        if now < resume_grace_until:
                            runtime.guard.reset_failures()
                            continue
                        # API 热重载宽限：lifespan 关闭阶段写入标记，/health 暂时失败不计故障
                        if runtime.key == "api" and api_reload_in_progress(
                            config.reload_grace
                        ):
                            runtime.guard.reset_failures()
                            if not runtime.reloading_noted:
                                logger.info(
                                    "API 正在热重载（检测到 logs/.state/api.reloading），"
                                    "%.0f 秒宽限内暂停累计健康失败",
                                    config.reload_grace,
                                )
                                runtime.reloading_noted = True
                            continue
                        runtime.reloading_noted = False
                        decision = runtime.guard.observe(False, now=now)
                        if decision.failure_reason:
                            failure_reason = decision.failure_reason
                            if runtime.key in CELERY_SERVICE_KEYS and detail:
                                # 补充主循环心跳超时原因，便于在 watchdog.log 直接定位
                                failure_reason = detail
                            handle_service_failure(runtime, failure_reason, proc)
            stop_event.wait(config.poll_interval)

        if stop_event.is_set():
            logger.info("收到停止信号，开始停止本地业务进程")
            exit_code = EXIT_OK
    except Exception as exc:  # noqa: BLE001 - 保证异常退出前清理子进程并释放锁
        logger.exception("本地看门狗运行失败：%s", exc)
        exit_code = EXIT_WATCHDOG_ERROR
    finally:
        stop_event.set()
        try:
            # 先停止当前托管服务（暂跳过恢复线程正在停止的旧进程），同时等待后台恢复线程退出
            stack.stop_all(config.stop_timeout, include_detached=False)
        except Exception:  # noqa: BLE001
            logger.exception("清理本地业务进程时发生错误")
        with recovery_threads_lock:
            threads = list(recovery_threads)
        for thread in threads:
            thread.join(timeout=config.stop_timeout + 6.0)
        try:
            # 恢复线程退出后兜底清理竞争期间可能新拉起或遗留的进程
            stack.stop_all(config.stop_timeout, include_detached=True)
        except Exception:  # noqa: BLE001
            logger.exception("兜底清理本地业务进程时发生错误")
        try:
            probe_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001
            pass
        for request_path in (stop_request_path, restart_request_path):
            try:
                request_path.unlink(missing_ok=True)
            except OSError:
                pass
        _remove_watchdog_pid(pid_path, os.getpid())
        lock.release()

    if exit_code == EXIT_OK:
        logger.info("本地业务进程已全部停止，看门狗退出")
    else:
        logger.error("本地看门狗异常退出（退出码=%d）", exit_code)
    return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口：python -m app.watchdog local|start|stop。

    - local：前台运行看门狗（Linux 启动脚本与调试使用，Ctrl+C 停止全部服务）；
    - start：以后台独立隐藏控制台启动看门狗后返回（Windows 启动脚本使用）；
    - stop：优雅停止后台看门狗及全部受托管服务；
    - _console-break：内部辅助子命令，向目标 PID 所在独立控制台发送 CTRL_BREAK。
    """
    parser = argparse.ArgumentParser(description="NetAuto 本地看门狗")
    parser.add_argument(
        "mode",
        nargs="?",
        default="local",
        choices=("local", "start", "stop", "_console-break"),
        help="运行模式（local：前台运行；start：后台隐藏启动；stop：停止运行中的看门狗）",
    )
    parser.add_argument(
        "target",
        nargs="?",
        type=int,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="stop 命令等待看门狗退出的超时秒数（默认 60）",
    )
    args = parser.parse_args(argv)

    if args.mode == "_console-break":
        if args.target is None:
            return EXIT_WATCHDOG_ERROR
        return _console_break_helper(args.target)
    if args.mode == "stop":
        return stop_watchdog(timeout=args.timeout)

    port = os.environ.get("BACKEND_PORT", "8000")
    default_url = f"http://127.0.0.1:{port}/health"
    api_health_url = os.environ.get("WATCHDOG_API_URL", "").strip() or default_url

    try:
        config = WatchdogConfig.from_env(api_health_url)
    except ValueError as exc:
        print(f"[watchdog] 配置错误：{exc}", file=sys.stderr)
        return EXIT_WATCHDOG_ERROR
    if args.mode == "start":
        return start_watchdog_detached()

    logger = setup_logging(args.mode)
    logger.info(
        "启动参数：url=%s interval=%gs timeout=%gs threshold=%d celery_heartbeat_timeout=%gs "
        "resume_detect_gap=%gs resume_grace=%gs reload_grace=%gs startup_grace=%gs stop_timeout=%gs "
        "restart_limit=%d restart_window=%gs stable_reset=%gs restart_backoff=%s stable_backoff_reset=%gs",
        config.api_health_url,
        config.poll_interval,
        config.http_timeout,
        config.failure_threshold,
        config.celery_heartbeat_timeout,
        config.resume_detect_gap,
        config.resume_grace,
        config.reload_grace,
        config.startup_grace,
        config.stop_timeout,
        config.restart_limit,
        config.restart_window,
        config.stable_reset,
        ",".join(f"{v:g}" for v in config.restart_backoff_seconds),
        config.stable_backoff_reset,
    )
    return run_local(config, logger)


if __name__ == "__main__":
    raise SystemExit(main())
