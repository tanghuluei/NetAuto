"""反向代理来源信息解析。

统一处理从受信任反向代理（Nginx / 网关等）转发的客户端信息：
- `TRUSTED_PROXIES` 支持单个 IP、CIDR 网段与主机名（如 Compose 服务名 `web`）；
- 仅当直连来源命中受信任代理时才采信 `X-Forwarded-For` / `X-Forwarded-Proto`；
- 主机名解析结果带短 TTL 缓存，避免每次请求都触发 DNS 查询；
- 解析失败（含启动早期服务尚未注册）只做短时负缓存，稍后自动重试。
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time

from fastapi import Request

from app.core.config import get_settings

# 主机名解析缓存的 TTL：成功结果缓存 60 秒，失败结果只缓存 5 秒，
# 避免容器启动顺序导致服务名暂时解析失败后长时间无法恢复。
_PROXY_DNS_TTL_SECONDS = 60.0
_PROXY_DNS_FAILURE_TTL_SECONDS = 5.0
_PROXY_DNS_CACHE: dict[str, tuple[float, tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]]] = {}
_PROXY_DNS_LOCK = threading.Lock()

ProxyAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _client_host(request: Request) -> str:
    """安全读取直连来源 IP；兼容测试桩等缺少 client 属性的请求对象。"""
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client is not None else ""
    return str(host or "")


def trusted_proxy_list() -> list[str]:
    """返回 `TRUSTED_PROXIES` 拆分后的配置项列表。"""
    return [item.strip() for item in (get_settings().trusted_proxies or "").split(",") if item.strip()]


def _resolve_hostname(hostname: str) -> tuple[ProxyAddress, ...]:
    """解析主机名为 IP 集合，结果按 TTL 缓存；无法解析时返回空元组。"""
    now = time.monotonic()
    with _PROXY_DNS_LOCK:
        cached = _PROXY_DNS_CACHE.get(hostname)
        if cached and cached[0] > now:
            return cached[1]
    addresses: list[ProxyAddress] = []
    try:
        for info in socket.getaddrinfo(hostname, None):
            raw_ip = str(info[4][0])
            try:
                address = ipaddress.ip_address(raw_ip)
            except ValueError:
                continue
            if address not in addresses:
                addresses.append(address)
    except OSError:
        addresses = []
    result = tuple(addresses)
    ttl = _PROXY_DNS_TTL_SECONDS if result else _PROXY_DNS_FAILURE_TTL_SECONDS
    with _PROXY_DNS_LOCK:
        _PROXY_DNS_CACHE[hostname] = (now + ttl, result)
    return result


def clear_proxy_dns_cache() -> None:
    """清空主机名解析缓存（配置热更新或测试隔离时使用）。"""
    with _PROXY_DNS_LOCK:
        _PROXY_DNS_CACHE.clear()


def is_trusted_proxy(host: str) -> bool:
    """判断直连来源是否为受信任反向代理。

    配置项支持：
    - 单个 IP（IPv4 / IPv6）；
    - CIDR 网段（如 `172.18.0.0/16`）；
    - 主机名（如 Docker Compose 服务名 `web`），解析其全部 A/AAAA 记录后比对。
    """
    if not host:
        return False
    try:
        address: ProxyAddress | None = ipaddress.ip_address(host)
    except ValueError:
        address = None
    for item in trusted_proxy_list():
        try:
            if "/" in item:
                if address is not None and address in ipaddress.ip_network(item, strict=False):
                    return True
                continue
            try:
                target = ipaddress.ip_address(item)
            except ValueError:
                # 非 IP 字面量按主机名处理，解析后与直连地址比对
                if address is not None and address in _resolve_hostname(item):
                    return True
                continue
            if address is not None and address == target:
                return True
        except ValueError:
            continue
    return False


def resolve_client_ip(request: Request) -> str:
    """解析客户端来源 IP。

    默认返回直连地址；仅当直连来源命中 `TRUSTED_PROXIES` 时才解析
    `X-Forwarded-For`。从右向左跳过受信任代理，取最右侧非代理地址作为客户端，
    防止客户端在请求头中自带伪造地址（Nginx 应覆盖式写入 X-Forwarded-For）。
    """
    client_host = _client_host(request)
    if not client_host:
        return ""
    if not is_trusted_proxy(client_host):
        return client_host
    headers = getattr(request, "headers", None)
    forwarded = headers.get("x-forwarded-for", "") if headers is not None else ""
    parsed: list[ProxyAddress] = []
    for raw in forwarded.split(","):
        token = raw.strip()
        if not token:
            continue
        try:
            parsed.append(ipaddress.ip_address(token))
        except ValueError:
            continue
    if not parsed:
        return client_host
    for address in reversed(parsed):
        if not is_trusted_proxy(str(address)):
            return str(address)
    return str(parsed[0])


def is_https_request(request: Request) -> bool:
    """判断请求是否来自 HTTPS。

    直连 scheme 为 https 时直接返回；否则当直连来源是受信任代理时采信
    `X-Forwarded-Proto`（多级代理取最左侧协议）。
    """
    if getattr(getattr(request, "url", None), "scheme", "") == "https":
        return True
    client_host = _client_host(request)
    if not client_host or not is_trusted_proxy(client_host):
        return False
    headers = getattr(request, "headers", None)
    proto = headers.get("x-forwarded-proto", "") if headers is not None else ""
    first = proto.split(",")[0].strip().lower() if proto else ""
    return first == "https"
