import ipaddress
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Request

from app.core.config import get_settings
from app.core.timeutil import now_local
from app.models import User

logger = logging.getLogger(__name__)
# 系统日志按天写入独立文件，进程内串行追加避免并发写入交错
_WRITE_LOCK = threading.Lock()


def _system_log_dir() -> Path:
    return get_settings().log_path / "system_logs"


def _trusted_proxy_list() -> list[str]:
    return [item.strip() for item in (get_settings().trusted_proxies or "").split(",") if item.strip()]


def _is_trusted_proxy(host: str) -> bool:
    """判断直连来源是否为受信任的反向代理地址（支持单个 IP 与 CIDR）。"""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    for item in _trusted_proxy_list():
        try:
            if "/" in item:
                if address in ipaddress.ip_network(item, strict=False):
                    return True
            elif address == ipaddress.ip_address(item):
                return True
        except ValueError:
            continue
    return False


def _client_ip(request: Request) -> str:
    """仅当直连来源是受信任代理时才采信 X-Forwarded-For，避免客户端伪造来源 IP。"""
    client_host = request.client.host if request.client else ""
    if not client_host:
        return ""
    if _is_trusted_proxy(client_host):
        forwarded = request.headers.get("x-forwarded-for", "")
        first = forwarded.split(",")[0].strip() if forwarded else ""
        if first:
            try:
                return str(ipaddress.ip_address(first))
            except ValueError:
                pass
    return client_host


def write_system_log(
    user: User | None,
    action: str,
    target_type: str = "",
    detail: dict[str, Any] | None = None,
    request: Request | None = None,
) -> None:
    """写入系统操作日志；日志写入失败只记录告警，不能影响主业务请求。"""
    try:
        ip = _client_ip(request) if request is not None else ""
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "username": user.username if user else "",
            "action": action,
            "target_type": target_type,
            "detail": detail or {},
            "ip": ip,
        }
        log_dir = _system_log_dir() / now_local().strftime("%Y-%m-%d")
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        with _WRITE_LOCK:
            log_dir.mkdir(parents=True, exist_ok=True)
            path = log_dir / "system_logs.log"
            with path.open("a", encoding="utf-8") as handle:
                # 仅在退出上下文时 flush 一次，避免每次请求强制 fsync 拖慢接口
                handle.write(line)
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入系统日志失败：%s", exc)
