"""服务本地运行时状态与看门狗控制文件。

所有隐藏运行期状态统一收进 logs/.state/：
- 看门狗单实例锁、PID、停止请求、手动重启请求位于 logs/.state/ 根目录；
- 前端 Vite 开发服务器启动成功后把实际 PID 与更新时间原子写入
  logs/.state/heartbeat/frontend.json，供系统信息接口返回前端实例标识，
  页面「重启服务」据此确认前端已切换为新实例（本地看门狗不再探测该文件做健康检查）。

文件采用“临时文件 + 原子替换”写入，避免读取端读到半截 JSON；Windows 下目标文件可能被
其他进程短暂占用导致替换 / 读取触发 PermissionError（或共享冲突），写入端替换失败自动
短退避重试一次，读取端遇到同类错误按 100~200ms 退避重试，降低读写瞬时竞争。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Sequence

# 日志根目录下统一的隐藏运行期状态目录名：策略快照、进程间锁、运行时状态、看门狗控制文件均收纳于此
STATE_DIR_NAME = ".state"
# 前端 Vite 开发服务器日志目录与文件名：logs/frontend.log/frontend.log（看门狗与后端共用）
FRONTEND_LOG_DIR_NAME = "frontend.log"
FRONTEND_LOG_FILENAME = "frontend.log"
# 运行时状态文件在 .state 下的子目录名（用于前端实例状态 frontend.json）
RUNTIME_STATUS_DIR_NAME = "heartbeat"

# 看门狗启动服务时注入的实例令牌环境变量：API 用于识别当前处于本地看门狗托管模式
INSTANCE_TOKEN_ENV = "NETAUTO_INSTANCE_TOKEN"

# 状态 / 控制文件遇到 Windows 文件占用（PermissionError / 共享冲突）时的短退避参数：
# 读取端最多按 0.1s、0.2s 退避重试两次；写入端 os.replace 失败后间隔 0.15s 重试一次。
STATUS_READ_RETRY_DELAYS: tuple[float, ...] = (0.1, 0.2)
STATUS_WRITE_RETRY_DELAY_SECONDS = 0.15


def resolve_log_dir() -> Path:
    """返回日志根目录：优先 LOG_DIR，其次项目根目录 logs，脱节时回退 backend/logs。"""
    configured = os.environ.get("LOG_DIR", "").strip()
    if configured:
        return Path(configured)
    backend_dir = Path(__file__).resolve().parents[2]
    root_dir = backend_dir.parent
    # 与项目根目录脱节时（例如只拷贝了 backend 运行）回退到 backend/logs
    if (root_dir / "frontend").exists() or (root_dir / ".venv").exists():
        return root_dir / "logs"
    return backend_dir / "logs"


def log_state_dir(log_dir: Path | None = None) -> Path:
    """返回日志根目录下的统一隐藏状态目录 logs/.state。"""
    base = Path(log_dir) if log_dir is not None else resolve_log_dir()
    return base / STATE_DIR_NAME


def frontend_log_path(log_dir: Path | None = None) -> Path:
    """返回前端 Vite 开发服务器日志文件 logs/frontend.log/frontend.log。

    调用方可传入自己的日志根目录（看门狗 / 后端日志配置解析路径的入口不同），
    未传入时按 resolve_log_dir() 解析，保证两端日志文件布局一致。
    """
    base = Path(log_dir) if log_dir is not None else resolve_log_dir()
    return base / FRONTEND_LOG_DIR_NAME / FRONTEND_LOG_FILENAME


def watchdog_lock_path(log_dir: Path | None = None) -> Path:
    """返回本地看门狗单实例锁路径 logs/.state/watchdog.lock。"""
    return log_state_dir(log_dir) / "watchdog.lock"


def watchdog_pid_path(log_dir: Path | None = None) -> Path:
    """返回本地看门狗 PID 记录文件路径 logs/.state/watchdog.pid。"""
    return log_state_dir(log_dir) / "watchdog.pid"


def watchdog_stop_path(log_dir: Path | None = None) -> Path:
    """返回本地看门狗停止请求文件路径 logs/.state/watchdog.stop。"""
    return log_state_dir(log_dir) / "watchdog.stop"


def watchdog_restart_path(log_dir: Path | None = None) -> Path:
    """返回本地看门狗手动重启请求文件路径 logs/.state/watchdog.restart。"""
    return log_state_dir(log_dir) / "watchdog.restart"


def _normalize_service_name(service: str) -> str:
    """校验并规范化服务名，避免状态文件路径穿越。"""
    normalized = str(service or "").strip().lower()
    if not normalized or any(ch in normalized for ch in "/\\.."):
        raise ValueError(f"非法的服务名：{service!r}")
    return normalized


def service_status_path(service: str) -> Path:
    """返回指定服务的本地运行时状态文件路径 logs/.state/heartbeat/<服务名>.json。"""
    normalized = _normalize_service_name(service)
    return log_state_dir() / RUNTIME_STATUS_DIR_NAME / f"{normalized}.json"


def _is_retryable_status_io_error(exc: OSError) -> bool:
    """判断状态文件读写错误是否属于 Windows 文件短暂占用，可短退避重试。

    PermissionError 覆盖 WinError 5（拒绝访问）；同时兼容 WinError 32（共享冲突），
    避免读取与写端原子替换在极短窗口内相撞时直接判定异常。
    """
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "winerror", None) in (5, 32)


def read_service_status(service: str) -> dict[str, Any] | None:
    """读取服务运行时状态文件 logs/.state/heartbeat/<服务名>.json。

    遇到 Windows 文件占用（PermissionError / 共享冲突）时按 100ms、200ms 短退避最多
    重试两次；文件缺失、内容非法或重试后仍失败时返回 None。
    """
    try:
        path = service_status_path(service)
    except ValueError:
        return None
    for attempt in range(len(STATUS_READ_RETRY_DELAYS) + 1):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            if _is_retryable_status_io_error(exc) and attempt < len(STATUS_READ_RETRY_DELAYS):
                time.sleep(STATUS_READ_RETRY_DELAYS[attempt])
                continue
            return None
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
    return None


def write_watchdog_restart_request(
    services: Sequence[str],
    *,
    requested_by: str = "",
    delay_seconds: float = 0.5,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """原子写入手动重启请求，供本地看门狗消费后重启指定服务。

    仅允许 api（后端 API）与 frontend（前端 Web），避免页面请求波及数据库、
    文件服务器、RADIUS 或 Celery；not_before 延迟看门狗执行时间，确保当前
    HTTP 响应先返回客户端。写入方式与状态文件一致：临时文件 + 原子替换，
    Windows 目标文件短暂占用时短退避重试一次。
    """
    normalized: list[str] = []
    for item in services:
        key = str(item or "").strip().lower()
        if key not in ("api", "frontend"):
            raise ValueError(f"不支持手动重启的服务：{item!r}")
        if key not in normalized:
            normalized.append(key)
    if not normalized:
        raise ValueError("手动重启服务列表不能为空")
    now = time.time()
    payload: dict[str, Any] = {
        "request_id": f"{int(now * 1000)}-{os.getpid()}-{uuid.uuid4().hex[:8]}",
        "services": normalized,
        "requested_by": str(requested_by or ""),
        "requested_at": now,
        "not_before": now + max(0.0, float(delay_seconds)),
    }
    path = watchdog_restart_path(log_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temp_path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        try:
            os.replace(temp_path, path)
        except OSError as exc:
            if not _is_retryable_status_io_error(exc):
                raise
            time.sleep(STATUS_WRITE_RETRY_DELAY_SECONDS)
            os.replace(temp_path, path)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return payload
