"""服务本地运行时状态文件。

独立服务（文件服务器、RADIUS）在启动并成功监听后，把实际监听地址 / 端口写入
logs/.runtime/<服务名>.json，供本地看门狗在不连接数据库与 Redis 的前提下做端口健康检查。
文件采用“临时文件 + 原子替换”写入，避免看门狗读到半截 JSON。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

RUNTIME_STATUS_DIR_NAME = ".runtime"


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
