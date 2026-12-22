"""RADIUS 运行时状态心跳与指标读写。

独立 RADIUS 服务进程按固定间隔写入 radius_runtime_states（单行 id=1）：
- 心跳时间、进程 PID、监听地址与端口；
- 已生效的监听配置哈希、最近热重载时间与错误；
- 认证 / 计费请求计数、去重命中与限流丢弃等运行指标，供管理页面展示。
管理页面超过 RUNTIME_ONLINE_SECONDS 未看到心跳即判定服务离线。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models import RadiusRuntimeState
from app.models.base import utcnow
from app.radius.constants import (
    RADIUS_RUNTIME_METRIC_DEFAULTS,
    RUNTIME_ONLINE_SECONDS,
)


def _as_utc(value: datetime | None) -> datetime | None:
    """把数据库读出的时间统一转换为带 UTC 时区的 datetime，便于时间差计算。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def get_radius_runtime_status(db: Session) -> dict[str, Any]:
    """返回 RADIUS 服务运行状态、已生效监听配置与请求指标。"""
    state = db.get(RadiusRuntimeState, 1)
    now = utcnow()
    metrics = {key: 0 for key in RADIUS_RUNTIME_METRIC_DEFAULTS}
    if state is None:
        return {
            "online": False,
            "message": "未检测到 RADIUS 服务进程心跳，请确认独立 RADIUS 服务进程已启动",
            "hostname": "",
            "pid": 0,
            "bind_host": "",
            "auth_port": 0,
            "acct_port": 0,
            "started_at": None,
            "heartbeat_at": None,
            "listen_config_hash": "",
            "config_reloaded_at": None,
            "last_reload_error": "",
            **metrics,
        }
    heartbeat = _as_utc(state.heartbeat_at)
    online = bool(
        heartbeat is not None
        and (now - heartbeat).total_seconds() <= RUNTIME_ONLINE_SECONDS
    )
    if online:
        message = "RADIUS 服务运行中"
    elif heartbeat is None:
        message = "RADIUS 服务已停止（无有效心跳）"
    else:
        message = "RADIUS 服务心跳超时，请确认独立 RADIUS 服务进程正在运行"
    for key in RADIUS_RUNTIME_METRIC_DEFAULTS:
        # 旧版本地库补列后可能存在空值，按默认值补齐
        metrics[key] = _safe_int(getattr(state, key, 0))
    return {
        "online": online,
        "message": message,
        "hostname": state.hostname or "",
        "pid": state.pid or 0,
        "bind_host": state.bind_host or "",
        "auth_port": state.auth_port or 0,
        "acct_port": state.acct_port or 0,
        "started_at": state.started_at,
        "heartbeat_at": state.heartbeat_at,
        "listen_config_hash": state.listen_config_hash or "",
        "config_reloaded_at": state.config_reloaded_at,
        "last_reload_error": state.last_reload_error or "",
        **metrics,
    }


def update_radius_runtime_state(
    db: Session,
    *,
    instance_id: str,
    hostname: str,
    pid: int,
    auth_port: int,
    acct_port: int,
    started_at: datetime | None,
    bind_host: str = "",
    listen_config_hash: str = "",
    config_reloaded_at: datetime | None = None,
    last_reload_error: str = "",
    auth_requests: int = 0,
    auth_accepts: int = 0,
    auth_rejects: int = 0,
    auth_challenges: int = 0,
    auth_errors: int = 0,
    acct_requests: int = 0,
    acct_accepts: int = 0,
    acct_errors: int = 0,
    dedup_hits: int = 0,
    dropped_rate_limit: int = 0,
    dropped_overload: int = 0,
) -> None:
    """独立 RADIUS 服务进程定期写入心跳、监听配置摘要与请求指标。"""
    state = db.get(RadiusRuntimeState, 1)
    now = utcnow()
    if state is None:
        state = RadiusRuntimeState(id=1)
        db.add(state)
    state.instance_id = instance_id or ""
    state.hostname = hostname or ""
    state.pid = int(pid or 0)
    state.bind_host = str(bind_host or "")
    state.auth_port = int(auth_port or 0)
    state.acct_port = int(acct_port or 0)
    state.started_at = started_at
    state.heartbeat_at = now
    state.listen_config_hash = str(listen_config_hash or "")
    state.config_reloaded_at = config_reloaded_at
    state.last_reload_error = str(last_reload_error or "")
    state.auth_requests = int(auth_requests)
    state.auth_accepts = int(auth_accepts)
    state.auth_rejects = int(auth_rejects)
    state.auth_challenges = int(auth_challenges)
    state.auth_errors = int(auth_errors)
    state.acct_requests = int(acct_requests)
    state.acct_accepts = int(acct_accepts)
    state.acct_errors = int(acct_errors)
    state.dedup_hits = int(dedup_hits)
    state.dropped_rate_limit = int(dropped_rate_limit)
    state.dropped_overload = int(dropped_overload)
    state.updated_at = now
    db.commit()


def mark_radius_runtime_stopped(db: Session, instance_id: str = "") -> None:
    """停机时清除心跳时间；仅匹配当前实例才清除，避免重启时新实例心跳被误清。"""
    state = db.get(RadiusRuntimeState, 1)
    if state is None:
        return
    if instance_id and state.instance_id and state.instance_id != instance_id:
        return
    state.heartbeat_at = None
    state.updated_at = utcnow()
    db.commit()
