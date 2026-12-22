from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import require_admin
from app.core.system_log import write_system_log
from app.models import (
    RadiusAuditLog,
    RadiusExternalServer,
    RadiusNasClient,
    RadiusPolicy,
    RadiusSession,
    User,
)
from app.schemas import (
    RadiusAuthTestIn,
    RadiusBuiltinConfigIn,
    RadiusExternalServerIn,
    RadiusFailoverConfigIn,
    RadiusNasClientIn,
    RadiusPolicyIn,
)
from app.services.radius_service import (
    _sanitize_detail,
    add_audit_log,
    get_policy_list,
    get_radius_runtime_status,
    get_radius_external_servers,
    get_radius_nas_clients,
    save_radius_builtin_config,
    save_radius_external_server,
    save_radius_failover_config,
    save_radius_nas_client,
    save_radius_policy,
    serialize_audit_log,
    serialize_radius_builtin_config,
    serialize_radius_external_server,
    serialize_radius_failover_config,
    serialize_radius_nas_client,
    serialize_radius_policy,
    serialize_radius_session,
)
from app.services.task_runner import (
    dispatch_radius_auth_test,
    dispatch_radius_external_probe,
)

router = APIRouter(prefix="/radius", tags=["服务器管理-内置 RADIUS / 外部 RADIUS"])


# ---------- 内置 RADIUS 配置 ----------
@router.get("/builtin-config")
def read_radius_builtin_config(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    return serialize_radius_builtin_config(db)


@router.put("/builtin-config")
def update_radius_builtin_config(
    payload: RadiusBuiltinConfigIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        save_radius_builtin_config(db, payload.model_dump(), admin.username)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "server_manage.radius.builtin.update",
        "radius_builtin_config",
        {
            "enabled": payload.enabled,
            "bind_host": payload.bind_host,
            "auth_port": payload.auth_port,
            "acct_port": payload.acct_port,
            "default_vendor": payload.default_vendor,
            "allow_local": payload.allow_local,
            "allow_ldap": payload.allow_ldap,
            "auth_order": payload.auth_order,
            "default_secret_changed": bool((payload.default_secret or "").strip()),
        },
        request,
    )
    return serialize_radius_builtin_config(db)


# ---------- RADIUS 主备路由与外部心跳配置 ----------
@router.get("/failover-config")
def read_radius_failover_config(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    return serialize_radius_failover_config(db)


@router.put("/failover-config")
def update_radius_failover_config(
    payload: RadiusFailoverConfigIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        save_radius_failover_config(db, payload.model_dump(), admin.username)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "server_manage.radius.failover.update",
        "radius_routing_config",
        {
            "primary_source": payload.primary_source,
            "probe_interval_seconds": payload.probe_interval_seconds,
            "probe_timeout_seconds": payload.probe_timeout_seconds,
            "proxy_timeout_seconds": payload.proxy_timeout_seconds,
            "proxy_total_timeout_seconds": payload.proxy_total_timeout_seconds,
            "proxy_source_ip": payload.proxy_source_ip,
        },
        request,
    )
    return serialize_radius_failover_config(db)


# ---------- RADIUS 服务运行时状态与指标 ----------
@router.get("/runtime-status")
def read_radius_runtime_status(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    """返回独立 RADIUS 服务进程在线状态、已生效监听配置与认证 / 计费运行指标。"""
    return get_radius_runtime_status(db)


# ---------- 外部 RADIUS 服务器 ----------
@router.get("/external-servers")
def list_radius_external_servers(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    return {
        "items": [
            serialize_radius_external_server(item)
            for item in get_radius_external_servers(db)
        ]
    }


@router.post("/external-servers")
def create_radius_external_server(
    payload: RadiusExternalServerIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        server = save_radius_external_server(db, payload.model_dump())
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "server_manage.radius.external_server.create",
        "radius_external_server",
        {
            "id": server.id,
            "name": server.name,
            "host": server.host,
            "auth_port": server.auth_port,
            "acct_port": server.acct_port,
            "priority": server.priority,
        },
        request,
    )
    return serialize_radius_external_server(server)


@router.put("/external-servers/{server_id}")
def update_radius_external_server(
    server_id: int,
    payload: RadiusExternalServerIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    server = db.get(RadiusExternalServer, server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="外部 RADIUS 服务器不存在")
    try:
        server = save_radius_external_server(db, payload.model_dump(), server=server)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "server_manage.radius.external_server.update",
        "radius_external_server",
        {
            "id": server.id,
            "name": server.name,
            "host": server.host,
            "auth_port": server.auth_port,
            "acct_port": server.acct_port,
            "priority": server.priority,
        },
        request,
    )
    return serialize_radius_external_server(server)


@router.delete("/external-servers/{server_id}")
def delete_radius_external_server(
    server_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    server = db.get(RadiusExternalServer, server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="外部 RADIUS 服务器不存在")
    name = server.name
    db.delete(server)
    db.commit()
    write_system_log(
        admin,
        "server_manage.radius.external_server.delete",
        "radius_external_server",
        {"id": server_id, "name": name},
        request,
    )
    return {"ok": True}


@router.post("/external-servers/{server_id}/probe")
def probe_radius_external_server_api(
    server_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """提交后台主动 UDP 心跳探测，探测结果写回外部服务器在线状态与心跳时间。"""
    server = db.get(RadiusExternalServer, server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="外部 RADIUS 服务器不存在")
    dispatch_radius_external_probe(server.id)
    write_system_log(
        admin,
        "server_manage.radius.external_server.probe",
        "radius_external_server",
        {"id": server.id, "name": server.name, "host": server.host},
        request,
    )
    return {
        "ok": True,
        "pending": True,
        "message": "已提交后台心跳探测，稍后刷新查看在线状态与心跳结果",
    }


# ---------- NAS 客户端（独立密钥 + 厂商） ----------
@router.get("/nas-clients")
def list_radius_nas_clients(
    _: User = Depends(require_admin), db: Session = Depends(get_db)
):
    return {
        "items": [
            serialize_radius_nas_client(item) for item in get_radius_nas_clients(db)
        ]
    }


@router.post("/nas-clients")
def create_radius_nas_client(
    payload: RadiusNasClientIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        client = save_radius_nas_client(db, payload.model_dump())
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "server_manage.radius.nas_client.create",
        "radius_nas_client",
        {
            "id": client.id,
            "name": client.name,
            "ip_cidr": client.ip_cidr,
            "vendor": client.vendor,
        },
        request,
    )
    return serialize_radius_nas_client(client)


@router.put("/nas-clients/{client_id}")
def update_radius_nas_client(
    client_id: int,
    payload: RadiusNasClientIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    client = db.get(RadiusNasClient, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="NAS 客户端不存在")
    try:
        client = save_radius_nas_client(db, payload.model_dump(), client=client)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "server_manage.radius.nas_client.update",
        "radius_nas_client",
        {
            "id": client.id,
            "name": client.name,
            "ip_cidr": client.ip_cidr,
            "vendor": client.vendor,
        },
        request,
    )
    return serialize_radius_nas_client(client)


@router.delete("/nas-clients/{client_id}")
def delete_radius_nas_client(
    client_id: int,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    client = db.get(RadiusNasClient, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="NAS 客户端不存在")
    name = client.name
    db.delete(client)
    db.commit()
    write_system_log(
        admin,
        "server_manage.radius.nas_client.delete",
        "radius_nas_client",
        {"id": client_id, "name": name},
        request,
    )
    return {"ok": True}


# ---------- 后台认证测试 ----------
@router.post("/auth-test")
def create_radius_auth_test(
    payload: RadiusAuthTestIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """提交后台认证测试：simulate 复用内置认证逻辑，udp 通过真实 UDP 验证监听端口与主备链路。"""
    client: RadiusNasClient | None = None
    if payload.nas_client_id is not None:
        client = db.get(RadiusNasClient, payload.nas_client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="NAS 客户端不存在")
    data = payload.model_dump()
    test_mode = str(data.get("test_mode") or "simulate")
    pending_message = (
        "已提交后台真实 UDP 认证测试，等待 RADIUS 服务响应"
        if test_mode == "udp"
        else "已提交后台模拟认证测试，等待认证 / 授权结果"
    )
    pending = add_audit_log(
        db,
        event_type="auth",
        status="pending",
        username=data.get("username") or "",
        nas_client_id=client.id if client is not None else None,
        nas_name=client.name if client is not None else "",
        nas_ip=data.get("nas_ip") or "",
        nas_identifier=data.get("nas_identifier") or "",
        calling_station_id=data.get("calling_station_id") or "",
        called_station_id=data.get("called_station_id") or "",
        reply_message=pending_message,
        detail={
            "simulated": test_mode != "udp",
            "test_mode": test_mode,
            "request": _sanitize_detail(data),
        },
        created_by=admin.username,
    )
    dispatch_radius_auth_test(pending.id, data, admin.username)
    write_system_log(
        admin,
        "server_manage.radius.auth_test",
        "radius_builtin_config",
        {
            "log_id": pending.id,
            "username": data.get("username"),
            "nas_client_id": payload.nas_client_id,
            "test_mode": test_mode,
        },
        request,
    )
    return {
        "ok": True,
        "pending": True,
        "log_id": pending.id,
        "test_mode": test_mode,
        "message": pending_message + "，结果将在「审计日志」标签页展示",
    }


# ---------- 授权策略 ----------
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
        "server_manage.radius.policy.create",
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
        raise HTTPException(status_code=404, detail="授权策略不存在")
    try:
        policy = save_radius_policy(db, payload.model_dump(), policy=policy)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_system_log(
        admin,
        "server_manage.radius.policy.update",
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
        raise HTTPException(status_code=404, detail="授权策略不存在")
    name = policy.name
    db.delete(policy)
    db.commit()
    write_system_log(
        admin,
        "server_manage.radius.policy.delete",
        "radius_policy",
        {"id": policy_id, "name": name},
        request,
    )
    return {"ok": True}


# ---------- 计费会话与审计日志 ----------
@router.get("/sessions")
def list_radius_sessions(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    q: str = "",
    status: str = "",
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(RadiusSession)
    if q:
        term = f"%{q}%"
        query = query.filter(
            RadiusSession.username.ilike(term)
            | RadiusSession.session_id.ilike(term)
            | RadiusSession.nas_name.ilike(term)
            | RadiusSession.nas_ip.ilike(term)
            | RadiusSession.calling_station_id.ilike(term)
            | RadiusSession.framed_ip.ilike(term)
        )
    if status:
        query = query.filter(RadiusSession.status == status)
    total = query.count()
    sessions = (
        query.order_by(RadiusSession.last_update_at.desc(), RadiusSession.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {"items": [serialize_radius_session(item) for item in sessions], "total": total}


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
            | RadiusAuditLog.nas_name.ilike(term)
            | RadiusAuditLog.reply_message.ilike(term)
            | RadiusAuditLog.nas_ip.ilike(term)
            | RadiusAuditLog.session_id.ilike(term)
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
