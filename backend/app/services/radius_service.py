"""RADIUS 服务器服务：内置 RADIUS 与外部 RADIUS 前置代理 / 主备回退业务逻辑。

平台自身作为 RADIUS 服务端为交换机提供：
- 内置 RADIUS：本地用户（users 表 local 账号）或 AD 域（复用 ldap.* 配置）认证、授权策略与计费会话审计；
- 外部 RADIUS：管理多台外部服务器，按优先级与主动 UDP 心跳探测结果转发认证 / 计费请求；
- 主备回退：当前主用（内置或外部）不可用时自动回退到另一侧，主用恢复后自动切回；
- 审计：认证 / 授权 / 计费 / 平台登录日志统一写入 radius_audit_logs（详情记录实际处理侧与回退原因）。

协议编解码、厂商属性与代理报文改写位于 radius_protocol.py，独立服务进程入口为 app.servers.radius_server。
"""

from __future__ import annotations

import ipaddress
import logging
import secrets
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_value, encrypt_value
from app.core.db import SessionLocal
from app.core.security import verify_password
from app.models import (
    RadiusAuditLog,
    RadiusBuiltinConfig,
    RadiusExternalServer,
    RadiusNasClient,
    RadiusPolicy,
    RadiusRoutingConfig,
    RadiusRuntimeState,
    RadiusSession,
    User,
)
from app.models.base import utcnow
from app.services.ldap_service import (
    LdapSyncError,
    authenticate_ldap_user,
    get_ad_user_groups,
)
from app.services.radius_protocol import (
    ATTR_ACCT_AUTHENTIC,
    ATTR_ACCT_INPUT_OCTETS,
    ATTR_ACCT_OUTPUT_OCTETS,
    ATTR_ACCT_SESSION_ID,
    ATTR_ACCT_SESSION_TIME,
    ATTR_ACCT_STATUS_TYPE,
    ATTR_ACCT_TERMINATE_CAUSE,
    ATTR_CALLED_STATION_ID,
    ATTR_CALLING_STATION_ID,
    ATTR_CHAP_PASSWORD,
    ATTR_FILTER_ID,
    ATTR_FRAMED_IP_ADDRESS,
    ATTR_IDLE_TIMEOUT,
    ATTR_MESSAGE_AUTHENTICATOR,
    ATTR_NAS_IDENTIFIER,
    ATTR_NAS_IP_ADDRESS,
    ATTR_NAS_PORT,
    ATTR_REPLY_MESSAGE,
    ATTR_SESSION_TIMEOUT,
    ATTR_USER_NAME,
    ATTR_USER_PASSWORD,
    MAX_PACKET_SIZE,
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_CHALLENGE,
    RADIUS_ACCESS_REJECT,
    RADIUS_ACCESS_REQUEST,
    RADIUS_ACCOUNTING_REQUEST,
    RADIUS_ACCOUNTING_RESPONSE,
    RadiusProtocolError,
    all_attributes,
    build_accounting_response,
    build_authorization_attributes,
    build_proxy_access_request,
    build_proxy_accounting_request,
    build_response_packet,
    build_status_server_request,
    decode_ipaddr,
    decode_string,
    decode_uint,
    decrypt_user_password,
    describe_attributes,
    first_attribute,
    normalize_custom_attrs,
    pack_string,
    parse_packet,
    response_attributes_for_forward,
    verify_accounting_authenticator,
    verify_message_authenticator,
    verify_response_authenticator,
)

logger = logging.getLogger(__name__)

# 外部 RADIUS 主动探测并发上限与 DNS 解析线程池，避免单台超时阻塞整轮探测或拖垮 UDP 总超时
MAX_PARALLEL_EXTERNAL_PROBES = 8
_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="radius-dns")
# 运行时配置短缓存秒数：RADIUS 请求高频读取内置配置与 NAS 列表，短 TTL 兼顾性能与多进程生效速度
RUNTIME_CONFIG_CACHE_SECONDS = 2.0
_runtime_cache_lock = threading.Lock()
_builtin_config_cache: tuple[float, dict[str, Any]] | None = None
_nas_clients_cache: tuple[float, list[Any]] | None = None
# 计费会话创建串行锁：同一进程内避免并发首个 start/interim 包创建重复会话
_session_create_lock = threading.Lock()

# 授权策略匹配方式、平台角色与厂商可选值
POLICY_MATCH_TYPES = ("all", "user", "group", "role")
POLICY_ROLE_VALUES = ("admin", "approver", "viewer")
VENDOR_VALUES = ("cisco", "huawei", "h3c", "ruijie", "generic")
VENDOR_LABELS = {
    "cisco": "Cisco",
    "huawei": "华为 Huawei",
    "h3c": "华三 H3C",
    "ruijie": "锐捷 Ruijie",
    "generic": "通用",
}
AUTH_ORDER_VALUES = ("local_first", "ldap_first")
# RADIUS 服务进程心跳超过该秒数未刷新视为离线
RUNTIME_ONLINE_SECONDS = 45

# RADIUS 服务端全局配置默认值（数据库无记录时使用）
RADIUS_BUILTIN_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "bind_host": "0.0.0.0",
    "auth_port": 1812,
    "acct_port": 1813,
    "default_secret_enc": "",
    "default_vendor": "generic",
    "allow_local": True,
    "allow_ldap": False,
    "auth_order": "local_first",
    "updated_by": "",
}

# RADIUS 主备路由默认值：默认主用内置 RADIUS，外部 RADIUS 自动作为备用
PRIMARY_SOURCE_VALUES = ("builtin", "external")
RADIUS_ROUTING_DEFAULTS: dict[str, Any] = {
    "primary_source": "builtin",
    "probe_interval_seconds": 30,
    "probe_timeout_seconds": 2,
    "proxy_timeout_seconds": 3,
    "updated_by": "",
}
# 外部 RADIUS 主动 UDP 探测可接受的响应码（Access-Accept/Reject、Accounting-Response、Access-Challenge）
_PROBE_RESPONSE_CODES = (
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_REJECT,
    RADIUS_ACCOUNTING_RESPONSE,
    RADIUS_ACCESS_CHALLENGE,
)


# Acct-Status-Type 值映射与审计可读名称
ACCT_STATUS_TYPES = {
    1: "start",
    2: "stop",
    3: "interim",
    7: "accounting-on",
    8: "accounting-off",
}
ACCT_STATUS_LABELS = {
    "start": "计费开始",
    "interim": "计费更新",
    "stop": "计费停止",
    "accounting-on": "计费上线",
    "accounting-off": "计费下线",
}
# Acct-Terminate-Cause(49) 常用取值（RFC 2866），用于会话下线原因展示
ACCT_TERMINATE_CAUSES = {
    1: "User-Request",
    2: "Idle-Timeout",
    3: "Session-Timeout",
    4: "Admin-Reset",
    5: "Admin-Reboot",
    6: "Port-Error",
    7: "NAS-Error",
    8: "NAS-Request",
    9: "NAS-Reboot",
    10: "Port-Unneeded",
    11: "Port-Preempted",
    12: "Port-Suspended",
    13: "Service-Unavailable",
    14: "Callback",
    15: "User-Error",
    16: "Host-Request",
}


# ==================== 内置 RADIUS 配置 ====================
def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def invalidate_radius_runtime_cache() -> None:
    """清空进程内 RADIUS 运行时短缓存，配置写入后立即生效。"""
    global _builtin_config_cache, _nas_clients_cache
    with _runtime_cache_lock:
        _builtin_config_cache = None
        _nas_clients_cache = None


def get_radius_builtin_config_dict(db: Session) -> dict[str, Any]:
    """读取内置 RADIUS 全局配置，数据库无记录时返回默认值。

    RADIUS 请求高频读取该配置，使用短 TTL 进程内缓存减少每包数据库查询；
    cache=False 时强制读库（管理端配置保存 / 序列化），避免读取到待提交前的旧值。
    """
    global _builtin_config_cache
    now = time.monotonic()
    with _runtime_cache_lock:
        cached = _builtin_config_cache
        if cached is not None and now - cached[0] < RUNTIME_CONFIG_CACHE_SECONDS:
            return dict(cached[1])
    config = db.get(RadiusBuiltinConfig, 1)
    data = dict(RADIUS_BUILTIN_DEFAULTS)
    if config is not None:
        for key in data:
            value = getattr(config, key, None)
            if value is not None:
                data[key] = value
    data["enabled"] = bool(data["enabled"])
    data["allow_local"] = bool(data["allow_local"])
    data["allow_ldap"] = bool(data["allow_ldap"])
    try:
        data["auth_port"] = int(data["auth_port"] or 1812)
        data["acct_port"] = int(data["acct_port"] or 1813)
    except (TypeError, ValueError):
        data["auth_port"] = 1812
        data["acct_port"] = 1813
    if data.get("default_vendor") not in VENDOR_VALUES:
        data["default_vendor"] = "generic"
    if data.get("auth_order") not in AUTH_ORDER_VALUES:
        data["auth_order"] = "local_first"
    with _runtime_cache_lock:
        _builtin_config_cache = (time.monotonic(), dict(data))
    return data


def serialize_radius_builtin_config(db: Session) -> dict[str, Any]:
    """返回管理页面配置与服务运行状态（不返回共享密钥明文）。"""
    data = get_radius_builtin_config_dict(db)
    return {
        "enabled": data["enabled"],
        "bind_host": data.get("bind_host") or "0.0.0.0",
        "auth_port": data["auth_port"],
        "acct_port": data["acct_port"],
        "has_default_secret": bool(data.get("default_secret_enc")),
        "default_vendor": data["default_vendor"],
        "allow_local": data["allow_local"],
        "allow_ldap": data["allow_ldap"],
        "auth_order": data["auth_order"],
        "updated_by": data.get("updated_by") or "",
        "runtime": get_radius_runtime_status(db),
    }


def save_radius_builtin_config(
    db: Session, payload: dict[str, Any], username: str = ""
) -> RadiusBuiltinConfig:
    """保存内置 RADIUS 配置；首次配置必须填写全局默认共享密钥，编辑留空保持原密钥。"""
    existing = db.get(RadiusBuiltinConfig, 1)
    current = get_radius_builtin_config_dict(db)
    next_data = dict(current)

    for key in (
        "enabled",
        "allow_local",
        "allow_ldap",
    ):
        if key in payload and payload[key] is not None:
            next_data[key] = bool(payload[key])
    if "bind_host" in payload and payload["bind_host"] is not None:
        host = str(payload["bind_host"]).strip() or "0.0.0.0"
        try:
            ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError("监听地址必须是合法的 IPv4 / IPv6 地址") from exc
        next_data["bind_host"] = host
    if "auth_port" in payload and payload["auth_port"] is not None:
        next_data["auth_port"] = int(payload["auth_port"])
    if "acct_port" in payload and payload["acct_port"] is not None:
        next_data["acct_port"] = int(payload["acct_port"])
    if "default_vendor" in payload and payload["default_vendor"] is not None:
        vendor = str(payload["default_vendor"]).strip().lower()
        if vendor not in VENDOR_VALUES:
            raise ValueError("默认厂商不正确")
        next_data["default_vendor"] = vendor
    if "auth_order" in payload and payload["auth_order"] is not None:
        order = str(payload["auth_order"]).strip()
        if order not in AUTH_ORDER_VALUES:
            raise ValueError("认证源顺序不正确")
        next_data["auth_order"] = order

    auth_port = int(next_data["auth_port"])
    acct_port = int(next_data["acct_port"])
    if auth_port < 1 or auth_port > 65535 or acct_port < 1 or acct_port > 65535:
        raise ValueError("认证 / 计费端口必须在 1-65535 之间")
    if auth_port == acct_port:
        raise ValueError("认证端口与计费端口不能相同")
    if not next_data["allow_local"] and not next_data["allow_ldap"]:
        raise ValueError("至少启用一种认证源（本地用户或 AD 域）")

    secret_raw = str(payload.get("default_secret") or "")
    secret_enc = current.get("default_secret_enc") or ""
    if secret_raw.strip():
        secret_enc = encrypt_value(secret_raw)
    if not secret_enc:
        raise ValueError("请填写全局默认共享密钥")
    next_data["default_secret_enc"] = secret_enc

    if existing is None:
        existing = RadiusBuiltinConfig(id=1)
        db.add(existing)
    for key in RADIUS_BUILTIN_DEFAULTS:
        setattr(existing, key, next_data[key])
    existing.updated_by = username or ""
    db.commit()
    db.refresh(existing)
    invalidate_radius_runtime_cache()
    return existing


def is_radius_builtin_available(
    db: Session, config: dict[str, Any] | None = None
) -> bool:
    """内置 RADIUS 是否具备处理请求的条件：服务启用、至少一种认证源、可用共享密钥。"""
    cfg = config or get_radius_builtin_config_dict(db)
    if not cfg.get("enabled"):
        return False
    if not (cfg.get("allow_local") or cfg.get("allow_ldap")):
        return False
    if cfg.get("default_secret_enc"):
        return True
    # 未配置全局默认密钥时，存在启用且配置独立密钥的 NAS 客户端也可处理匹配请求
    return (
        db.query(RadiusNasClient.id)
        .filter(
            RadiusNasClient.enabled.is_(True),
            RadiusNasClient.shared_secret_enc != "",
        )
        .first()
        is not None
    )


# ==================== 外部 RADIUS 与主备路由配置 ====================
def _normalize_external_host(raw: Any) -> str:
    host = str(raw or "").strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        raise ValueError("请填写外部 RADIUS 服务器地址")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if len(host) > 253:
        raise ValueError("外部 RADIUS 服务器地址过长")
    if any(not (ch.isalnum() or ch in ".-_") for ch in host):
        raise ValueError("外部 RADIUS 服务器地址格式不正确，请填写 IP 或域名")
    if host.startswith(("-", ".")) or host.endswith(("-", ".")):
        raise ValueError("外部 RADIUS 服务器地址格式不正确")
    return host


def get_radius_external_servers(db: Session) -> list[RadiusExternalServer]:
    return (
        db.query(RadiusExternalServer)
        .order_by(
            RadiusExternalServer.priority.asc(),
            RadiusExternalServer.id.asc(),
        )
        .all()
    )


def serialize_radius_external_server(server: RadiusExternalServer) -> dict[str, Any]:
    return {
        "id": server.id,
        "name": server.name or "",
        "host": server.host or "",
        "auth_port": server.auth_port or 1812,
        "acct_port": server.acct_port or 1813,
        "has_shared_secret": bool(server.shared_secret_enc),
        "priority": server.priority or 100,
        "enabled": bool(server.enabled),
        "description": server.description or "",
        "online": bool(server.online),
        "latency_ms": server.latency_ms or 0,
        "last_probe_at": server.last_probe_at,
        "heartbeat_at": server.heartbeat_at,
        "last_error": server.last_error or "",
        "consecutive_failures": server.consecutive_failures or 0,
        "created_at": server.created_at,
        "updated_at": server.updated_at,
    }


def save_radius_external_server(
    db: Session,
    payload: dict[str, Any],
    *,
    server: RadiusExternalServer | None = None,
) -> RadiusExternalServer:
    """新增 / 编辑外部 RADIUS 服务器；连接参数变更后重置在线状态等待重新探测。"""
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("请填写外部 RADIUS 服务器名称")
    duplicate = (
        db.query(RadiusExternalServer)
        .filter(RadiusExternalServer.name == name)
        .first()
    )
    if duplicate is not None and (server is None or duplicate.id != server.id):
        raise ValueError("外部 RADIUS 服务器名称已存在")
    host = _normalize_external_host(payload.get("host"))
    try:
        auth_port = int(payload.get("auth_port") or 1812)
        acct_port = int(payload.get("acct_port") or 1813)
        priority = int(payload.get("priority") or 100)
    except (TypeError, ValueError) as exc:
        raise ValueError("端口与优先级必须为整数") from exc
    if auth_port < 1 or auth_port > 65535 or acct_port < 1 or acct_port > 65535:
        raise ValueError("认证 / 计费端口必须在 1-65535 之间")
    if auth_port == acct_port:
        raise ValueError("认证端口与计费端口不能相同")
    if priority < 1 or priority > 9999:
        raise ValueError("优先级必须在 1-9999 之间（数值越小越优先）")
    secret_raw = str(payload.get("shared_secret") or "")
    secret_enc = server.shared_secret_enc if server is not None else ""
    if secret_raw.strip():
        secret_enc = encrypt_value(secret_raw)
    if not secret_enc:
        raise ValueError("请填写外部 RADIUS 共享密钥")

    previous_connection = None
    if server is not None:
        previous_connection = (
            server.host,
            server.auth_port,
            server.shared_secret_enc,
        )
    if server is None:
        server = RadiusExternalServer()
        db.add(server)
    server.name = name
    server.host = host
    server.auth_port = auth_port
    server.acct_port = acct_port
    server.priority = priority
    server.shared_secret_enc = secret_enc
    server.enabled = bool(payload.get("enabled", True))
    server.description = str(payload.get("description") or "").strip()
    if previous_connection is not None and previous_connection != (
        host,
        auth_port,
        secret_enc,
    ):
        # 地址 / 认证端口 / 密钥变更后旧心跳结论已失效，等待下一次主动探测刷新
        server.online = False
        server.latency_ms = 0
        server.last_probe_at = None
        server.heartbeat_at = None
        server.last_error = "配置已变更，等待下一次心跳探测"
        server.consecutive_failures = 0
    db.commit()
    db.refresh(server)
    invalidate_radius_runtime_cache()
    return server


def get_radius_failover_config_dict(db: Session) -> dict[str, Any]:
    row = db.get(RadiusRoutingConfig, 1)
    data = dict(RADIUS_ROUTING_DEFAULTS)
    if row is not None:
        for key in data:
            value = getattr(row, key, None)
            if value is not None:
                data[key] = value
    if data.get("primary_source") not in PRIMARY_SOURCE_VALUES:
        data["primary_source"] = "builtin"
    for key, default, minimum, maximum in (
        ("probe_interval_seconds", 30, 5, 3600),
        ("probe_timeout_seconds", 2, 1, 10),
        ("proxy_timeout_seconds", 3, 1, 30),
    ):
        try:
            value = int(data.get(key) or default)
        except (TypeError, ValueError):
            value = default
        data[key] = max(minimum, min(maximum, value))
    return data


def serialize_radius_failover_config(db: Session) -> dict[str, Any]:
    data = get_radius_failover_config_dict(db)
    external_servers = get_radius_external_servers(db)
    enabled_external = [item for item in external_servers if item.enabled]
    builtin_config = get_radius_builtin_config_dict(db)
    return {
        "primary_source": data["primary_source"],
        "probe_interval_seconds": data["probe_interval_seconds"],
        "probe_timeout_seconds": data["probe_timeout_seconds"],
        "proxy_timeout_seconds": data["proxy_timeout_seconds"],
        "updated_by": data.get("updated_by") or "",
        "builtin_available": is_radius_builtin_available(db, builtin_config),
        "builtin_enabled": bool(builtin_config.get("enabled")),
        "external_enabled_total": len(enabled_external),
        "external_online_total": sum(1 for item in enabled_external if item.online),
    }


def save_radius_failover_config(
    db: Session, payload: dict[str, Any], username: str = ""
) -> RadiusRoutingConfig:
    """保存当前主用侧（内置 / 外部）与心跳探测、转发超时配置。"""
    existing = db.get(RadiusRoutingConfig, 1)
    current = get_radius_failover_config_dict(db)
    next_data = dict(current)
    source = str(payload.get("primary_source") or current["primary_source"]).strip()
    if source not in PRIMARY_SOURCE_VALUES:
        raise ValueError("当前主用侧仅支持内置 RADIUS 或外部 RADIUS")
    next_data["primary_source"] = source
    for key, label, minimum, maximum in (
        ("probe_interval_seconds", "心跳探测间隔", 5, 3600),
        ("probe_timeout_seconds", "心跳探测超时", 1, 10),
        ("proxy_timeout_seconds", "转发等待超时", 1, 30),
    ):
        if key in payload and payload[key] is not None:
            try:
                value = int(payload[key])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{label}必须为整数") from exc
            if value < minimum or value > maximum:
                raise ValueError(f"{label}必须在 {minimum}-{maximum} 秒之间")
            next_data[key] = value
    if existing is None:
        existing = RadiusRoutingConfig(id=1)
        db.add(existing)
    for key in RADIUS_ROUTING_DEFAULTS:
        setattr(existing, key, next_data[key])
    existing.updated_by = username or ""
    db.commit()
    db.refresh(existing)
    return existing


# ==================== 外部 RADIUS 主动 UDP 心跳探测 ====================
def _udp_exchange(
    host: str,
    port: int,
    payload: bytes,
    timeout: float,
    *,
    expected_identifier: int,
    validator,
) -> tuple[bytes, dict[str, Any], int]:
    """发送 UDP 请求并等待匹配 Identifier 且通过校验的 RADIUS 响应。"""
    deadline = time.monotonic() + timeout
    # getaddrinfo 无内置超时，放线程池并在剩余时间内等待，避免 DNS 异常拖死 UDP 总超时
    try:
        future = _DNS_EXECUTOR.submit(
            socket.getaddrinfo, host, int(port), 0, socket.SOCK_DGRAM
        )
        try:
            infos = future.result(timeout=max(0.1, timeout))
        except (TimeoutError, FuturesTimeoutError) as exc:
            future.cancel()
            raise OSError("解析服务器地址超时") from exc
    except OSError as exc:
        raise OSError(f"解析服务器地址失败：{exc}") from exc
    if not infos:
        raise OSError("无法解析服务器地址")
    last_error = "等待响应超时"
    for family, socktype, proto, _canonname, sockaddr in infos:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(remaining)
            started = time.monotonic()
            try:
                sock.sendto(payload, sockaddr)
            except OSError as exc:
                last_error = str(exc) or "UDP 发送失败"
                continue
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                try:
                    data, _addr = sock.recvfrom(MAX_PACKET_SIZE)
                except socket.timeout:
                    break
                except ConnectionResetError as exc:
                    # Windows 下端口不可达可能以 ConnectionResetError 返回
                    last_error = f"UDP 端口不可达：{exc}"
                    break
                try:
                    packet = parse_packet(data)
                except RadiusProtocolError:
                    continue
                if packet["identifier"] != expected_identifier:
                    continue
                if not validator(packet):
                    last_error = "响应校验失败（共享密钥或报文不匹配）"
                    continue
                latency_ms = max(1, int(round((time.monotonic() - started) * 1000)))
                return bytes(data), packet, latency_ms
        except OSError as exc:
            last_error = str(exc) or "UDP 通信失败"
        finally:
            sock.close()
    raise OSError(last_error)


def probe_radius_external_server(
    server: RadiusExternalServer, timeout_seconds: float = 2.0
) -> dict[str, Any]:
    """向外部队列认证端口发送 RADIUS Status-Server 主动探测包。"""
    secret = _try_decrypt(
        server.shared_secret_enc, f"外部 RADIUS「{server.name}」共享密钥"
    )
    if not secret:
        return {"success": False, "latency_ms": 0, "error": "共享密钥不可用"}
    secret_bytes = secret.encode("utf-8")
    packet_id = secrets.randbelow(256)
    try:
        payload, request_authenticator = build_status_server_request(
            packet_id, secret_bytes
        )
        _raw, _packet, latency_ms = _udp_exchange(
            server.host,
            server.auth_port,
            payload,
            float(timeout_seconds),
            expected_identifier=packet_id,
            validator=lambda packet: packet["code"] in _PROBE_RESPONSE_CODES
            and verify_response_authenticator(
                packet, request_authenticator, secret_bytes
            ),
        )
        return {"success": True, "latency_ms": latency_ms, "error": ""}
    except Exception as exc:
        return {
            "success": False,
            "latency_ms": 0,
            "error": str(exc) or "探测超时",
        }


def _apply_external_probe_result(
    db: Session, server: RadiusExternalServer, result: dict[str, Any]
) -> bool:
    """回写心跳探测结果，返回在线状态是否发生变化。"""
    previous_online = bool(server.online)
    now = utcnow()
    server.last_probe_at = now
    if result.get("success"):
        server.online = True
        server.latency_ms = int(result.get("latency_ms") or 0)
        server.heartbeat_at = now
        server.last_error = ""
        server.consecutive_failures = 0
    else:
        server.online = False
        server.latency_ms = 0
        server.last_error = str(result.get("error") or "探测失败")
        server.consecutive_failures = int(server.consecutive_failures or 0) + 1
    db.commit()
    return previous_online != bool(server.online)


def probe_and_update_radius_external_server(
    db: Session,
    server: RadiusExternalServer,
    timeout_seconds: float | None = None,
) -> bool:
    """执行一次外部服务器主动探测并写回在线 / 延迟 / 错误信息。"""
    if timeout_seconds is None:
        timeout_seconds = float(
            get_radius_failover_config_dict(db)["probe_timeout_seconds"]
        )
    result = probe_radius_external_server(server, timeout_seconds)
    changed = _apply_external_probe_result(db, server, result)
    if changed:
        logger.warning(
            "外部 RADIUS「%s」%s：%s",
            server.name,
            "恢复在线" if server.online else "离线",
            "心跳正常" if server.online else (server.last_error or "探测失败"),
        )
    return changed


def run_radius_external_probe_task(server_id: int) -> None:
    """后台立即探测单台外部 RADIUS（Celery / 本地线程任务入口）。"""
    db = SessionLocal()
    try:
        server = db.get(RadiusExternalServer, server_id)
        if server is None:
            return
        probe_and_update_radius_external_server(db, server)
    except Exception:
        logger.exception("探测外部 RADIUS #%s 失败", server_id)
        try:
            db.rollback()
        except Exception:
            pass
    finally:
        db.close()


def probe_configured_radius_external_servers(db: Session) -> None:
    """独立 RADIUS 进程心跳线程周期调用：主动探测所有已启用外部服务器。"""
    routing = get_radius_failover_config_dict(db)
    timeout = float(routing["probe_timeout_seconds"])
    servers = (
        db.query(RadiusExternalServer)
        .filter(RadiusExternalServer.enabled.is_(True))
        .order_by(
            RadiusExternalServer.priority.asc(),
            RadiusExternalServer.id.asc(),
        )
        .all()
    )
    if not servers:
        return
    # 探测耗时主要在 UDP 等待，受控并发执行避免单台超时拖慢整轮；每台使用独立短会话写库
    server_ids = [int(server.id) for server in servers]

    def _probe_one(server_id: int) -> None:
        probe_db = SessionLocal()
        try:
            item = probe_db.get(RadiusExternalServer, server_id)
            if item is None:
                return
            probe_and_update_radius_external_server(probe_db, item, timeout)
        except Exception:
            logger.exception("探测外部 RADIUS #%s 异常", server_id)
            try:
                probe_db.rollback()
            except Exception:
                pass
        finally:
            probe_db.close()

    with ThreadPoolExecutor(
        max_workers=min(MAX_PARALLEL_EXTERNAL_PROBES, len(server_ids)),
        thread_name_prefix="radius-probe",
    ) as executor:
        list(executor.map(_probe_one, server_ids))


# ==================== NAS 客户端 ====================
def _load_enabled_nas_clients(db: Session) -> list[dict[str, Any]]:
    """加载已启用 NAS 客户端并按 ip_network 预解析，供短缓存与匹配复用。"""
    global _nas_clients_cache
    now = time.monotonic()
    with _runtime_cache_lock:
        cached = _nas_clients_cache
        if cached is not None and now - cached[0] < RUNTIME_CONFIG_CACHE_SECONDS:
            return cached[1]
    clients = (
        db.query(RadiusNasClient)
        .filter(RadiusNasClient.enabled.is_(True))
        .order_by(RadiusNasClient.id.asc())
        .all()
    )
    items: list[dict[str, Any]] = []
    for client in clients:
        try:
            network = ipaddress.ip_network(str(client.ip_cidr or "").strip(), strict=False)
        except ValueError:
            network = None
        items.append(
            {
                "id": int(client.id or 0),
                "name": client.name or "",
                "vendor": client.vendor or "generic",
                "shared_secret_enc": client.shared_secret_enc or "",
                "network": network,
            }
        )
    with _runtime_cache_lock:
        _nas_clients_cache = (time.monotonic(), items)
    return items


def get_radius_nas_clients(db: Session) -> list[RadiusNasClient]:
    return db.query(RadiusNasClient).order_by(RadiusNasClient.id.asc()).all()


def serialize_radius_nas_client(client: RadiusNasClient) -> dict[str, Any]:
    return {
        "id": client.id,
        "name": client.name,
        "ip_cidr": client.ip_cidr or "",
        "vendor": client.vendor or "generic",
        "vendor_label": VENDOR_LABELS.get(client.vendor or "generic", client.vendor or ""),
        "has_shared_secret": bool(client.shared_secret_enc),
        "enabled": bool(client.enabled),
        "description": client.description or "",
        "created_at": client.created_at,
        "updated_at": client.updated_at,
    }


def normalize_nas_ip_cidr(raw: Any) -> str:
    """校验并规范化 NAS 单台 IP 或 CIDR 网段。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("请填写 NAS IP 或网段")
    try:
        if "/" in text:
            return str(ipaddress.ip_network(text, strict=False))
        return str(ipaddress.ip_address(text))
    except ValueError as exc:
        raise ValueError("NAS 地址格式不正确，请填写 IPv4 / IPv6 地址或 CIDR 网段") from exc


def _nas_network(client: RadiusNasClient) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    try:
        return ipaddress.ip_network(str(client.ip_cidr or "").strip(), strict=False)
    except ValueError:
        return None


def save_radius_nas_client(
    db: Session,
    payload: dict[str, Any],
    *,
    client: RadiusNasClient | None = None,
) -> RadiusNasClient:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("请填写 NAS 客户端名称")
    duplicate = db.query(RadiusNasClient).filter(RadiusNasClient.name == name).first()
    if duplicate is not None and (client is None or duplicate.id != client.id):
        raise ValueError("NAS 客户端名称已存在")
    ip_cidr = normalize_nas_ip_cidr(payload.get("ip_cidr"))
    network = ipaddress.ip_network(ip_cidr, strict=False)
    for item in db.query(RadiusNasClient).all():
        if client is not None and item.id == client.id:
            continue
        other = _nas_network(item)
        if other is not None and other == network:
            raise ValueError(f"IP / 网段 {ip_cidr} 已被 NAS 客户端「{item.name}」使用")
    vendor = str(payload.get("vendor") or "generic").strip().lower()
    if vendor not in VENDOR_VALUES:
        raise ValueError("厂商类型不正确")
    secret_raw = str(payload.get("shared_secret") or "")
    secret_enc = client.shared_secret_enc if client is not None else ""
    if secret_raw.strip():
        secret_enc = encrypt_value(secret_raw)
    if not secret_enc:
        raise ValueError("请填写 NAS 共享密钥")
    if client is None:
        client = RadiusNasClient()
        db.add(client)
    client.name = name
    client.ip_cidr = ip_cidr
    client.vendor = vendor
    client.shared_secret_enc = secret_enc
    client.enabled = bool(payload.get("enabled", True))
    client.description = str(payload.get("description") or "").strip()
    db.commit()
    db.refresh(client)
    invalidate_radius_runtime_cache()
    return client


def _try_decrypt(value: str | None, label: str) -> str:
    if not value:
        return ""
    try:
        return decrypt_value(value)
    except Exception:
        logger.exception("解密 %s 失败，请重新保存对应配置", label)
        return ""


def resolve_radius_nas(
    db: Session, source_ip: str = "", nas_ip: str = ""
) -> dict[str, Any]:
    """根据请求来源解析 NAS 客户端、共享密钥与厂商。

    优先使用匹配到的 NAS 客户端独立密钥；未匹配或独立密钥不可用时回退全局默认密钥。
    """
    config = get_radius_builtin_config_dict(db)
    clients = _load_enabled_nas_clients(db)
    matched: dict[str, Any] | None = None
    for ip_text in (source_ip, nas_ip):
        text = str(ip_text or "").strip()
        if not text:
            continue
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            continue
        matches: list[tuple[int, int, dict[str, Any]]] = []
        for item in clients:
            network = item["network"]
            if network is None or network.version != address.version:
                continue
            if address in network:
                matches.append((network.prefixlen, item["id"], item))
        if matches:
            matches.sort(key=lambda pair: (-pair[0], pair[1]))
            matched = matches[0][2]
            break
    nas_name = matched["name"] if matched is not None else (source_ip or nas_ip or "")
    vendor = (
        matched["vendor"]
        if matched is not None and matched["vendor"] in VENDOR_VALUES
        else config["default_vendor"]
    )
    secret = ""
    secret_source = "none"
    if matched is not None:
        secret = _try_decrypt(
            matched["shared_secret_enc"],
            f"NAS 客户端「{matched['name']}」共享密钥",
        )
        if secret:
            secret_source = "nas_client"
    if not secret:
        default_secret = _try_decrypt(
            config.get("default_secret_enc"), "RADIUS 全局默认共享密钥"
        )
        if default_secret:
            secret = default_secret
            secret_source = "default"
    # nas_client 返回轻量字典（id/name/vendor），调用方仅使用 nas_client_id 等字段
    return {
        "config": config,
        "nas_client": matched,
        "nas_client_id": matched["id"] if matched is not None else None,
        "nas_name": nas_name,
        "vendor": vendor,
        "secret": secret,
        "secret_source": secret_source,
    }


# ==================== 授权策略 ====================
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
        "privilege": policy.privilege,
        "vlan_id": policy.vlan_id,
        "filter_id": policy.filter_id or "",
        "session_timeout": policy.session_timeout,
        "idle_timeout": policy.idle_timeout,
        "custom_attrs": policy.custom_attrs or [],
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
    match_type = str(payload.get("match_type") or "all").strip()
    if match_type not in POLICY_MATCH_TYPES:
        raise ValueError("匹配方式不正确")
    match_value = str(payload.get("match_value") or "").strip()
    if match_type != "all" and not match_value:
        raise ValueError("按用户、AD 组或角色匹配时必须填写匹配内容")
    if match_type == "role":
        match_value = match_value.lower()
        if match_value not in POLICY_ROLE_VALUES:
            raise ValueError("按平台角色匹配时匹配内容仅支持 admin / approver / viewer")
    action = str(payload.get("action") or "allow").strip()
    if action not in ("allow", "deny"):
        raise ValueError("授权动作不正确")
    try:
        privilege = int(payload.get("privilege", 1))
        vlan_id = int(payload.get("vlan_id", 0))
        session_timeout = int(payload.get("session_timeout", 0))
        idle_timeout = int(payload.get("idle_timeout", 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("权限等级、VLAN 与超时时间必须为整数") from exc
    if privilege < 0 or privilege > 15:
        raise ValueError("权限等级必须在 0-15 之间")
    if vlan_id < 0 or vlan_id > 4094:
        raise ValueError("VLAN ID 必须在 0-4094 之间（0 表示不下发）")
    if session_timeout < 0 or session_timeout > 86400:
        raise ValueError("Session-Timeout 必须在 0-86400 秒之间")
    if idle_timeout < 0 or idle_timeout > 86400:
        raise ValueError("Idle-Timeout 必须在 0-86400 秒之间")
    filter_id = str(payload.get("filter_id") or "").strip()
    if len(filter_id) > 255:
        raise ValueError("Filter-Id 不能超过 255 个字符")
    try:
        custom_attrs = normalize_custom_attrs(payload.get("custom_attrs"))
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    if policy is None:
        policy = RadiusPolicy()
        db.add(policy)
    policy.name = name
    policy.priority = max(1, min(int(payload.get("priority") or 100), 9999))
    policy.match_type = match_type
    policy.match_value = "" if match_type == "all" else match_value
    policy.action = action
    policy.privilege = privilege
    policy.vlan_id = vlan_id
    policy.filter_id = filter_id
    policy.session_timeout = session_timeout
    policy.idle_timeout = idle_timeout
    policy.custom_attrs = custom_attrs
    policy.enabled = bool(payload.get("enabled", True))
    policy.remark = str(payload.get("remark") or "").strip()
    db.commit()
    db.refresh(policy)
    return policy


def _group_match_keys(groups: list[str] | None) -> set[str]:
    """把 AD 组 DN / CN 展开为比较键：完整 DN、首段 RDN、CN 名称均支持匹配。"""
    keys: set[str] = set()
    for raw in groups or []:
        text = str(raw or "").strip()
        if not text:
            continue
        keys.add(text.casefold())
        first = text.split(",", 1)[0].strip()
        if first:
            keys.add(first.casefold())
            if "=" in first:
                keys.add(first.split("=", 1)[1].strip().casefold())
        if text.casefold().startswith("cn="):
            keys.add(text[3:].split(",", 1)[0].strip().casefold())
    keys.discard("")
    return keys


def evaluate_authorization(
    db: Session,
    username: str,
    groups: list[str] | None = None,
    role: str = "",
) -> dict[str, Any]:
    """按优先级匹配授权策略（数值越小越先匹配），未命中任何策略默认拒绝。"""
    name = str(username or "").strip().casefold()
    group_keys = _group_match_keys(groups)
    role_key = str(role or "").strip().casefold()
    for policy in get_policy_list(db):
        if not policy.enabled:
            continue
        matched = False
        if policy.match_type == "all":
            matched = True
        elif policy.match_type == "user":
            matched = name == str(policy.match_value or "").strip().casefold()
        elif policy.match_type == "group":
            expected = str(policy.match_value or "").strip()
            if expected:
                matched = _group_match_keys([expected]).intersection(group_keys) != set()
        elif policy.match_type == "role":
            expected = str(policy.match_value or "").strip().casefold()
            matched = bool(expected) and role_key == expected
        if not matched:
            continue
        return {
            "matched": True,
            "policy_id": policy.id,
            "policy_name": policy.name,
            "action": policy.action,
            "privilege": policy.privilege,
            "vlan_id": policy.vlan_id,
            "filter_id": policy.filter_id or "",
            "session_timeout": policy.session_timeout,
            "idle_timeout": policy.idle_timeout,
            "custom_attrs": policy.custom_attrs or [],
        }
    return {
        "matched": False,
        "policy_id": None,
        "policy_name": "",
        "action": "deny",
        "privilege": 0,
        "vlan_id": 0,
        "filter_id": "",
        "session_timeout": 0,
        "idle_timeout": 0,
        "custom_attrs": [],
        "reason": "未命中任何授权策略，默认拒绝",
    }


# ==================== 认证源（本地用户 / AD 域） ====================
def _username_candidates(raw: str) -> list[str]:
    """兼容 DOMAIN\\user、user@domain 写法，返回用于查找 / AD 绑定的候选用户名。"""
    name = str(raw or "").strip()
    result: list[str] = []
    if "\\" in name:
        result.append(name.split("\\", 1)[1].strip())
    if "@" in name:
        result.append(name.split("@", 1)[0].strip())
    result.append(name)
    deduped: list[str] = []
    seen: set[str] = set()
    for item in result:
        if item and item.casefold() not in seen:
            seen.add(item.casefold())
            deduped.append(item)
    return deduped


def _find_radius_user(db: Session, raw_username: str) -> User | None:
    for candidate in _username_candidates(raw_username):
        user = db.query(User).filter(User.username == candidate).first()
        if user is not None:
            return user
        user = (
            db.query(User)
            .filter(func.lower(User.username) == candidate.lower())
            .first()
        )
        if user is not None:
            return user
    return None


def authenticate_radius_user(
    db: Session,
    username: str,
    password: str,
    config: dict[str, Any] | None = None,
) -> tuple[bool, str, str, str, User | None]:
    """按配置认证本地用户或 AD 域账号。

    返回 (是否通过, 失败原因, 认证源 local/ldap, 实际认证用户名, User 或 None)。
    AD 认证源直接使用 ldap.* 配置与 bind 校验，可认证未同步到平台但存在于 AD 的账号。
    """
    raw = str(username or "").strip()
    pwd = str(password or "")
    candidates = _username_candidates(raw)
    resolved = candidates[0] if candidates else raw
    if not raw or not pwd:
        return False, "用户名或密码错误", "", resolved, None
    config = config or get_radius_builtin_config_dict(db)
    user = _find_radius_user(db, raw)
    if user is not None:
        resolved = user.username
    if user is not None and (user.source or "local") == "ldap" and not config.get("allow_ldap"):
        return (
            False,
            "该账号为 AD 域账号，RADIUS 服务端未启用 AD 域认证源",
            "ldap",
            resolved,
            user,
        )
    sources = (
        ["local", "ldap"]
        if config.get("auth_order") != "ldap_first"
        else ["ldap", "local"]
    )
    allowed = {
        "local": bool(config.get("allow_local")),
        "ldap": bool(config.get("allow_ldap")),
    }
    last_reason = "用户名或密码错误"
    for source in sources:
        if not allowed.get(source):
            continue
        if source == "local":
            if user is None or (user.source or "local") != "local":
                continue
            if not user.is_active:
                return False, "账号已禁用", "local", resolved, user
            if verify_password(pwd, user.hashed_password):
                return True, "", "local", resolved, user
            last_reason = "用户名或密码错误"
            continue
        # AD 域认证
        if user is not None and (user.source or "local") == "ldap" and not user.is_active:
            return False, "账号已禁用", "ldap", resolved, user
        try:
            ok, reason = authenticate_ldap_user(db, resolved, pwd)
        except LdapSyncError as exc:
            last_reason = str(exc)
            continue
        except Exception:
            logger.exception("AD 域用户 %s 认证异常", resolved)
            last_reason = "AD 域认证异常，请检查 AD 域配置"
            continue
        if ok:
            return True, "", "ldap", resolved, user
        if "未找到" in (reason or ""):
            # 本地同名账号已存在时保持通用提示，避免对外泄露账号是否存在
            if user is None:
                last_reason = reason or "AD 域中未找到该账号"
            continue
        return False, reason or "AD 域认证失败", "ldap", resolved, user
    return False, last_reason, "", resolved, user


def parse_groups_input(raw: Any) -> list[str]:
    """解析测试表单中逗号分隔的 AD 组字符串。"""
    text = str(raw or "").replace("，", ",")
    return [item.strip() for item in text.split(",") if item.strip()]


def simulate_radius_auth(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """不经过 UDP，按与真实 Access-Request 相同的认证 / 授权逻辑模拟一次认证测试。"""
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    config = get_radius_builtin_config_dict(db)
    nas_client: RadiusNasClient | None = None
    nas_client_id = payload.get("nas_client_id")
    if nas_client_id:
        try:
            nas_client = db.get(RadiusNasClient, int(nas_client_id))
        except (TypeError, ValueError):
            nas_client = None
    vendor = (
        nas_client.vendor
        if nas_client is not None and (nas_client.vendor or "") in VENDOR_VALUES
        else config["default_vendor"]
    )
    ok, reason, auth_source, resolved_username, user = authenticate_radius_user(
        db, username, password, config
    )
    if not ok:
        return {
            "ok": False,
            "status": "reject",
            "reply_code": RADIUS_ACCESS_REJECT,
            "reply_message": reason or "认证失败",
            "auth_source": auth_source,
            "username": resolved_username or username,
            "groups": [],
            "authorization": None,
            "reply_attributes": [],
            "vendor": vendor,
        }
    groups: list[str] = []
    if payload.get("groups"):
        groups = parse_groups_input(payload.get("groups"))
    elif auth_source == "ldap" and resolved_username:
        groups = get_ad_user_groups(db, resolved_username)
    role = user.role if user is not None else ""
    authorization = evaluate_authorization(db, resolved_username, groups, role)
    if authorization.get("action") != "allow":
        return {
            "ok": False,
            "status": "reject",
            "reply_code": RADIUS_ACCESS_REJECT,
            "reply_message": authorization.get("reason") or "未命中授权策略，默认拒绝",
            "auth_source": auth_source,
            "username": resolved_username,
            "groups": groups,
            "authorization": authorization,
            "reply_attributes": [],
            "vendor": vendor,
        }
    _, described = build_authorization_attributes(authorization, vendor)
    return {
        "ok": True,
        "status": "accept",
        "reply_code": RADIUS_ACCESS_ACCEPT,
        "reply_message": "认证通过",
        "auth_source": auth_source,
        "username": resolved_username,
        "groups": groups,
        "role": role,
        "authorization": authorization,
        "reply_attributes": described,
        "vendor": vendor,
    }


# ==================== 审计日志与计费会话 ====================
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


# ==================== 运行时状态心跳 ====================
def get_radius_runtime_status(db: Session) -> dict[str, Any]:
    state = db.get(RadiusRuntimeState, 1)
    now = utcnow()
    if state is None:
        return {
            "online": False,
            "message": "未检测到 RADIUS 服务进程心跳，请确认独立 RADIUS 服务进程已启动",
            "hostname": "",
            "pid": 0,
            "auth_port": 0,
            "acct_port": 0,
            "started_at": None,
            "heartbeat_at": None,
            "auth_requests": 0,
            "auth_accepts": 0,
            "auth_rejects": 0,
            "acct_requests": 0,
        }
    heartbeat = _as_utc(state.heartbeat_at)
    online = bool(
        heartbeat is not None and (now - heartbeat).total_seconds() <= RUNTIME_ONLINE_SECONDS
    )
    if online:
        message = "RADIUS 服务运行中"
    elif heartbeat is None:
        message = "RADIUS 服务已停止（无有效心跳）"
    else:
        message = "RADIUS 服务心跳超时，请确认独立 RADIUS 服务进程正在运行"
    return {
        "online": online,
        "message": message,
        "hostname": state.hostname or "",
        "pid": state.pid or 0,
        "auth_port": state.auth_port or 0,
        "acct_port": state.acct_port or 0,
        "started_at": state.started_at,
        "heartbeat_at": state.heartbeat_at,
        "auth_requests": state.auth_requests or 0,
        "auth_accepts": state.auth_accepts or 0,
        "auth_rejects": state.auth_rejects or 0,
        "acct_requests": state.acct_requests or 0,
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
    auth_requests: int = 0,
    auth_accepts: int = 0,
    auth_rejects: int = 0,
    acct_requests: int = 0,
) -> None:
    """独立 RADIUS 服务进程定期写入心跳与请求计数。"""
    state = db.get(RadiusRuntimeState, 1)
    now = utcnow()
    if state is None:
        state = RadiusRuntimeState(id=1)
        db.add(state)
    state.instance_id = instance_id or ""
    state.hostname = hostname or ""
    state.pid = int(pid or 0)
    state.auth_port = int(auth_port or 0)
    state.acct_port = int(acct_port or 0)
    state.started_at = started_at
    state.heartbeat_at = now
    state.auth_requests = int(auth_requests)
    state.auth_accepts = int(auth_accepts)
    state.auth_rejects = int(auth_rejects)
    state.acct_requests = int(acct_requests)
    state.updated_at = now
    db.commit()


def mark_radius_runtime_stopped(db: Session, instance_id: str = "") -> None:
    state = db.get(RadiusRuntimeState, 1)
    if state is None:
        return
    if instance_id and state.instance_id and state.instance_id != instance_id:
        return
    state.heartbeat_at = None
    state.updated_at = utcnow()
    db.commit()


# ==================== 内置 RADIUS 报文处理 ====================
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

    def write_log(status: str, code: int | None, message: str, extra: dict[str, Any] | None = None) -> None:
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
            "仅支持 PAP（User-Password）认证"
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


# ==================== Accounting-Request 处理 ====================
def _decode_gigawords(packet: dict[str, Any], low_attr: int, high_attr: int) -> int | None:
    low = decode_uint(first_attribute(packet, low_attr))
    if low is None:
        return None
    high = decode_uint(first_attribute(packet, high_attr)) or 0
    return (int(high) << 32) + int(low)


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

    if not secret:
        add_audit_log(
            db,
            event_type="accounting",
            status="error",
            username=username,
            nas_client_id=nas_client_id,
            nas_name=nas_name,
            reply_message="未匹配到可用共享密钥（请配置 NAS 客户端独立密钥或全局默认密钥）",
            nas_ip=nas_ip,
            nas_identifier=nas_identifier,
            calling_station_id=calling_station_id,
            called_station_id=called_station_id,
            session_id=session_id,
            detail=base_detail,
            created_by="radius-server",
        )
        return None

    # 校验 Accounting-Request 鉴权字（Response Authenticator 使用同一密钥计算）
    secret_bytes = secret.encode("utf-8")
    if not verify_accounting_authenticator(packet, secret_bytes):
        add_audit_log(
            db,
            event_type="accounting",
            status="error",
            username=username,
            nas_client_id=nas_client_id,
            nas_name=nas_name,
            reply_message="Accounting-Request 鉴权失败，已丢弃请求",
            nas_ip=nas_ip,
            nas_identifier=nas_identifier,
            calling_station_id=calling_station_id,
            called_station_id=called_station_id,
            session_id=session_id,
            detail=base_detail,
            created_by="radius-server",
        )
        return None

    if not config.get("enabled"):
        add_audit_log(
            db,
            event_type="accounting",
            status="error",
            username=username,
            nas_client_id=nas_client_id,
            nas_name=nas_name,
            reply_message="内置 RADIUS 服务已停用",
            nas_ip=nas_ip,
            nas_identifier=nas_identifier,
            calling_station_id=calling_station_id,
            called_station_id=called_station_id,
            session_id=session_id,
            detail={**base_detail, "acct_status": "disabled"},
            created_by="radius-server",
        )
        return None

    acct_status_type = decode_uint(first_attribute(packet, ATTR_ACCT_STATUS_TYPE)) or 0
    acct_status = ACCT_STATUS_TYPES.get(int(acct_status_type), f"unknown-{acct_status_type}")
    status_label = ACCT_STATUS_LABELS.get(acct_status, f"计费事件({acct_status_type})")
    framed_ip = decode_ipaddr(first_attribute(packet, ATTR_FRAMED_IP_ADDRESS))
    acct_session_time = decode_uint(first_attribute(packet, ATTR_ACCT_SESSION_TIME))
    input_octets = _decode_gigawords(packet, ATTR_ACCT_INPUT_OCTETS, 52)
    output_octets = _decode_gigawords(packet, ATTR_ACCT_OUTPUT_OCTETS, 53)
    # Acct-Terminate-Cause 为整型枚举，转成可读名称；未知取值保留原始数字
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
    nas_port = decode_uint(first_attribute(packet, ATTR_NAS_PORT))
    acct_authentic = decode_uint(first_attribute(packet, ATTR_ACCT_AUTHENTIC))
    extra_detail: dict[str, Any] = {
        "acct_status_type": acct_status_type,
        "acct_status": acct_status,
        "nas_port": nas_port,
        "acct_authentic": acct_authentic,
        "framed_ip": framed_ip,
        "terminate_cause_code": terminate_cause_code,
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
            framed_ip=framed_ip,
            acct_status=acct_status,
            acct_session_time=acct_session_time,
            input_octets=input_octets,
            output_octets=output_octets,
            terminate_cause=terminate_cause,
            extra_detail=extra_detail,
        )

    detail = {
        **base_detail,
        **extra_detail,
        "acct_session_time": acct_session_time,
        "input_octets": input_octets,
        "output_octets": output_octets,
        "terminate_cause": terminate_cause,
    }
    add_audit_log(
        db,
        event_type="accounting",
        status="success",
        username=username,
        nas_client_id=nas_client_id,
        nas_name=nas_name,
        reply_code=5,
        reply_message=status_label,
        nas_ip=nas_ip,
        nas_identifier=nas_identifier,
        calling_station_id=calling_station_id,
        called_station_id=called_station_id,
        session_id=session_id,
        detail=detail,
        created_by="radius-server",
    )
    return build_accounting_response(
        packet["identifier"], packet["authenticator"], secret_bytes
    )


# ==================== 外部 RADIUS 转发与主备回退 ====================
def _external_candidates_for_request(
    db: Session, *, builtin_available: bool
) -> list[RadiusExternalServer]:
    """选择可尝试的外部服务器：仅使用心跳在线者；内置不可用时把离线者作为最后兜底。"""
    servers = [
        item for item in get_radius_external_servers(db) if bool(item.enabled)
    ]
    online = [item for item in servers if bool(item.online)]
    if builtin_available:
        return online
    offline = [item for item in servers if not bool(item.online)]
    return online + offline


def _external_attempt_summary(
    server: RadiusExternalServer,
    *,
    success: bool,
    latency_ms: int = 0,
    error: str = "",
    port: int | None = None,
) -> dict[str, Any]:
    return {
        "server_id": server.id,
        "server_name": server.name or "",
        "host": server.host or "",
        "port": int(port if port is not None else server.auth_port or 1812),
        "success": success,
        "latency_ms": int(latency_ms or 0),
        "error": error or "",
    }


def _forward_access_to_external(
    db: Session,
    raw: bytes,
    source_ip: str,
    packet: dict[str, Any],
    *,
    route_context: dict[str, Any],
    builtin_available: bool,
) -> dict[str, Any]:
    """把 Access-Request 转发给在线外部 RADIUS，并将响应重签后返回给 NAS。

    返回 {"response": bytes | None, "fatal": bool}；fatal=True 表示请求本身无效
    （共享密钥 / Message-Authenticator 校验失败等），不应再回退到内置处理。
    """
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
        "message_authenticator": ma_present,
        "request_attributes": describe_attributes(packet),
        **route_context,
        "backend": "external",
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
        return {"response": None, "fatal": True}
    secret_in_bytes = secret.encode("utf-8")
    if ma_present and not verify_message_authenticator(packet, secret_in_bytes):
        write_log("error", None, "Message-Authenticator 校验失败，已丢弃请求")
        return {"response": None, "fatal": True}

    routing = get_radius_failover_config_dict(db)
    timeout = float(routing["proxy_timeout_seconds"])
    candidates = _external_candidates_for_request(
        db, builtin_available=builtin_available
    )
    if not candidates:
        write_log(
            "error",
            None,
            "未配置已启用的外部 RADIUS 服务器"
            if not get_radius_external_servers(db)
            else "外部 RADIUS 无在线服务器",
            {"external_attempts": []},
        )
        return {"response": None, "fatal": False}

    attempts: list[dict[str, Any]] = []
    for server in candidates:
        secret_out = _try_decrypt(
            server.shared_secret_enc, f"外部 RADIUS「{server.name}」共享密钥"
        )
        if not secret_out:
            attempts.append(
                _external_attempt_summary(
                    server,
                    success=False,
                    error="共享密钥不可用",
                    port=server.auth_port,
                )
            )
            continue
        secret_out_bytes = secret_out.encode("utf-8")
        request_id = secrets.randbelow(256)
        started = time.monotonic()
        try:
            proxy_request = build_proxy_access_request(
                packet,
                secret_in_bytes,
                secret_out_bytes,
                identifier=request_id,
            )
            _raw_resp, response_packet, latency_ms = _udp_exchange(
                server.host,
                server.auth_port,
                proxy_request["raw"],
                timeout,
                expected_identifier=proxy_request["identifier"],
                validator=lambda resp, req=proxy_request, sec=secret_out_bytes: int(
                    resp["code"]
                )
                in (
                    RADIUS_ACCESS_ACCEPT,
                    RADIUS_ACCESS_REJECT,
                    RADIUS_ACCESS_CHALLENGE,
                )
                and verify_response_authenticator(
                    resp, req["authenticator"], sec
                ),
            )
        except Exception as exc:
            attempts.append(
                _external_attempt_summary(
                    server,
                    success=False,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    error=str(exc) or "转发失败",
                    port=server.auth_port,
                )
            )
            continue

        attempts.append(
            _external_attempt_summary(
                server,
                success=True,
                latency_ms=latency_ms,
                port=server.auth_port,
            )
        )
        response_code = int(response_packet["code"])
        response_attrs, response_had_ma = response_attributes_for_forward(
            response_packet
        )
        nas_response = build_response_packet(
            response_code,
            packet["identifier"],
            packet["authenticator"],
            secret_in_bytes,
            response_attrs,
            include_message_authenticator=ma_present or response_had_ma,
        )
        reply_message = decode_string(
            first_attribute(response_packet, ATTR_REPLY_MESSAGE)
        ).strip()
        if response_code == RADIUS_ACCESS_ACCEPT:
            status = "accept"
            reply_message = reply_message or "认证通过（外部 RADIUS 处理）"
        elif response_code == RADIUS_ACCESS_REJECT:
            status = "reject"
            reply_message = reply_message or "认证拒绝（外部 RADIUS 处理）"
        elif response_code == RADIUS_ACCESS_CHALLENGE:
            status = "challenge"
            reply_message = reply_message or "挑战认证（外部 RADIUS 处理）"
        else:
            status = "error"
            reply_message = reply_message or f"外部 RADIUS 返回未知响应码 {response_code}"
        write_log(
            status,
            response_code,
            reply_message,
            {
                "authentication": "external_forwarded",
                "external_attempts": attempts,
                "response_attributes": describe_attributes(response_packet),
            },
        )
        return {"response": nas_response, "fatal": False}

    write_log(
        "error",
        None,
        "外部 RADIUS 不可用或未响应",
        {"external_attempts": attempts},
    )
    return {"response": None, "fatal": False}


def _extract_accounting_detail(packet: dict[str, Any]) -> dict[str, Any]:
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


def _forward_accounting_to_external(
    db: Session,
    raw: bytes,
    source_ip: str,
    packet: dict[str, Any],
    *,
    route_context: dict[str, Any],
    builtin_available: bool,
) -> dict[str, Any]:
    """把 Accounting-Request 转发给在线外部 RADIUS；成功时同步维护本地计费会话与审计。"""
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
        **route_context,
        "backend": "external",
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
        return {"response": None, "fatal": True}
    secret_in_bytes = secret.encode("utf-8")
    if not verify_accounting_authenticator(packet, secret_in_bytes):
        write_log("error", None, "Accounting-Request 鉴权失败，已丢弃请求")
        return {"response": None, "fatal": True}

    routing = get_radius_failover_config_dict(db)
    timeout = float(routing["proxy_timeout_seconds"])
    candidates = _external_candidates_for_request(
        db, builtin_available=builtin_available
    )
    if not candidates:
        write_log(
            "error",
            None,
            "未配置已启用的外部 RADIUS 服务器"
            if not get_radius_external_servers(db)
            else "外部 RADIUS 无在线服务器",
            {"external_attempts": []},
        )
        return {"response": None, "fatal": False}

    attempts: list[dict[str, Any]] = []
    for server in candidates:
        secret_out = _try_decrypt(
            server.shared_secret_enc, f"外部 RADIUS「{server.name}」共享密钥"
        )
        if not secret_out:
            attempts.append(
                _external_attempt_summary(
                    server,
                    success=False,
                    error="共享密钥不可用",
                    port=server.acct_port,
                )
            )
            continue
        secret_out_bytes = secret_out.encode("utf-8")
        request_id = secrets.randbelow(256)
        started = time.monotonic()
        try:
            proxy_request = build_proxy_accounting_request(
                packet, secret_out_bytes, identifier=request_id
            )
            _raw_resp, _response_packet, latency_ms = _udp_exchange(
                server.host,
                server.acct_port,
                proxy_request["raw"],
                timeout,
                expected_identifier=proxy_request["identifier"],
                validator=lambda resp, req=proxy_request, sec=secret_out_bytes: int(
                    resp["code"]
                )
                == RADIUS_ACCOUNTING_RESPONSE
                and verify_response_authenticator(
                    resp, req["authenticator"], sec
                ),
            )
        except Exception as exc:
            attempts.append(
                _external_attempt_summary(
                    server,
                    success=False,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    error=str(exc) or "转发失败",
                    port=server.acct_port,
                )
            )
            continue

        attempts.append(
            _external_attempt_summary(
                server,
                success=True,
                latency_ms=latency_ms,
                port=server.acct_port,
            )
        )
        acct = _extract_accounting_detail(packet)
        if acct["acct_status"] in ("start", "interim", "stop"):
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
                acct_status=acct["acct_status"],
                acct_session_time=acct["acct_session_time"],
                input_octets=acct["input_octets"],
                output_octets=acct["output_octets"],
                terminate_cause=acct["terminate_cause"],
                extra_detail={
                    "acct_status_type": acct["acct_status_type"],
                    "acct_status": acct["acct_status"],
                    "nas_port": acct["nas_port"],
                    "acct_authentic": acct["acct_authentic"],
                    "framed_ip": acct["framed_ip"],
                    "terminate_cause_code": acct["terminate_cause_code"],
                },
            )
        write_log(
            "success",
            5,
            acct["status_label"],
            {
                "acct_status_type": acct["acct_status_type"],
                "acct_status": acct["acct_status"],
                "nas_port": acct["nas_port"],
                "acct_authentic": acct["acct_authentic"],
                "framed_ip": acct["framed_ip"],
                "terminate_cause_code": acct["terminate_cause_code"],
                "acct_session_time": acct["acct_session_time"],
                "input_octets": acct["input_octets"],
                "output_octets": acct["output_octets"],
                "terminate_cause": acct["terminate_cause"],
                "external_attempts": attempts,
            },
        )
        return {
            "response": build_accounting_response(
                packet["identifier"], packet["authenticator"], secret_in_bytes
            ),
            "fatal": False,
        }

    write_log(
        "error",
        None,
        "外部 RADIUS 不可用或未响应",
        {"external_attempts": attempts},
    )
    return {"response": None, "fatal": False}


# ==================== RADIUS 前置代理入口（主备选择与自动回退） ====================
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
        builtin_reason = "内置 RADIUS 未启用或不可用"
        builtin_ready = builtin_available
        if builtin_ready:
            # 逐请求确认存在匹配该 NAS 的共享密钥，否则内置无法处理，同样回退外部
            nas_ip_attr = decode_ipaddr(first_attribute(packet, ATTR_NAS_IP_ADDRESS))
            if not resolve_radius_nas(db, source_ip, nas_ip_attr or source_ip)["secret"]:
                builtin_ready = False
                builtin_reason = "内置 RADIUS 缺少匹配该 NAS 的共享密钥"
        if builtin_ready:
            try:
                response = handle_builtin_radius_access_request(
                    db, raw, source_ip, {"primary_source": primary}
                )
                return response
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
        builtin_reason = "内置 RADIUS 未启用或不可用"
        builtin_ready = builtin_available
        if builtin_ready:
            # 逐请求确认存在匹配该 NAS 的共享密钥，否则内置无法处理，同样回退外部
            nas_ip_attr = decode_ipaddr(first_attribute(packet, ATTR_NAS_IP_ADDRESS))
            if not resolve_radius_nas(db, source_ip, nas_ip_attr or source_ip)["secret"]:
                builtin_ready = False
                builtin_reason = "内置 RADIUS 缺少匹配该 NAS 的共享密钥"
        if builtin_ready:
            try:
                response = handle_builtin_radius_accounting_request(
                    db, raw, source_ip, {"primary_source": primary}
                )
                return response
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


# ==================== 后台认证测试与平台登录审计 ====================
def _sanitize_detail(payload: dict[str, Any]) -> dict[str, Any]:
    # 不保存明文密码
    return {key: value for key, value in payload.items() if key != "password"}


def run_radius_auth_test(
    log_id: int,
    payload: dict[str, Any],
    created_by: str = "",
) -> None:
    """后台执行模拟认证测试并回写预创建的待处理审计日志。"""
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
            "simulated": True,
            "request": _sanitize_detail(payload),
            "auth_source": result.get("auth_source") or "",
            "groups": result.get("groups") or [],
            "authorization": result.get("authorization"),
            "reply_attributes": result.get("reply_attributes") or [],
            "vendor": result.get("vendor") or "",
        }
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
