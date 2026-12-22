"""RADIUS 配置与资源管理：内置配置、主备路由、外部服务器、NAS 客户端与授权策略。"""

from __future__ import annotations

import ipaddress
import logging
import threading
import time
from typing import Any

from sqlalchemy.orm import Session

from app.core.crypto import decrypt_value, encrypt_value
from app.models import (
    RadiusBuiltinConfig,
    RadiusExternalServer,
    RadiusNasClient,
    RadiusPolicy,
    RadiusRoutingConfig,
)
from app.radius.constants import (
    AUTH_ORDER_VALUES,
    POLICY_MATCH_TYPES,
    POLICY_ROLE_VALUES,
    PRIMARY_SOURCE_VALUES,
    RADIUS_BUILTIN_DEFAULTS,
    RADIUS_ROUTING_DEFAULTS,
    RUNTIME_CONFIG_CACHE_SECONDS,
    VENDOR_LABELS,
    VENDOR_VALUES,
)
from app.radius.protocol import normalize_custom_attrs

logger = logging.getLogger(__name__)

_runtime_cache_lock = threading.Lock()
_builtin_config_cache: tuple[float, dict[str, Any]] | None = None
_nas_clients_cache: tuple[float, list[Any]] | None = None


def invalidate_radius_runtime_cache() -> None:
    """清空进程内 RADIUS 运行时短缓存，配置写入后立即生效。"""
    global _builtin_config_cache, _nas_clients_cache
    with _runtime_cache_lock:
        _builtin_config_cache = None
        _nas_clients_cache = None


def _try_decrypt(value: str | None, label: str) -> str:
    if not value:
        return ""
    try:
        return decrypt_value(value)
    except Exception:
        logger.exception("解密 %s 失败，请重新保存对应配置", label)
        return ""


# ==================== 内置 RADIUS 配置 ====================
def get_radius_builtin_config_dict(db: Session) -> dict[str, Any]:
    """读取内置 RADIUS 全局配置，数据库无记录时返回默认值。

    RADIUS 请求高频读取该配置，使用短 TTL 进程内缓存减少每包数据库查询；
    管理端保存后调用 invalidate 立即失效，其他进程最多 2 秒后生效。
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
    from app.radius.runtime import get_radius_runtime_status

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
    # 保存前清空短缓存，避免其他进程刚写入的配置被旧缓存覆盖
    invalidate_radius_runtime_cache()
    existing = db.get(RadiusBuiltinConfig, 1)
    current = get_radius_builtin_config_dict(db)
    next_data = dict(current)

    for key in ("enabled", "allow_local", "allow_ldap"):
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
    next_data["updated_by"] = username or ""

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


def normalize_proxy_source_ip(raw: Any) -> str:
    """校验外部转发时使用的本机源 IP（留空表示由系统路由自动选择）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return str(ipaddress.ip_address(text))
    except ValueError as exc:
        raise ValueError("转发源 IP 必须是合法的 IPv4 / IPv6 地址，或留空自动选择") from exc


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
        "probe_method": server.probe_method or "",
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
            server.acct_port,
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
        acct_port,
        secret_enc,
    ):
        # 地址 / 端口 / 密钥变更后旧心跳结论已失效，等待下一次主动探测刷新
        server.online = False
        server.latency_ms = 0
        server.probe_method = ""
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
        ("proxy_total_timeout_seconds", 6, 1, 60),
    ):
        try:
            value = int(data.get(key) or default)
        except (TypeError, ValueError):
            value = default
        data[key] = max(minimum, min(maximum, value))
    try:
        data["proxy_source_ip"] = normalize_proxy_source_ip(data.get("proxy_source_ip"))
    except ValueError:
        data["proxy_source_ip"] = ""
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
        "proxy_total_timeout_seconds": data["proxy_total_timeout_seconds"],
        "proxy_source_ip": data.get("proxy_source_ip") or "",
        "updated_by": data.get("updated_by") or "",
        "builtin_available": is_radius_builtin_available(db, builtin_config),
        "builtin_enabled": bool(builtin_config.get("enabled")),
        "external_enabled_total": len(enabled_external),
        "external_online_total": sum(1 for item in enabled_external if item.online),
    }


def save_radius_failover_config(
    db: Session, payload: dict[str, Any], username: str = ""
) -> RadiusRoutingConfig:
    """保存当前主用侧（内置 / 外部）与心跳探测、转发超时、源 IP 配置。"""
    # 保存前清空短缓存，确保基于最新数据库配置合并字段
    invalidate_radius_runtime_cache()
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
        ("proxy_timeout_seconds", "单次转发超时", 1, 30),
        ("proxy_total_timeout_seconds", "转发总超时", 1, 60),
    ):
        if key in payload and payload[key] is not None:
            try:
                value = int(payload[key])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{label}必须为整数") from exc
            if value < minimum or value > maximum:
                raise ValueError(f"{label}必须在 {minimum}-{maximum} 秒之间")
            next_data[key] = value
    if int(next_data["proxy_total_timeout_seconds"]) < int(next_data["proxy_timeout_seconds"]):
        raise ValueError("转发总超时必须大于等于单次转发超时")
    if "proxy_source_ip" in payload and payload["proxy_source_ip"] is not None:
        next_data["proxy_source_ip"] = normalize_proxy_source_ip(payload["proxy_source_ip"])
    if existing is None:
        existing = RadiusRoutingConfig(id=1)
        db.add(existing)
    for key in RADIUS_ROUTING_DEFAULTS:
        setattr(existing, key, next_data[key])
    existing.updated_by = username or ""
    db.commit()
    db.refresh(existing)
    return existing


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


def resolve_radius_nas(
    db: Session, source_ip: str = "", nas_ip: str = ""
) -> dict[str, Any]:
    """根据请求来源解析 NAS 客户端、共享密钥与厂商。

    优先使用匹配到的 NAS 客户端独立密钥；未匹配或独立密钥不可用时回退全局默认密钥。
    先按真实来源 IP 匹配，未命中时再按报文 Nas-IP-Address 属性匹配（兼容 NAT 与代理场景）。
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
