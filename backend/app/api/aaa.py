from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import require_admin
from app.core.system_log import write_system_log
from app.models import RadiusAuditLog, RadiusPolicy, RadiusServer, User
from app.schemas import (
    RadiusAccountingIn,
    RadiusAuthTestIn,
    RadiusPolicyIn,
    RadiusServerIn,
)
from app.services.aaa_service import (
    add_audit_log,
    get_policy_list,
    get_radius_servers,
    record_accounting_event,
    save_radius_policy,
    save_radius_server,
    serialize_audit_log,
    serialize_radius_policy,
    serialize_radius_server,
)
from app.services.task_runner import dispatch_radius_auth_test

router = APIRouter(prefix="/aaa", tags=["3A认证"])


# ---------- RADIUS 服务器 ----------
@router.get("/servers")
def list_radius_servers(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    return {"items": [serialize_radius_server(item) for item in get_radius_servers(db)]}


@router.post("/servers")
def create_radius_server(
    payload: RadiusServerIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        server = save_radius_server(db, payload.model_dump())
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "aaa.server.create",
        "radius_server",
        {"id": server.id, "name": server.name, "host": server.host},
        request,
    )
    return serialize_radius_server(server)


@router.put("/servers/{server_id}")
def update_radius_server(
    server_id: int,
    payload: RadiusServerIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    server = db.get(RadiusServer, server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="RADIUS 服务器不存在")
    try:
        server = save_radius_server(db, payload.model_dump(), server=server)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "aaa.server.update",
        "radius_server",
        {"id": server.id, "name": server.name, "host": server.host},
        request,
    )
    return serialize_radius_server(server)


@router.delete("/servers/{server_id}")
def delete_radius_server(
    server_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    server = db.get(RadiusServer, server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="RADIUS 服务器不存在")
    name = server.name
    db.delete(server)
    db.commit()
    write_system_log(
        admin, "aaa.server.delete", "radius_server", {"id": server_id, "name": name}, request
    )
    return {"ok": True}


@router.post("/auth-test")
def create_radius_auth_test(
    payload: RadiusAuthTestIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """提交后台 RADIUS 认证测试，测试结果写入 AAA 审计日志。"""
    server = db.get(RadiusServer, payload.server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="RADIUS 服务器不存在")
    data = payload.model_dump()
    data.pop("server_id", None)
    pending = add_audit_log(
        db,
        event_type="auth",
        status="pending",
        username=data.get("username") or "",
        server=server,
        nas_ip=data.get("nas_ip") or "",
        nas_identifier=data.get("nas_identifier") or "",
        calling_station_id=data.get("calling_station_id") or "",
        called_station_id=data.get("called_station_id") or "",
        reply_message="已提交后台认证测试，等待 RADIUS 响应",
        detail={key: value for key, value in data.items() if key != "password"},
        created_by=admin.username,
    )
    dispatch_radius_auth_test(pending.id, server.id, data, admin.username)
    write_system_log(
        admin,
        "aaa.auth_test",
        "radius_server",
        {"server_id": server.id, "username": data.get("username")},
        request,
    )
    return {
        "ok": True,
        "pending": True,
        "log_id": pending.id,
        "message": "已提交后台认证测试，结果将在「认证审计」标签页展示",
    }


# ---------- 认证分权策略 ----------
@router.get("/policies")
def list_radius_policies(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    return {"items": [serialize_radius_policy(item) for item in get_policy_list(db)]}


@router.post("/policies")
def create_radius_policy(
    payload: RadiusPolicyIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        policy = save_radius_policy(db, payload.model_dump())
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "aaa.policy.create",
        "radius_policy",
        {"id": policy.id, "name": policy.name},
        request,
    )
    return serialize_radius_policy(policy)


@router.put("/policies/{policy_id}")
def update_radius_policy(
    policy_id: int,
    payload: RadiusPolicyIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    policy = db.get(RadiusPolicy, policy_id)
    if policy is None:
        raise HTTPException(status_code=404, detail="认证分权策略不存在")
    try:
        policy = save_radius_policy(db, payload.model_dump(), policy=policy)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "aaa.policy.update",
        "radius_policy",
        {"id": policy.id, "name": policy.name},
        request,
    )
    return serialize_radius_policy(policy)


@router.delete("/policies/{policy_id}")
def delete_radius_policy(
    policy_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    policy = db.get(RadiusPolicy, policy_id)
    if policy is None:
        raise HTTPException(status_code=404, detail="认证分权策略不存在")
    name = policy.name
    db.delete(policy)
    db.commit()
    write_system_log(
        admin, "aaa.policy.delete", "radius_policy", {"id": policy_id, "name": name}, request
    )
    return {"ok": True}


# ---------- 计费记录与审计 ----------
@router.post("/accounting")
def create_accounting_event(
    payload: RadiusAccountingIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    server = db.get(RadiusServer, payload.server_id) if payload.server_id else None
    log = record_accounting_event(
        db, payload.model_dump(), server=server, created_by=admin.username
    )
    write_system_log(
        admin,
        "aaa.accounting.record",
        "radius_audit",
        {"id": log.id, "username": payload.username, "status": payload.status},
        request,
    )
    return serialize_audit_log(log)


@router.get("/audit-logs")
def list_audit_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    event_type: str = "",
    status: str = "",
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(RadiusAuditLog)
    if q:
        term = f"%{q}%"
        query = query.filter(
            RadiusAuditLog.username.ilike(term)
            | RadiusAuditLog.server_name.ilike(term)
            | RadiusAuditLog.reply_message.ilike(term)
            | RadiusAuditLog.nas_ip.ilike(term)
        )
    if event_type:
        query = query.filter(RadiusAuditLog.event_type == event_type)
    if status:
        query = query.filter(RadiusAuditLog.status == status)
    total = query.count()
    logs = (
        query.order_by(RadiusAuditLog.created_at.desc(), RadiusAuditLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [serialize_audit_log(item) for item in logs], "total": total}
