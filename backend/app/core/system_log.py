import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Request

from app.core.config import get_settings
from app.core.log_setup import (
    SYSTEM_LOG_DIR_NAME,
    SYSTEM_LOG_FILENAME,
    prepend_file_text,
)
from app.core.proxy import resolve_client_ip
from app.models import User

logger = logging.getLogger(__name__)


def _system_log_dir() -> Path:
    return get_settings().log_path / SYSTEM_LOG_DIR_NAME


def _client_ip(request: Request) -> str:
    """解析系统日志来源 IP：仅当直连来源是受信任代理时才采信 X-Forwarded-For。"""
    return resolve_client_ip(request)


def write_system_log(
    user: User | None,
    action: str,
    target_type: str = "",
    detail: dict[str, Any] | None = None,
    request: Request | None = None,
    *,
    username: str | None = None,
) -> None:
    """写入系统操作日志；日志写入失败只记录告警，不能影响主业务请求。

    user 为空时可通过 username 记录登录表单中输入的用户名（例如登录失败尚未匹配到账号），
    避免失败登录日志丢失尝试登录的账号信息。
    """
    try:
        ip = _client_ip(request) if request is not None else ""
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "username": (user.username if user else (username or "")).strip(),
            "action": action,
            "target_type": target_type,
            "detail": detail or {},
            "ip": ip,
        }
        log_dir = _system_log_dir()
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        log_dir.mkdir(parents=True, exist_ok=True)
        # 系统日志统一写入 logs/system.log/system_logs.log；最新记录放在文件最上方，
        # 写入内部带进程间锁与原子替换，避免并发交错
        prepend_file_text(log_dir / SYSTEM_LOG_FILENAME, line)
        # 系统日志写入的是文件而非数据库，这里显式发布系统日志主题供 SSE 实时刷新
        from app.core.realtime import publish_realtime

        publish_realtime("system_logs", {"action": action, "target_type": target_type})
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入系统日志失败：%s", exc)
