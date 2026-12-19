"""3A 认证服务：RADIUS 客户端、认证分权策略与审计日志。"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import secrets
import socket
import struct
from typing import Any

from sqlalchemy.orm import Session

from app.core.crypto import decrypt_value, encrypt_value
from app.core.db import SessionLocal
from app.models import RadiusAuditLog, RadiusPolicy, RadiusServer
from app.models.base import utcnow

logger = logging.getLogger(__name__)

RADIUS_ACCESS_REQUEST = 1
RADIUS_ACCESS_ACCEPT = 2
RADIUS_ACCESS_REJECT = 3
RADIUS_ACCESS_CHALLENGE = 11

RADIUS_ATTR_NAMES: dict[int, str] = {
    1: "User-Name",
    2: "User-Password",
    4: "NAS-IP-Address",
    5: "NAS-Port",
    6: "Service-Type",
    7: "Framed-Protocol",
    8: "Framed-IP-Address",
    11: "Filter-Id",
    18: "Reply-Message",
    25: "Class",
    26: "Vendor-Specific",
    27: "Session-Timeout",
    28: "Idle-Timeout",
    30: "Called-Station-Id",
    31: "Calling-Station-Id",
    32: "NAS-Identifier",
    40: "Acct-Status-Type",
    44: "Acct-Session-Id",
    60: "CHAP-Challenge",
    79: "EAP-Message",
    80: "Message-Authenticator",
}


def get_radius_servers(db: Session) -> list[RadiusServer]:
    return db.query(RadiusServer).order_by(RadiusServer.id.asc()).all()


def serialize_radius_server(server: RadiusServer) -> dict[str, Any]:
    return {
        "id": server.id,
        "name": server.name,
        "host": server.host,
        "auth_port": server.auth_port,
        "acct_port": server.acct_port,
        "has_shared_secret": bool(server.shared_secret_enc),
        "timeout": server.timeout,
        "retries": server.retries,
        "enabled": bool(server.enabled),
        "description": server.description or "",
        "created_at": server.created_at,
        "updated_at": server.updated_at,
    }


def save_radius_server(
    db: Session,
    payload: dict[str, Any],
    *,
    server: RadiusServer | None = None,
) -> RadiusServer:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("请填写 RADIUS 服务器名称")
    duplicate = db.query(RadiusServer).filter(RadiusServer.name == name).first()
    if duplicate is not None and (server is None or duplicate.id != server.id):
        raise ValueError("RADIUS 服务器名称已存在")
    host = str(payload.get("host") or "").strip()
    if not host:
        raise ValueError("请填写服务器地址")
    secret = payload.get("shared_secret")
    if server is None:
        if not secret:
            raise ValueError("请填写 RADIUS 共享密钥")
        server = RadiusServer()
        server.shared_secret_enc = encrypt_value(str(secret))
        db.add(server)
    elif secret:
        server.shared_secret_enc = encrypt_value(str(secret))
    elif not server.shared_secret_enc:
        raise ValueError("请填写 RADIUS 共享密钥")
    server.name = name
    server.host = host
    server.auth_port = int(payload.get("auth_port") or 1812)
    server.acct_port = int(payload.get("acct_port") or 1813)
    server.timeout = max(1, min(int(payload.get("timeout") or 3), 60))
    server.retries = max(0, min(int(payload.get("retries") if payload.get("retries") is not None else 2), 10))
    server.enabled = bool(payload.get("enabled", True))
    server.description = str(payload.get("description") or "").strip()
    db.commit()
    db.refresh(server)
    return server


def get_policy_list(db: Session) -> list[RadiusPolicy]:
    return (
        db.query(RadiusPolicy)
        .order_by(RadiusPolicy.priority.asc(), RadiusPolicy.id.asc())
        .all()
    )


def serialize_radius_policy(policy: RadiusPolicy) -> dict[str, Any]:
    return {
        "id": policy.id,
        "name": policy.name,
        "priority": policy.priority,
        "match_type": policy.match_type,
        "match_value": policy.match_value or "",
        "action": policy.action,
        "role": policy.role,
        "scope": policy.scope or "",
        "enabled": bool(policy.enabled),
        "remark": policy.remark or "",
        "created_at": policy.created_at,
        "updated_at": policy.updated_at,
    }


def save_radius_policy(
    db: Session,
    payload: dict[str, Any],
    *,
    policy: RadiusPolicy | None = None,
) -> RadiusPolicy:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("请填写策略名称")
    duplicate = db.query(RadiusPolicy).filter(RadiusPolicy.name == name).first()
    if duplicate is not None and (policy is None or duplicate.id != policy.id):
        raise ValueError("策略名称已存在")
    match_type = str(payload.get("match_type") or "all")
    match_value = str(payload.get("match_value") or "").strip()
    if match_type in ("user", "group") and not match_value:
        raise ValueError("按用户或组匹配时必须填写匹配内容")
    if policy is None:
        policy = RadiusPolicy()
        db.add(policy)
    policy.name = name
    policy.priority = max(1, min(int(payload.get("priority") or 100), 9999))
    policy.match_type = match_type
    policy.match_value = match_value if match_type != "all" else ""
    policy.action = str(payload.get("action") or "allow")
    policy.role = str(payload.get("role") or "viewer")
    policy.scope = str(payload.get("scope") or "").strip()
    policy.enabled = bool(payload.get("enabled", True))
    policy.remark = str(payload.get("remark") or "").strip()
    db.commit()
    db.refresh(policy)
    return policy


def evaluate_authorization(
    db: Session,
    username: str,
    groups: list[str] | None = None,
) -> dict[str, Any]:
    """按优先级匹配认证分权策略，返回命中的授权结果。

    优先级数值越小越先匹配；未命中任何策略时默认拒绝并说明原因，
    避免未授权账号被默认放行。
    """
    name = (username or "").strip().casefold()
    group_names = {str(item).strip().casefold() for item in (groups or []) if str(item).strip()}
    for policy in get_policy_list(db):
        if not policy.enabled:
            continue
        matched = False
        if policy.match_type == "all":
            matched = True
        elif policy.match_type == "user":
            matched = name == str(policy.match_value or "").strip().casefold()
        elif policy.match_type == "group":
            expected = str(policy.match_value or "").strip().casefold()
            matched = bool(expected) and any(
                group == expected or group.endswith("," + expected) or group.split(",")[0] == expected
                for group in group_names
            )
        if not matched:
            continue
        return {
            "matched": True,
            "policy_id": policy.id,
            "policy_name": policy.name,
            "action": policy.action,
            "role": policy.role,
            "scope": policy.scope or "",
        }
    return {
        "matched": False,
        "policy_id": None,
        "policy_name": "",
        "action": "deny",
        "role": "",
        "scope": "",
        "reason": "未命中任何认证分权策略，默认拒绝",
    }


def _encrypt_user_password(password: str, secret: bytes, authenticator: bytes) -> bytes:
    """RFC 2865 User-Password 加密：16 字节分组异或链。"""
    raw = password.encode("utf-8")
    if len(raw) > 128:
        raw = raw[:128]
    padded = raw + b"\x00" * ((16 - len(raw) % 16) % 16)
    result = b""
    previous = authenticator
    for offset in range(0, len(padded), 16):
        block = hashlib.md5(secret + previous).digest()
        chunk = bytes(a ^ b for a, b in zip(padded[offset : offset + 16], block))
        result += chunk
        previous = chunk
    return result


def _pack_attribute(attr_type: int, value: bytes) -> bytes:
    length = len(value) + 2
    if length > 255:
        value = value[:253]
        length = 255
    return struct.pack("!BB", attr_type, length) + value


def _build_access_request(
    packet_id: int,
    authenticator: bytes,
    secret: bytes,
    payload: dict[str, Any],
) -> bytes:
    attrs = bytearray()
    attrs += _pack_attribute(1, str(payload["username"]).encode("utf-8"))
    attrs += _pack_attribute(
        2, _encrypt_user_password(str(payload["password"]), secret, authenticator)
    )
    nas_ip = str(payload.get("nas_ip") or "").strip()
    if nas_ip:
        try:
            attrs += _pack_attribute(4, ipaddress.IPv4Address(nas_ip).packed)
        except ValueError:
            pass
    if payload.get("nas_identifier"):
        attrs += _pack_attribute(32, str(payload["nas_identifier"]).encode("utf-8")[:253])
    if payload.get("calling_station_id"):
        attrs += _pack_attribute(31, str(payload["calling_station_id"]).encode("utf-8")[:253])
    if payload.get("called_station_id"):
        attrs += _pack_attribute(30, str(payload["called_station_id"]).encode("utf-8")[:253])
    length = 20 + len(attrs)
    return struct.pack("!BBH", RADIUS_ACCESS_REQUEST, packet_id & 0xFF, length) + authenticator + bytes(attrs)


def _parse_response(data: bytes, request_authenticator: bytes, secret: bytes) -> dict[str, Any]:
    if len(data) < 20:
        raise ValueError("RADIUS 响应长度不足")
    code, packet_id, length = struct.unpack("!BBH", data[:4])
    if length < 20 or length > len(data):
        raise ValueError("RADIUS 响应长度不正确")
    response_authenticator = data[4:20]
    body = data[20:length]
    expected = hashlib.md5(
        struct.pack("!BBH", code, packet_id, length) + request_authenticator + body + secret
    ).digest()
    verified = response_authenticator == expected
    attributes: list[dict[str, Any]] = []
    index = 0
    while index + 2 <= len(body):
        attr_type, attr_len = body[index], body[index + 1]
        if attr_len < 2 or index + attr_len > len(body):
            break
        value = body[index + 2 : index + attr_len]
        name = RADIUS_ATTR_NAMES.get(attr_type, f"Attr-{attr_type}")
        if attr_type == 18:
            decoded: Any = value.decode("utf-8", errors="replace")
        elif attr_type in (4, 8) and len(value) == 4:
            decoded = socket.inet_ntoa(value)
        elif attr_type in (5, 6, 7, 27, 28, 40):
            decoded = int.from_bytes(value, "big") if len(value) <= 4 else value.hex()
        elif attr_type in (2, 80):
            decoded = "<binary>"
        else:
            try:
                decoded = value.decode("utf-8")
            except UnicodeDecodeError:
                decoded = value.hex()
        attributes.append({"type": attr_type, "name": name, "value": decoded})
        index += attr_len
    return {
        "code": code,
        "identifier": packet_id,
        "authenticator_verified": verified,
        "attributes": attributes,
        "reply_message": next(
            (str(item["value"]) for item in attributes if item["name"] == "Reply-Message"),
            "",
        ),
    }


def _send_radius_packet(
    host: str, port: int, packet: bytes, timeout: int, retries: int, secret: bytes,
    request_authenticator: bytes,
) -> dict[str, Any]:
    address = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)[0]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        last_error: Exception | None = None
        attempts = max(1, retries + 1)
        for _ in range(attempts):
            try:
                sock.sendto(packet, address[4])
                data, _addr = sock.recvfrom(4096)
                return _parse_response(data, request_authenticator, secret)
            except socket.timeout as exc:
                last_error = exc
                continue
            except Exception as exc:
                last_error = exc
                continue
        if isinstance(last_error, socket.timeout):
            raise TimeoutError(f"RADIUS 服务器 {host}:{port} 响应超时")
        raise RuntimeError(f"RADIUS 请求失败：{last_error}")


def _sanitize_detail(payload: dict[str, Any]) -> dict[str, Any]:
    # 不保存明文密码
    return {key: value for key, value in payload.items() if key != "password"}


def add_audit_log(
    db: Session,
    *,
    event_type: str,
    status: str,
    username: str = "",
    server: RadiusServer | None = None,
    server_name: str = "",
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
        server_id=server.id if server is not None else None,
        server_name=server.name if server is not None else server_name,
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
        "server_id": log.server_id,
        "server_name": log.server_name or "",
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
    }


def _execute_radius_auth(
    db: Session, server: RadiusServer, payload: dict[str, Any]
) -> dict[str, Any]:
    """发送 RADIUS Access-Request 并计算授权结果（不写审计日志）。"""
    username = str(payload.get("username") or "").strip()
    if not server.enabled:
        return {
            "ok": False,
            "status": "error",
            "reply_code": None,
            "reply_message": "RADIUS 服务器已停用",
            "authorization": None,
            "attributes": [],
            "authenticator_verified": False,
        }
    try:
        secret = decrypt_value(server.shared_secret_enc)
    except Exception:
        return {
            "ok": False,
            "status": "error",
            "reply_code": None,
            "reply_message": "RADIUS 共享密钥解密失败，请重新保存服务器配置",
            "authorization": None,
            "attributes": [],
            "authenticator_verified": False,
        }
    secret_bytes = secret.encode("utf-8")
    request_authenticator = secrets.token_bytes(16)
    packet_id = secrets.randbelow(256)
    try:
        packet = _build_access_request(packet_id, request_authenticator, secret_bytes, payload)
        response = _send_radius_packet(
            server.host,
            server.auth_port,
            packet,
            max(1, int(server.timeout or 3)),
            max(0, int(server.retries or 0)),
            secret_bytes,
            request_authenticator,
        )
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "reply_code": None,
            "reply_message": str(exc),
            "authorization": None,
            "attributes": [],
            "authenticator_verified": False,
        }
    code = int(response["code"])
    reply_message = str(response.get("reply_message") or "")
    if code == RADIUS_ACCESS_ACCEPT:
        status = "accept"
        groups = payload.get("groups")
        if isinstance(groups, str):
            groups = [
                item.strip()
                for item in groups.replace("，", ",").split(",")
                if item.strip()
            ]
        authorization = evaluate_authorization(db, username, groups or [])
        if authorization.get("action") != "allow":
            # RADIUS 认证通过但分权策略拒绝时，按未授权记录并返回拒绝
            status = "reject"
            reply_message = authorization.get("reason") or "认证分权策略拒绝该账号访问"
            ok = False
        else:
            ok = True
    elif code == RADIUS_ACCESS_REJECT:
        status = "reject"
        ok = False
        authorization = evaluate_authorization(db, username, [])
        reply_message = reply_message or "RADIUS 认证拒绝"
    elif code == RADIUS_ACCESS_CHALLENGE:
        status = "challenge"
        ok = False
        authorization = None
        reply_message = reply_message or "RADIUS 服务器要求进一步挑战认证"
    else:
        status = "error"
        ok = False
        authorization = None
        reply_message = reply_message or f"未知 RADIUS 响应码：{code}"
    return {
        "ok": ok,
        "status": status,
        "reply_code": code,
        "reply_message": reply_message,
        "authorization": authorization,
        "attributes": response.get("attributes", []),
        "authenticator_verified": bool(response.get("authenticator_verified")),
    }


def authenticate_with_radius(
    db: Session,
    server: RadiusServer,
    payload: dict[str, Any],
    *,
    created_by: str = "",
) -> dict[str, Any]:
    """向 RADIUS 服务器发送 Access-Request 并按分权策略返回授权结果。"""
    username = str(payload.get("username") or "").strip()
    result = _execute_radius_auth(db, server, payload)
    detail = _sanitize_detail(payload)
    detail["radius_attributes"] = result.get("attributes", [])
    detail["authenticator_verified"] = bool(result.get("authenticator_verified"))
    add_audit_log(
        db,
        event_type="auth",
        status=result["status"],
        username=username,
        server=server,
        reply_code=result.get("reply_code"),
        reply_message=result.get("reply_message") or "",
        nas_ip=str(payload.get("nas_ip") or ""),
        nas_identifier=str(payload.get("nas_identifier") or ""),
        calling_station_id=str(payload.get("calling_station_id") or ""),
        called_station_id=str(payload.get("called_station_id") or ""),
        detail={**detail, "authorization": result.get("authorization")},
        created_by=created_by,
    )
    return {
        "ok": result["ok"],
        "status": result["status"],
        "reply_code": result.get("reply_code"),
        "reply_message": result.get("reply_message") or "",
        "authorization": result.get("authorization"),
        "attributes": result.get("attributes", []),
    }


def run_radius_auth_test(
    log_id: int,
    server_id: int,
    payload: dict[str, Any],
    created_by: str = "",
) -> None:
    """后台执行 RADIUS 认证测试并回写预创建的待处理审计日志。"""
    db = SessionLocal()
    try:
        log = db.get(RadiusAuditLog, log_id)
        server = db.get(RadiusServer, server_id)
        if log is None:
            return
        if server is None:
            log.status = "error"
            log.reply_message = "RADIUS 服务器不存在或已被删除"
            db.commit()
            return
        try:
            result = _execute_radius_auth(db, server, payload)
        except Exception as exc:
            logger.exception("执行 RADIUS 认证测试失败: %s", log_id)
            result = {
                "ok": False,
                "status": "error",
                "reply_code": None,
                "reply_message": str(exc),
                "authorization": None,
                "attributes": [],
                "authenticator_verified": False,
            }
        detail = log.detail if isinstance(log.detail, dict) else {}
        detail = {**detail, **_sanitize_detail(payload)}
        detail["radius_attributes"] = result.get("attributes", [])
        detail["authenticator_verified"] = bool(result.get("authenticator_verified"))
        detail["authorization"] = result.get("authorization")
        log.status = str(result.get("status") or "error")
        log.reply_code = result.get("reply_code")
        log.reply_message = str(result.get("reply_message") or "")
        log.detail = detail
        log.created_by = created_by or log.created_by or ""
        db.commit()
    finally:
        db.close()


def record_accounting_event(
    db: Session,
    payload: dict[str, Any],
    *,
    server: RadiusServer | None = None,
    created_by: str = "",
) -> RadiusAuditLog:
    status_labels = {"start": "计费开始", "interim": "计费更新", "stop": "计费停止"}
    acct_status = str(payload.get("status") or "start")
    detail = {
        "acct_status_type": acct_status,
        "acct_status_label": status_labels.get(acct_status, acct_status),
        **(payload.get("detail") or {}),
    }
    # 计费事件若指定了服务器则关联服务器名称，否则作为通用 AAA 计费记录
    return add_audit_log(
        db,
        event_type="accounting",
        status="success",
        username=str(payload.get("username") or ""),
        server=server,
        server_name=server.name if server is not None else "",
        reply_message=status_labels.get(acct_status, acct_status),
        nas_ip=str(payload.get("nas_ip") or ""),
        session_id=str(payload.get("session_id") or ""),
        calling_station_id=str(payload.get("calling_station_id") or ""),
        called_station_id=str(payload.get("called_station_id") or ""),
        detail=detail,
        created_by=created_by,
    )


def record_platform_login_audit(
    db: Session,
    username: str,
    success: bool,
    message: str = "",
) -> None:
    """把平台登录结果写入 AAA 审计日志，便于统一查看认证审计。"""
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
