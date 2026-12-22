"""内置 RADIUS 认证（Access-Request）处理。

流程：解析报文 → 匹配 NAS 共享密钥 → 校验 Message-Authenticator → 解密 PAP 密码 →
本地 / AD 认证 → 授权策略评估 → 生成 Access-Accept / Reject 并写审计日志。
内置账号使用不可逆密码哈希，因此只支持 PAP；CHAP / EAP 由外部 RADIUS 处理。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.models import RadiusAuditLog  # noqa: F401 - 保留类型/兼容导入
from app.radius.audit import add_audit_log
from app.radius.auth import authenticate_radius_user, evaluate_authorization
from app.radius.config import resolve_radius_nas
from app.radius.constants import (
    ATTR_CALLED_STATION_ID,
    ATTR_CALLING_STATION_ID,
    ATTR_CHAP_PASSWORD,
    ATTR_MESSAGE_AUTHENTICATOR,
    ATTR_NAS_IDENTIFIER,
    ATTR_NAS_IP_ADDRESS,
    ATTR_REPLY_MESSAGE,
    ATTR_USER_NAME,
    ATTR_USER_PASSWORD,
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_REJECT,
    RADIUS_ACCESS_REQUEST,
)
from app.radius.protocol import (
    RadiusProtocolError,
    all_attributes,
    build_authorization_attributes,
    build_response_packet,
    decode_ipaddr,
    decode_string,
    decrypt_user_password,
    describe_attributes,
    first_attribute,
    pack_string,
    parse_packet,
    verify_message_authenticator,
)
from app.services.ldap_service import get_ad_user_groups


def _reject_response(
    packet: dict[str, Any], secret: bytes, message: str, include_ma: bool
) -> bytes:
    return build_response_packet(
        RADIUS_ACCESS_REJECT,
        packet["identifier"],
        packet["authenticator"],
        secret,
        [pack_string(ATTR_REPLY_MESSAGE, message)],
        include_message_authenticator=include_ma,
    )


def handle_builtin_radius_access_request(
    db: Session,
    raw: bytes,
    source_ip: str = "",
    route_info: dict[str, Any] | None = None,
) -> bytes | None:
    """内置 RADIUS 处理 Access-Request：认证 -> 授权策略 -> 生成 Accept / Reject 响应并写审计日志。"""
    route_detail = {**(route_info or {}), "backend": "builtin"}
    try:
        packet = parse_packet(raw)
    except RadiusProtocolError as exc:
        add_audit_log(
            db,
            event_type="auth",
            status="error",
            reply_message=f"RADIUS 报文格式错误：{exc}",
            nas_ip=source_ip or "",
            detail={"source_ip": source_ip, "error": str(exc), **route_detail},
            created_by="radius-server",
        )
        return None
    if packet["code"] != RADIUS_ACCESS_REQUEST:
        return None

    username = decode_string(first_attribute(packet, ATTR_USER_NAME)).strip()
    nas_ip_attr = decode_ipaddr(first_attribute(packet, ATTR_NAS_IP_ADDRESS))
    nas_ip = nas_ip_attr or source_ip or ""
    nas_identifier = decode_string(first_attribute(packet, ATTR_NAS_IDENTIFIER)).strip()
    calling_station_id = decode_string(
        first_attribute(packet, ATTR_CALLING_STATION_ID)
    ).strip()
    called_station_id = decode_string(
        first_attribute(packet, ATTR_CALLED_STATION_ID)
    ).strip()
    ma_present = bool(all_attributes(packet, ATTR_MESSAGE_AUTHENTICATOR))
    resolved_nas = resolve_radius_nas(db, source_ip, nas_ip)
    config = resolved_nas["config"]
    nas_client_id = resolved_nas["nas_client_id"]
    nas_name = resolved_nas["nas_name"]
    vendor = resolved_nas["vendor"]
    secret = resolved_nas["secret"]
    base_detail: dict[str, Any] = {
        "source_ip": source_ip,
        "nas_ip_attr": nas_ip_attr,
        "nas_identifier": nas_identifier,
        "nas_client_id": nas_client_id,
        "nas_name": nas_name,
        "vendor": vendor,
        "secret_source": resolved_nas["secret_source"],
        "message_authenticator": ma_present,
        "request_attributes": describe_attributes(packet),
        **route_detail,
    }

    def write_log(
        status: str,
        code: int | None,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        add_audit_log(
            db,
            event_type="auth",
            status=status,
            username=username,
            nas_client_id=nas_client_id,
            nas_name=nas_name,
            reply_code=code,
            reply_message=message,
            nas_ip=nas_ip,
            nas_identifier=nas_identifier,
            calling_station_id=calling_station_id,
            called_station_id=called_station_id,
            detail={**base_detail, **(extra or {})},
            created_by="radius-server",
        )

    if not secret:
        write_log(
            "error",
            None,
            "未匹配到可用共享密钥（请配置 NAS 客户端独立密钥或全局默认密钥）",
        )
        return None

    # 已按来源匹配到 NAS 客户端时只使用该客户端独立密钥（或密钥解密失败时回退的全局默认密钥）
    if ma_present:
        secret_bytes = secret.encode("utf-8")
        if not verify_message_authenticator(packet, secret_bytes):
            write_log("error", None, "Message-Authenticator 校验失败，已丢弃请求")
            return None

    secret_bytes = secret.encode("utf-8")
    include_ma = ma_present

    if not config.get("enabled"):
        message = "内置 RADIUS 服务已停用"
        write_log("reject", RADIUS_ACCESS_REJECT, message)
        return _reject_response(packet, secret_bytes, message, include_ma)

    user_password_attr = first_attribute(packet, ATTR_USER_PASSWORD)
    if user_password_attr is None:
        message = (
            "仅支持 PAP（User-Password）认证，CHAP 请求请转发外部 RADIUS 处理"
            if first_attribute(packet, ATTR_CHAP_PASSWORD) is not None
            else "缺少 User-Password 属性"
        )
        write_log("reject", RADIUS_ACCESS_REJECT, message)
        return _reject_response(packet, secret_bytes, message, include_ma)
    try:
        password = decrypt_user_password(
            user_password_attr, secret_bytes, packet["authenticator"]
        )
    except RadiusProtocolError:
        message = "User-Password 解密失败"
        write_log("reject", RADIUS_ACCESS_REJECT, message)
        return _reject_response(packet, secret_bytes, message, include_ma)

    ok, reason, auth_source, resolved_username, user = authenticate_radius_user(
        db, username, password, config
    )
    if not ok:
        message = reason or "用户名或密码错误"
        write_log(
            "reject",
            RADIUS_ACCESS_REJECT,
            message,
            {
                "auth_source": auth_source,
                "resolved_username": resolved_username,
                "authentication": "failed",
                "auth_method": "pap",
            },
        )
        return _reject_response(packet, secret_bytes, message, include_ma)

    groups: list[str] = []
    if auth_source == "ldap" and resolved_username:
        groups = get_ad_user_groups(db, resolved_username)
    role = user.role if user is not None else ""
    authorization = evaluate_authorization(db, resolved_username, groups, role)
    if authorization.get("action") != "allow":
        message = authorization.get("reason") or "未命中授权策略，默认拒绝"
        write_log(
            "reject",
            RADIUS_ACCESS_REJECT,
            message,
            {
                "auth_source": auth_source,
                "resolved_username": resolved_username,
                "authentication": "success",
                "auth_method": "pap",
                "groups": groups,
                "role": role,
                "authorization": authorization,
            },
        )
        return _reject_response(packet, secret_bytes, message, include_ma)

    packed_attrs, described_attrs = build_authorization_attributes(
        authorization, vendor
    )
    write_log(
        "accept",
        RADIUS_ACCESS_ACCEPT,
        "认证通过",
        {
            "auth_source": auth_source,
            "resolved_username": resolved_username,
            "authentication": "success",
            "auth_method": "pap",
            "role": role,
            "groups": groups,
            "authorization": authorization,
            "reply_attributes": described_attrs,
        },
    )
    return build_response_packet(
        RADIUS_ACCESS_ACCEPT,
        packet["identifier"],
        packet["authenticator"],
        secret_bytes,
        packed_attrs,
        include_message_authenticator=include_ma,
    )
