"""RADIUS 前置网关：按主备路由配置选择内置或外部处理，并双向自动回退。

- 当前主用为内置：内置启用且匹配到 NAS 共享密钥时直接处理；不可用或处理异常时转外部；
  外部也不可用时交由内置给出停用 / 缺少密钥的拒绝与审计；
- 当前主用为外部：按优先级转发在线外部服务器；全部不可用或超时后，内置可用则自动回退内置；
- 格式错误报文统一交由内置处理函数写审计日志并丢弃。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from app.radius.accounting import handle_builtin_radius_accounting_request
from app.radius.builtin import handle_builtin_radius_access_request
from app.radius.config import (
    get_radius_failover_config_dict,
    is_radius_builtin_available,
    resolve_radius_nas,
)
from app.radius.constants import (
    ATTR_NAS_IP_ADDRESS,
    RADIUS_ACCESS_REQUEST,
    RADIUS_ACCOUNTING_REQUEST,
)
from app.radius.protocol import (
    RadiusProtocolError,
    decode_ipaddr,
    first_attribute,
    parse_packet,
)
from app.radius.proxy import (
    _forward_access_to_external,
    _forward_accounting_to_external,
)

logger = logging.getLogger(__name__)


def _builtin_ready_for_request(
    db: Session, source_ip: str, packet: dict[str, Any], builtin_available: bool
) -> tuple[bool, str]:
    """确认内置 RADIUS 是否可处理当前请求（含匹配该 NAS 的共享密钥）。"""
    if not builtin_available:
        return False, "内置 RADIUS 未启用或不可用"
    nas_ip_attr = decode_ipaddr(first_attribute(packet, ATTR_NAS_IP_ADDRESS))
    if not resolve_radius_nas(db, source_ip, nas_ip_attr or source_ip)["secret"]:
        return False, "内置 RADIUS 缺少匹配该 NAS 的共享密钥"
    return True, ""


def process_radius_access_request(
    db: Session, raw: bytes, source_ip: str = ""
) -> bytes | None:
    """RADIUS 认证前置入口：按当前主用侧转发外部或使用内置处理，不可用时自动回退另一侧。"""
    routing = get_radius_failover_config_dict(db)
    primary = routing["primary_source"]
    builtin_available = is_radius_builtin_available(db)
    try:
        packet = parse_packet(raw)
    except RadiusProtocolError:
        # 格式错误交由内置处理函数统一写审计日志并丢弃
        return handle_builtin_radius_access_request(
            db, raw, source_ip, {"primary_source": primary}
        )
    if packet["code"] != RADIUS_ACCESS_REQUEST:
        return None

    if primary == "builtin":
        builtin_ready, builtin_reason = _builtin_ready_for_request(
            db, source_ip, packet, builtin_available
        )
        if builtin_ready:
            try:
                return handle_builtin_radius_access_request(
                    db, raw, source_ip, {"primary_source": primary}
                )
            except Exception as exc:
                logger.exception("内置 RADIUS 处理 Access-Request 异常，尝试回退外部 RADIUS")
                try:
                    db.rollback()
                except Exception:
                    pass
                external = _forward_access_to_external(
                    db,
                    raw,
                    source_ip,
                    packet,
                    route_context={
                        "primary_source": primary,
                        "fallback_from": "builtin",
                        "fallback_reason": f"内置 RADIUS 处理异常：{exc}",
                    },
                    builtin_available=False,
                )
                return external.get("response")
        external = _forward_access_to_external(
            db,
            raw,
            source_ip,
            packet,
            route_context={
                "primary_source": primary,
                "fallback_from": "builtin",
                "fallback_reason": builtin_reason,
            },
            builtin_available=False,
        )
        if external.get("response") is not None or external.get("fatal"):
            return external.get("response")
        # 两侧都不可用时由内置处理函数给出停用 / 缺少密钥的拒绝与审计
        return handle_builtin_radius_access_request(
            db,
            raw,
            source_ip,
            {
                "primary_source": primary,
                "fallback_from": "external",
                "fallback_reason": "外部 RADIUS 也不可用",
                "all_unavailable": True,
            },
        )

    external = _forward_access_to_external(
        db,
        raw,
        source_ip,
        packet,
        route_context={"primary_source": primary},
        builtin_available=builtin_available,
    )
    if external.get("response") is not None or external.get("fatal"):
        return external.get("response")
    if builtin_available:
        return handle_builtin_radius_access_request(
            db,
            raw,
            source_ip,
            {
                "primary_source": primary,
                "fallback_from": "external",
                "fallback_reason": "外部 RADIUS 不可用或未响应",
            },
        )
    return handle_builtin_radius_access_request(
        db,
        raw,
        source_ip,
        {
            "primary_source": primary,
            "fallback_from": "external",
            "fallback_reason": "外部 RADIUS 不可用且内置 RADIUS 未启用或不可用",
            "all_unavailable": True,
        },
    )


def process_radius_accounting_request(
    db: Session, raw: bytes, source_ip: str = ""
) -> bytes | None:
    """RADIUS 计费前置入口：按当前主用侧转发外部或使用内置处理，不可用时自动回退另一侧。"""
    routing = get_radius_failover_config_dict(db)
    primary = routing["primary_source"]
    builtin_available = is_radius_builtin_available(db)
    try:
        packet = parse_packet(raw)
    except RadiusProtocolError:
        return handle_builtin_radius_accounting_request(
            db, raw, source_ip, {"primary_source": primary}
        )
    if packet["code"] != RADIUS_ACCOUNTING_REQUEST:
        return None

    if primary == "builtin":
        builtin_ready, builtin_reason = _builtin_ready_for_request(
            db, source_ip, packet, builtin_available
        )
        if builtin_ready:
            try:
                return handle_builtin_radius_accounting_request(
                    db, raw, source_ip, {"primary_source": primary}
                )
            except Exception as exc:
                logger.exception("内置 RADIUS 处理 Accounting-Request 异常，尝试回退外部 RADIUS")
                try:
                    db.rollback()
                except Exception:
                    pass
                external = _forward_accounting_to_external(
                    db,
                    raw,
                    source_ip,
                    packet,
                    route_context={
                        "primary_source": primary,
                        "fallback_from": "builtin",
                        "fallback_reason": f"内置 RADIUS 处理异常：{exc}",
                    },
                    builtin_available=False,
                )
                return external.get("response")
        external = _forward_accounting_to_external(
            db,
            raw,
            source_ip,
            packet,
            route_context={
                "primary_source": primary,
                "fallback_from": "builtin",
                "fallback_reason": builtin_reason,
            },
            builtin_available=False,
        )
        if external.get("response") is not None or external.get("fatal"):
            return external.get("response")
        # 两侧都不可用时由内置处理函数给出停用 / 缺少密钥的审计（计费无响应）
        handle_builtin_radius_accounting_request(
            db,
            raw,
            source_ip,
            {
                "primary_source": primary,
                "fallback_from": "external",
                "fallback_reason": "外部 RADIUS 也不可用",
                "all_unavailable": True,
            },
        )
        return None

    external = _forward_accounting_to_external(
        db,
        raw,
        source_ip,
        packet,
        route_context={"primary_source": primary},
        builtin_available=builtin_available,
    )
    if external.get("response") is not None or external.get("fatal"):
        return external.get("response")
    if builtin_available:
        return handle_builtin_radius_accounting_request(
            db,
            raw,
            source_ip,
            {
                "primary_source": primary,
                "fallback_from": "external",
                "fallback_reason": "外部 RADIUS 不可用或未响应",
            },
        )
    handle_builtin_radius_accounting_request(
        db,
        raw,
        source_ip,
        {
            "primary_source": primary,
            "fallback_from": "external",
            "fallback_reason": "外部 RADIUS 不可用且内置 RADIUS 未启用或不可用",
            "all_unavailable": True,
        },
    )
    return None
