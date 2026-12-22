"""RADIUS 计费会话维护与序列化。

内置计费与外部计费转发成功都会调用 _upsert_radius_session：
按 Acct-Session-Id + 用户名 + NAS 匹配（无会话 ID 时按用户名 + NAS 标识），
维护 active / stopped 状态、时长、入出流量与下线原因。
"""

from __future__ import annotations

import threading
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import RadiusSession
from app.models.base import utcnow

# 计费会话创建串行锁：同一进程内避免并发首个 start/interim 包创建重复会话
_session_create_lock = threading.Lock()


def serialize_radius_session(session: RadiusSession) -> dict[str, Any]:
    return {
        "id": session.id,
        "nas_client_id": session.nas_client_id,
        "nas_name": session.nas_name or "",
        "session_id": session.session_id or "",
        "username": session.username or "",
        "nas_ip": session.nas_ip or "",
        "nas_identifier": session.nas_identifier or "",
        "calling_station_id": session.calling_station_id or "",
        "called_station_id": session.called_station_id or "",
        "framed_ip": session.framed_ip or "",
        "status": session.status,
        "started_at": session.started_at,
        "last_update_at": session.last_update_at,
        "stopped_at": session.stopped_at,
        "acct_session_time": session.acct_session_time,
        "input_octets": session.input_octets,
        "output_octets": session.output_octets,
        "terminate_cause": session.terminate_cause or "",
        "detail": session.detail or {},
    }


def _upsert_radius_session(
    db: Session,
    *,
    nas_client_id: int | None,
    nas_name: str,
    session_id: str,
    username: str,
    nas_ip: str,
    nas_identifier: str,
    calling_station_id: str,
    called_station_id: str,
    framed_ip: str,
    acct_status: str,
    acct_session_time: int | None,
    input_octets: int | None,
    output_octets: int | None,
    terminate_cause: str,
    extra_detail: dict[str, Any],
) -> RadiusSession:
    """按 Acct-Session-Id + 用户名 + NAS 维护计费会话记录。"""
    query = db.query(RadiusSession)
    if session_id:
        query = query.filter(
            RadiusSession.session_id == session_id,
            func.lower(RadiusSession.username) == (username or "").lower(),
            RadiusSession.nas_ip == (nas_ip or ""),
        )
    else:
        query = query.filter(
            func.lower(RadiusSession.username) == (username or "").lower(),
            RadiusSession.nas_ip == (nas_ip or ""),
            RadiusSession.nas_identifier == (nas_identifier or ""),
        )
    session = query.order_by(RadiusSession.id.desc()).first()
    now = utcnow()
    if session is None:
        # 进程内对「首次建会话」串行化：并发 start/interim 首包不会各自创建重复会话；
        # 拿到锁后再次查询，若已由其他线程/请求创建则直接复用其记录。
        with _session_create_lock:
            session = query.order_by(RadiusSession.id.desc()).first()
            if session is None:
                session = RadiusSession(
                    session_id=session_id or f"nas-{int(now.timestamp())}-{username or 'unknown'}",
                    username=username or "",
                    nas_ip=nas_ip or "",
                    nas_identifier=nas_identifier or "",
                )
                db.add(session)
                try:
                    # 立即 flush 发现并发冲突，避免把重复记录带到后续提交
                    db.flush()
                except IntegrityError:
                    db.rollback()
                    session = query.order_by(RadiusSession.id.desc()).first()
                    if session is None:
                        session = RadiusSession(
                            session_id=session_id or f"nas-{int(now.timestamp())}-{username or 'unknown'}",
                            username=username or "",
                            nas_ip=nas_ip or "",
                            nas_identifier=nas_identifier or "",
                        )
                        db.add(session)
    if nas_client_id is not None:
        session.nas_client_id = nas_client_id
    if nas_name:
        session.nas_name = nas_name
    if nas_identifier:
        session.nas_identifier = nas_identifier
    if calling_station_id:
        session.calling_station_id = calling_station_id
    if called_station_id:
        session.called_station_id = called_station_id
    if framed_ip:
        session.framed_ip = framed_ip
    if acct_status == "start":
        session.status = "active"
        session.started_at = session.started_at or now
        session.stopped_at = None
    elif acct_status == "interim":
        session.status = "active"
        session.started_at = session.started_at or now
        session.stopped_at = None
    elif acct_status == "stop":
        session.status = "stopped"
        session.started_at = session.started_at or now
        session.stopped_at = now
    session.last_update_at = now
    if acct_session_time is not None:
        session.acct_session_time = acct_session_time
    if input_octets is not None:
        session.input_octets = input_octets
    if output_octets is not None:
        session.output_octets = output_octets
    if terminate_cause:
        session.terminate_cause = terminate_cause
    previous_detail = session.detail if isinstance(session.detail, dict) else {}
    session.detail = {
        **previous_detail,
        "last_event": acct_status,
        "last_reported_at": now.isoformat(),
        **extra_detail,
    }
    return session
