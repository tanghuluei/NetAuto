"""服务本地运行时状态与主循环心跳文件。

独立服务（文件服务器、RADIUS）在启动并成功监听后，把实际监听地址 / 端口写入
logs/.heartbeat/<服务名>.json，供本地看门狗在不连接数据库与 Redis 的前提下做端口健康检查。
Celery Worker / Beat 也在各自主循环内定期刷新同一目录下的 heartbeat_at 字段，
看门狗据此判断进程是否卡死（不依赖 Redis 与 Broker）。
本地看门狗为每次启动注入 NETAUTO_INSTANCE_TOKEN，子进程写入状态文件时自动记录
instance_token；在 Windows 虚拟环境启动器 / Celery spawn 子进程中实际代码 PID 与
看门狗托管 PID 不一致时，仍能准确判断状态文件属于当前托管实例。
文件采用“临时文件 + 原子替换”写入，避免看门狗读到半截 JSON。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

RUNTIME_STATUS_DIR_NAME = ".heartbeat"

# 看门狗启动服务时注入的实例令牌环境变量：子进程写入状态文件时自动带入 instance_token
INSTANCE_TOKEN_ENV = "NETAUTO_INSTANCE_TOKEN"

# Celery Worker / Beat 主循环心跳写入间隔（秒）；看门狗默认超过 15 秒未刷新判定卡死
CELERY_HEARTBEAT_INTERVAL_SECONDS = 5.0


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


def service_status_path(service: str) -> Path:
    """返回指定服务的本地运行时状态文件路径。"""
    normalized = str(service or "").strip().lower()
    if not normalized or any(ch in normalized for ch in "/\\.."):
        raise ValueError(f"非法的服务名：{service!r}")
    return resolve_log_dir() / RUNTIME_STATUS_DIR_NAME / f"{normalized}.json"


def write_service_status(service: str, payload: dict[str, Any]) -> Path:
    """原子写入服务运行时状态，并自动补充 pid 与更新时间。"""
    path = service_status_path(service)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = dict(payload)
    document["pid"] = os.getpid()
    document["updated_at"] = time.time()
    # 看门狗托管实例令牌：用于跨 venv 启动器 / spawn 子进程识别当前实例
    token = os.environ.get(INSTANCE_TOKEN_ENV, "").strip()
    if token:
        document["instance_token"] = token
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temp_path.write_text(
            json.dumps(document, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temp_path, path)
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass
    return path


def read_service_status(service: str) -> dict[str, Any] | None:
    """读取服务运行时状态；文件不存在、损坏或格式不正确时返回 None。"""
    try:
        path = service_status_path(service)
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_service_heartbeat(
    service: str,
    *,
    extra: dict[str, Any] | None = None,
    interval: float = CELERY_HEARTBEAT_INTERVAL_SECONDS,
) -> Path:
    """刷新服务主循环心跳：写入当前时间戳与间隔，供看门狗判断主循环是否卡死。"""
    payload = dict(extra or {})
    payload["heartbeat_at"] = time.time()
    payload["heartbeat_interval_seconds"] = float(interval)
    return write_service_status(service, payload)


def status_matches_process(
    status: dict[str, Any] | None,
    *,
    expected_pid: int | None = None,
    expected_token: str | None = None,
) -> bool:
    """判断状态文件是否属于当前托管实例。

    传 expected_token 时优先按实例令牌比对（兼容 Windows venv 启动器 / Celery spawn
    导致实际代码 PID 与托管 PID 不同的情况）；未传令牌时兼容旧逻辑按 pid 比对。
    """
    if not isinstance(status, dict):
        return False
    if expected_token:
        return status.get("instance_token") == expected_token
    return expected_pid is not None and status.get("pid") == expected_pid


def service_heartbeat_age(
    service: str,
    expected_pid: int | None = None,
    *,
    expected_token: str | None = None,
    now: float | None = None,
) -> float | None:
    """返回指定服务心跳距今秒数；文件缺失、实例不匹配或时间无效时返回 None。"""
    status = read_service_status(service)
    if not status_matches_process(
        status, expected_pid=expected_pid, expected_token=expected_token
    ):
        return None
    try:
        heartbeat_at = float(status.get("heartbeat_at"))
    except (TypeError, ValueError):
        return None
    current = time.time() if now is None else float(now)
    return max(0.0, current - heartbeat_at)


def remove_service_status(service: str, *, pid: int | None = None) -> None:
    """删除服务运行时状态文件；传入 pid 时只在文件属于该进程时删除。"""
    try:
        path = service_status_path(service)
        if pid is not None:
            current = read_service_status(service)
            if not current or current.get("pid") != pid:
                return
        path.unlink(missing_ok=True)
    except (OSError, ValueError):
        return
