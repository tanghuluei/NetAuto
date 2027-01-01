"""反向代理来源信息解析。

统一处理从受信任反向代理（Nginx / 网关等）转发的客户端信息：
- `TRUSTED_PROXIES` 支持单个 IP、CIDR 网段与主机名（如 Compose 服务名 `web`）；
- 仅当直连来源命中受信任代理时才采信 `X-Forwarded-For` / `X-Forwarded-Proto`；
- 优先比对 IP / CIDR 字面量，只有配置了主机名且未命中时才解析主机名；
- 主机名解析在后台守护线程执行，请求线程仅做有界短暂等待，避免慢 DNS 阻塞请求；
- 解析结果带短 TTL 缓存，有效期按解析完成时刻计算；失败结果做短时负缓存，稍后自动重试。
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time

from fastapi import Request

from app.core.config import get_settings

ProxyAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# 主机名解析缓存的 TTL：成功结果缓存 60 秒，失败结果只缓存 5 秒，
# 避免容器启动顺序导致服务名暂时解析失败后长时间无法恢复。
_PROXY_DNS_TTL_SECONDS = 60.0
_PROXY_DNS_FAILURE_TTL_SECONDS = 5.0
# 请求线程等待本次发起的后台解析的最长时间（秒）；超时立即按未命中处理，
# 后台解析完成后仍会写入缓存，避免把慢 DNS 的耗时放大到请求链路。
_PROXY_DNS_WAIT_SECONDS = 0.2
# hostname -> (expires_at_monotonic, addresses)，expires_at 以解析完成时刻为基准
_PROXY_DNS_CACHE: dict[str, tuple[float, tuple[ProxyAddress, ...]]] = {}
# hostname -> 正在后台解析时用于唤醒等待者的事件
_PROXY_DNS_INFLIGHT: dict[str, threading.Event] = {}
_PROXY_DNS_LOCK = threading.Lock()
# 缓存代次：清空缓存后递增，阻止清空前发起的后台解析回写旧结果
_PROXY_DNS_GENERATION = 0


def _client_host(request: Request) -> str:
    """安全读取直连来源 IP；兼容测试桩等缺少 client 属性的请求对象。"""
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client is not None else ""
    return str(host or "")


def trusted_proxy_list() -> list[str]:
    """返回 `TRUSTED_PROXIES` 拆分后的配置项列表。"""
    return [item.strip() for item in (get_settings().trusted_proxies or "").split(",") if item.strip()]


def _getaddrinfo(hostname: str):
    """调用系统 getaddrinfo 获取主机名地址信息。

    独立封装为模块内函数，单元测试只替换该函数即可隔离主机名解析，
    避免直接替换全局 socket.getaddrinfo 被进程内其他线程的 DNS 调用干扰。
    """
    return socket.getaddrinfo(hostname, None)


def _parse_addrinfo(hostname: str) -> tuple[ProxyAddress, ...]:
    """执行一次主机名解析并归一化为去重 IP 元组；解析失败返回空元组。"""
    addresses: list[ProxyAddress] = []
    try:
        for info in _getaddrinfo(hostname):
            raw_ip = str(info[4][0])
            try:
                address = ipaddress.ip_address(raw_ip)
            except ValueError:
                continue
            if address not in addresses:
                addresses.append(address)
    except OSError:
        return ()
    return tuple(addresses)


def _start_hostname_resolution(
    hostname: str, event: threading.Event, generation: int
) -> None:
    """启动后台守护线程解析主机名，完成后按“完成时刻”写入 TTL 缓存。

    socket.getaddrinfo 在 Python 中没有超时参数，放到守护线程可保证慢 DNS
    既不阻塞请求线程，也不会在进程退出时拖住解释器关闭。
    """

    def worker() -> None:
        result: tuple[ProxyAddress, ...] = ()
        try:
            result = _parse_addrinfo(hostname)
        except Exception:
            # 解析过程中的未预期异常统一按解析失败处理，不能外泄到请求链路
            result = ()
        finally:
            completed_at = time.monotonic()
            ttl = _PROXY_DNS_TTL_SECONDS if result else _PROXY_DNS_FAILURE_TTL_SECONDS
            with _PROXY_DNS_LOCK:
                # clear_proxy_dns_cache() 之后忽略旧解析结果，避免污染新缓存
                if generation == _PROXY_DNS_GENERATION:
                    _PROXY_DNS_CACHE[hostname] = (completed_at + ttl, result)
                    if _PROXY_DNS_INFLIGHT.get(hostname) is event:
                        _PROXY_DNS_INFLIGHT.pop(hostname, None)
            event.set()

    thread = threading.Thread(
        target=worker,
        name=f"proxy-dns-{hostname}",
        daemon=True,
    )
    try:
        thread.start()
    except Exception:
        # 无法创建后台线程时写入短时失败缓存（同样按完成时刻计时），避免请求反复重试
        completed_at = time.monotonic()
        with _PROXY_DNS_LOCK:
            if generation == _PROXY_DNS_GENERATION:
                _PROXY_DNS_CACHE[hostname] = (
                    completed_at + _PROXY_DNS_FAILURE_TTL_SECONDS,
                    (),
                )
                if _PROXY_DNS_INFLIGHT.get(hostname) is event:
                    _PROXY_DNS_INFLIGHT.pop(hostname, None)
        event.set()


def _resolve_hostname(hostname: str) -> tuple[ProxyAddress, ...]:
    """获取主机名对应的 IP 集合（有界等待，不在请求线程同步解析 DNS）。

    命中有效缓存直接返回；未命中时启动后台解析（同一主机名同时只保留一个解析任务），
    仅发起解析的调用最多等待 `_PROXY_DNS_WAIT_SECONDS` 秒，超时立即返回空元组
    （按未命中受信任代理处理，安全失败）；解析完成后按完成时刻写入正 / 负缓存。
    """
    now = time.monotonic()
    owns_resolution = False
    generation = 0
    with _PROXY_DNS_LOCK:
        cached = _PROXY_DNS_CACHE.get(hostname)
        if cached is not None and cached[0] > now:
            return cached[1]
        event = _PROXY_DNS_INFLIGHT.get(hostname)
        if event is None:
            event = threading.Event()
            _PROXY_DNS_INFLIGHT[hostname] = event
            owns_resolution = True
            generation = _PROXY_DNS_GENERATION
    if not owns_resolution:
        # 已有同名解析在进行中：不叠加等待，直接按未命中处理
        return ()
    _start_hostname_resolution(hostname, event, generation)
    event.wait(_PROXY_DNS_WAIT_SECONDS)
    with _PROXY_DNS_LOCK:
        cached = _PROXY_DNS_CACHE.get(hostname)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
    return ()


def clear_proxy_dns_cache() -> None:
    """清空主机名解析缓存并隔离进行中的旧解析结果（配置热更新或测试隔离时使用）。"""
    global _PROXY_DNS_GENERATION
    with _PROXY_DNS_LOCK:
        _PROXY_DNS_CACHE.clear()
        _PROXY_DNS_INFLIGHT.clear()
        _PROXY_DNS_GENERATION += 1


def is_trusted_proxy(host: str) -> bool:
    """判断直连来源是否为受信任反向代理。

    配置项支持：
    - 单个 IP（IPv4 / IPv6）；
    - CIDR 网段（如 `172.18.0.0/16`）；
    - 主机名（如 Docker Compose 服务名 `web`），解析其全部 A/AAAA 记录后比对。
    优先完成所有 IP / CIDR 字面量比对，仅配置了主机名且未命中时才触发后台解析。
    """
    if not host:
        return False
    try:
        address: ProxyAddress = ipaddress.ip_address(host)
    except ValueError:
        # 直连来源不是合法 IP 时无法与任何受信任代理项比对，无需触发主机名解析
        return False
    hostnames: list[str] = []
    for item in trusted_proxy_list():
        try:
            if "/" in item:
                if address in ipaddress.ip_network(item, strict=False):
                    return True
                continue
            try:
                target = ipaddress.ip_address(item)
            except ValueError:
                # 非 IP 字面量先收集，待所有 IP / CIDR 配置比对完再解析，避免无谓 DNS
                hostnames.append(item)
                continue
            if address == target:
                return True
        except ValueError:
            continue
    for hostname in hostnames:
        if address in _resolve_hostname(hostname):
            return True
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
