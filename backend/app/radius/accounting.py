"""内置 RADIUS 计费（Accounting-Request）处理与计费报文解析。

流程：解析报文 → 匹配 NAS 共享密钥 → 校验 Request Authenticator → 解析计费状态 →
start / interim / stop 维护 radius_sessions → 写计费审计 → 返回 Accounting-Response。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.radius.audit import add_audit_log
from app.radius.config import resolve_radius_nas
from app.radius.constants import (
    ACCT_STATUS_LABELS,
    ACCT_STATUS_TYPES,
    ACCT_TERMINATE_CAUSES,
    ATTR_ACCT_AUTHENTIC,
    ATTR_ACCT_INPUT_OCTETS,
    ATTR_ACCT_OUTPUT_OCTETS,
    ATTR_ACCT_SESSION_ID,
    ATTR_ACCT_SESSION_TIME,
    ATTR_ACCT_STATUS_TYPE,
    ATTR_ACCT_TERMINATE_CAUSE,
    ATTR_CALLED_STATION_ID,
    ATTR_CALLING_STATION_ID,
    ATTR_FRAMED_IP_ADDRESS,
    ATTR_NAS_IDENTIFIER,
    ATTR_NAS_IP_ADDRESS,
    ATTR_NAS_PORT,
    ATTR_USER_NAME,
    RADIUS_ACCOUNTING_REQUEST,
    RADIUS_ACCOUNTING_RESPONSE,
)
from app.radius.protocol import (
    RadiusProtocolError,
    build_accounting_response,
    decode_ipaddr,
    decode_string,
    decode_uint,
    describe_attributes,
    first_attribute,
    parse_packet,
    verify_accounting_authenticator,
)
from app.radius.sessions import _upsert_radius_session


def _decode_gigawords(packet: dict[str, Any], low_attr: int, high_attr: int) -> int | None:
    """解析 64 位流量计数：Acct-Input/Output-Octets(4B) + Gigawords(4B)。"""
    low = decode_uint(first_attribute(packet, low_attr))
    if low is None:
        return None
    high = decode_uint(first_attribute(packet, high_attr)) or 0
    return (int(high) << 32) + int(low)


def _extract_accounting_detail(packet: dict[str, Any]) -> dict[str, Any]:
    """提取计费报文中用于会话维护与审计展示的字段。"""
    acct_status_type = decode_uint(first_attribute(packet, ATTR_ACCT_STATUS_TYPE)) or 0
    acct_status = ACCT_STATUS_TYPES.get(
        int(acct_status_type), f"unknown-{acct_status_type}"
    )
    terminate_cause_code = decode_uint(
        first_attribute(packet, ATTR_ACCT_TERMINATE_CAUSE)
    )
    terminate_cause = (
        ACCT_TERMINATE_CAUSES.get(
            int(terminate_cause_code), str(terminate_cause_code)
        )
        if terminate_cause_code is not None
        else ""
    )
    return {
        "acct_status_type": acct_status_type,
        "acct_status": acct_status,
        "status_label": ACCT_STATUS_LABELS.get(
            acct_status, f"计费事件({acct_status_type})"
        ),
        "framed_ip": decode_ipaddr(first_attribute(packet, ATTR_FRAMED_IP_ADDRESS)),
        "acct_session_time": decode_uint(
            first_attribute(packet, ATTR_ACCT_SESSION_TIME)
        ),
        "input_octets": _decode_gigawords(packet, ATTR_ACCT_INPUT_OCTETS, 52),
        "output_octets": _decode_gigawords(packet, ATTR_ACCT_OUTPUT_OCTETS, 53),
        "terminate_cause_code": terminate_cause_code,
        "terminate_cause": terminate_cause,
        "nas_port": decode_uint(first_attribute(packet, ATTR_NAS_PORT)),
        "acct_authentic": decode_uint(first_attribute(packet, ATTR_ACCT_AUTHENTIC)),
    }


def handle_builtin_radius_accounting_request(
    db: Session,
    raw: bytes,
    source_ip: str = "",
    route_info: dict[str, Any] | None = None,
) -> bytes | None:
    """内置 RADIUS 处理 Accounting-Request：校验报文、维护会话并写计费审计日志，返回 Accounting-Response。"""
    route_detail = {**(route_info or {}), "backend": "builtin"}
    try:
        packet = parse_packet(raw)
    except RadiusProtocolError as exc:
        add_audit_log(
            db,
            event_type="accounting",
            status="error",
            reply_message=f"RADIUS 计费报文格式错误：{exc}",
            nas_ip=source_ip or "",
            detail={"source_ip": source_ip, "error": str(exc), **route_detail},
            created_by="radius-server",
        )
        return None
    if packet["code"] != RADIUS_ACCOUNTING_REQUEST:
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
    session_id = decode_string(first_attribute(packet, ATTR_ACCT_SESSION_ID)).strip()
    resolved_nas = resolve_radius_nas(db, source_ip, nas_ip)
    config = resolved_nas["config"]
    nas_client_id = resolved_nas["nas_client_id"]
    nas_name = resolved_nas["nas_name"]
    secret = resolved_nas["secret"]
    base_detail: dict[str, Any] = {
        "source_ip": source_ip,
        "nas_ip_attr": nas_ip_attr,
        "nas_identifier": nas_identifier,
        "nas_client_id": nas_client_id,
        "nas_name": nas_name,
        "secret_source": resolved_nas["secret_source"],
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
            event_type="accounting",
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
            session_id=session_id,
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

    # 校验 Accounting-Request 鉴权字（Response Authenticator 使用同一密钥计算）
    secret_bytes = secret.encode("utf-8")
    if not verify_accounting_authenticator(packet, secret_bytes):
        write_log("error", None, "Accounting-Request 鉴权失败，已丢弃请求")
        return None

    if not config.get("enabled"):
        write_log("error", None, "内置 RADIUS 服务已停用", {"acct_status": "disabled"})
        return None

    acct = _extract_accounting_detail(packet)
    acct_status = acct["acct_status"]
    extra_detail: dict[str, Any] = {
        "acct_status_type": acct["acct_status_type"],
        "acct_status": acct_status,
        "nas_port": acct["nas_port"],
        "acct_authentic": acct["acct_authentic"],
        "framed_ip": acct["framed_ip"],
        "terminate_cause_code": acct["terminate_cause_code"],
    }

    if acct_status in ("start", "interim", "stop"):
        _upsert_radius_session(
            db,
            nas_client_id=nas_client_id,
            nas_name=nas_name,
            session_id=session_id,
            username=username,
            nas_ip=nas_ip,
            nas_identifier=nas_identifier,
            calling_station_id=calling_station_id,
            called_station_id=called_station_id,
            framed_ip=acct["framed_ip"],
            acct_status=acct_status,
            acct_session_time=acct["acct_session_time"],
            input_octets=acct["input_octets"],
            output_octets=acct["output_octets"],
            terminate_cause=acct["terminate_cause"],
            extra_detail=extra_detail,
        )

    detail = {
        **extra_detail,
        "acct_session_time": acct["acct_session_time"],
        "input_octets": acct["input_octets"],
        "output_octets": acct["output_octets"],
        "terminate_cause": acct["terminate_cause"],
    }
    write_log("success", RADIUS_ACCOUNTING_RESPONSE, acct["status_label"], detail)
    return build_accounting_response(
        packet["identifier"], packet["authenticator"], secret_bytes
    )
