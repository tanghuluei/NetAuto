"""RADIUS 审计日志与后台认证测试回写。

- 认证 / 授权、计费、平台登录审计统一写入 radius_audit_logs；
- 后台认证测试先创建 pending 审计日志，任务执行期间刷新 heartbeat_at，
  完成后仅在记录仍为 pending 时回写结果，避免覆盖僵尸回收后的 error 状态；
- 支持模拟测试（simulate）与真实 UDP 测试（udp）两种模式，后者在 auth_test 模块实现。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.models import RadiusAuditLog, RadiusNasClient
from app.radius.auth import simulate_radius_auth

logger = logging.getLogger(__name__)


def add_audit_log(
    db: Session,
    *,
    event_type: str,
    status: str,
    username: str = "",
    nas_client_id: int | None = None,
    nas_name: str = "",
    reply_code: int | None = None,
    reply_message: str = "",
    nas_ip: str = "",
    nas_identifier: str = "",
    calling_station_id: str = "",
    called_station_id: str = "",
    session_id: str = "",
    detail: dict[str, Any] | None = None,
    created_by: str = "",
    commit: bool = True,
) -> RadiusAuditLog:
    log = RadiusAuditLog(
        nas_client_id=nas_client_id,
        nas_name=nas_name or "",
        username=username or "",
        event_type=event_type,
        status=status,
        reply_code=reply_code,
        reply_message=reply_message or "",
        nas_ip=nas_ip or "",
        nas_identifier=nas_identifier or "",
        calling_station_id=calling_station_id or "",
        called_station_id=called_station_id or "",
        session_id=session_id or "",
        detail=detail or {},
        created_by=created_by or "",
    )
    db.add(log)
    if commit:
        db.commit()
        db.refresh(log)
    else:
        db.flush()
    return log


def serialize_audit_log(log: RadiusAuditLog) -> dict[str, Any]:
    return {
        "id": log.id,
        "nas_client_id": log.nas_client_id,
        "nas_name": log.nas_name or "",
        "username": log.username or "",
        "event_type": log.event_type,
        "status": log.status,
        "reply_code": log.reply_code,
        "reply_message": log.reply_message or "",
        "nas_ip": log.nas_ip or "",
        "nas_identifier": log.nas_identifier or "",
        "calling_station_id": log.calling_station_id or "",
        "called_station_id": log.called_station_id or "",
        "session_id": log.session_id or "",
        "detail": log.detail or {},
        "created_by": log.created_by or "",
        "created_at": log.created_at,
        "heartbeat_at": log.heartbeat_at,
    }


def _sanitize_detail(payload: dict[str, Any]) -> dict[str, Any]:
    # 不保存明文密码
    return {key: value for key, value in payload.items() if key != "password"}


def run_radius_auth_test(
    log_id: int,
    payload: dict[str, Any],
    created_by: str = "",
) -> None:
    """后台执行认证测试（模拟或真实 UDP）并回写预创建的待处理审计日志。"""
    from app.services.task_heartbeat import TaskHeartbeat

    db = SessionLocal()
    heartbeat: TaskHeartbeat | None = None
    try:
        log = db.get(RadiusAuditLog, log_id)
        if log is None:
            return
        # 认证测试记录创建即 pending，执行期间刷新心跳，僵尸回收按心跳判断是否仍存活
        heartbeat = TaskHeartbeat(RadiusAuditLog, log_id, statuses=("pending", "running"))
        heartbeat.start()
        try:
            if str(payload.get("test_mode") or "simulate") == "udp":
                from app.radius.auth_test import run_udp_auth_test

                result = run_udp_auth_test(db, payload)
            else:
                result = simulate_radius_auth(db, payload)
        except Exception as exc:
            logger.exception("执行 RADIUS 认证测试失败: %s", log_id)
            result = {
                "ok": False,
                "status": "error",
                "reply_code": None,
                "reply_message": str(exc),
                "auth_source": "",
                "username": str(payload.get("username") or ""),
                "groups": [],
                "authorization": None,
                "reply_attributes": [],
            }
        nas_client_id = payload.get("nas_client_id")
        nas_client: RadiusNasClient | None = None
        if nas_client_id:
            try:
                nas_client = db.get(RadiusNasClient, int(nas_client_id))
            except (TypeError, ValueError):
                nas_client = None
        existing = log.detail if isinstance(log.detail, dict) else {}
        detail = {
            **existing,
            "simulated": str(payload.get("test_mode") or "simulate") != "udp",
            "test_mode": str(payload.get("test_mode") or "simulate"),
            "udp_test": bool(result.get("udp_test")),
            "request": _sanitize_detail(payload),
            "auth_source": result.get("auth_source") or "",
            "groups": result.get("groups") or [],
            "authorization": result.get("authorization"),
            "reply_attributes": result.get("reply_attributes") or [],
            "vendor": result.get("vendor") or "",
        }
        for key in ("target", "latency_ms", "reply_attributes_raw"):
            if key in result:
                detail[key] = result[key]
        # 迟到的认证测试结果不覆盖已被僵尸回收为 error 的记录
        db.query(RadiusAuditLog).filter(
            RadiusAuditLog.id == log_id,
            RadiusAuditLog.status == "pending",
        ).update(
            {
                RadiusAuditLog.nas_client_id: (
                    nas_client.id if nas_client is not None else None
                ),
                RadiusAuditLog.nas_name: nas_client.name if nas_client is not None else "",
                RadiusAuditLog.status: str(result.get("status") or "error"),
                RadiusAuditLog.reply_code: result.get("reply_code"),
                RadiusAuditLog.reply_message: str(result.get("reply_message") or ""),
                RadiusAuditLog.detail: detail,
                RadiusAuditLog.created_by: created_by or log.created_by or "",
            },
            synchronize_session=False,
        )
        db.commit()
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        db.close()


def record_platform_login_audit(
    db: Session,
    username: str,
    success: bool,
    message: str = "",
) -> None:
    """把平台登录结果写入 RADIUS 审计日志，便于统一查看认证审计。"""
    try:
        add_audit_log(
            db,
            event_type="platform",
            status="success" if success else "failed",
            username=username,
            reply_message=message,
            detail={"source": "platform"},
            created_by=username,
        )
    except Exception:
        # 审计日志写入失败不影响登录主流程
        db.rollback()
