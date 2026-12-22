"""外部 RADIUS UDP 通信与主动心跳探测。

探测策略（兼容不支持 RFC 5997 Status-Server 的老旧设备）：
1. 优先发送 Status-Server 探测包（携带 Message-Authenticator）；
2. 若超时、无响应或响应校验失败，则在剩余时间预算内回退发送合成 Access-Request
   （随机不存在用户名 + 随机密码，携带 Message-Authenticator），收到合法的
   Access-Accept / Access-Reject / Access-Challenge（Response Authenticator 校验通过）
   同样证明外部 RADIUS 在线且共享密钥正确；
3. 记录实际生效的探测方式（status-server / access-request）供管理页面展示。

_udp_exchange 同时被代理转发复用，支持绑定本机转发源 IP、整体超时与 Identifier /
Response Authenticator 校验，DNS 解析放在线程池中避免拖死总超时。
"""

from __future__ import annotations

import ipaddress
import logging
import secrets
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.models import RadiusExternalServer
from app.models.base import utcnow
from app.radius.config import (
    _try_decrypt,
    get_radius_external_servers,
    get_radius_failover_config_dict,
)
from app.radius.constants import (
    MAX_PACKET_SIZE,
    PROBE_RESPONSE_CODES,
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_CHALLENGE,
    RADIUS_ACCESS_REJECT,
)
from app.radius.protocol import (
    RadiusProtocolError,
    build_access_request_packet,
    build_status_server_request,
    parse_packet,
    verify_response_authenticator,
)

logger = logging.getLogger(__name__)

# 外部 RADIUS 主动探测并发上限与 DNS 解析线程池，避免单台超时阻塞整轮探测
MAX_PARALLEL_EXTERNAL_PROBES = 8
_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="radius-dns")


class RadiusUdpError(OSError):
    """RADIUS UDP 通信异常基类。"""


class RadiusUdpTimeout(RadiusUdpError):
    """等待 RADIUS 响应超时。"""


class RadiusUdpInvalidResponse(RadiusUdpError):
    """收到响应但 Identifier 不匹配或校验失败。"""


def _udp_exchange(
    host: str,
    port: int,
    payload: bytes,
    timeout: float,
    *,
    expected_identifier: int,
    validator: Callable[[dict[str, Any]], bool],
    source_ip: str = "",
) -> tuple[bytes, dict[str, Any], int]:
    """发送 UDP 请求并等待匹配 Identifier 且通过校验的 RADIUS 响应。

    source_ip 非空时绑定本机出口源 IP（外部 RADIUS 按源 IP 校验 NAS 时必须配置）。
    返回值 (原始响应字节, 解析后的报文, 延迟毫秒)。
    """
    timeout = max(0.05, float(timeout))
    deadline = time.monotonic() + timeout
    source_raw = str(source_ip or "").strip()
    source_addr: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    if source_raw:
        try:
            source_addr = ipaddress.ip_address(source_raw)
        except ValueError as exc:
            raise RadiusUdpError("转发源 IP 格式不正确") from exc
    # getaddrinfo 无内置超时，放线程池并在剩余时间内等待，避免 DNS 异常拖死 UDP 总超时
    try:
        future = _DNS_EXECUTOR.submit(
            socket.getaddrinfo, host, int(port), 0, socket.SOCK_DGRAM
        )
        try:
            infos = future.result(timeout=max(0.1, timeout))
        except (TimeoutError, FuturesTimeoutError) as exc:
            future.cancel()
            raise RadiusUdpTimeout("解析服务器地址超时") from exc
    except RadiusUdpTimeout:
        raise
    except OSError as exc:
        raise RadiusUdpError(f"解析服务器地址失败：{exc}") from exc
    if not infos:
        raise RadiusUdpError("无法解析服务器地址")
    last_error = "等待响应超时"
    saw_invalid_response = False
    saw_timeout = False
    saw_transport_error = False
    matched_info = False
    for family, socktype, proto, _canonname, sockaddr in infos:
        if source_addr is not None:
            expected_family = (
                socket.AF_INET6 if source_addr.version == 6 else socket.AF_INET
            )
            if family != expected_family:
                continue
        matched_info = True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            saw_timeout = True
            break
        sock = socket.socket(family, socktype, proto)
        try:
            if source_addr is not None:
                try:
                    sock.bind((str(source_addr), 0))
                except OSError as exc:
                    last_error = f"绑定转发源 IP 失败：{exc}"
                    saw_transport_error = True
                    continue
            sock.settimeout(remaining)
            started = time.monotonic()
            try:
                sock.sendto(payload, sockaddr)
            except OSError as exc:
                last_error = str(exc) or "UDP 发送失败"
                saw_transport_error = True
                continue
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    saw_timeout = True
                    break
                sock.settimeout(remaining)
                try:
                    data, _addr = sock.recvfrom(MAX_PACKET_SIZE)
                except socket.timeout:
                    saw_timeout = True
                    break
                except ConnectionResetError as exc:
                    # Windows 下端口不可达可能以 ConnectionResetError 返回
                    last_error = f"UDP 端口不可达：{exc}"
                    saw_transport_error = True
                    break
                try:
                    packet = parse_packet(data)
                except RadiusProtocolError:
                    continue
                if packet["identifier"] != expected_identifier:
                    continue
                if not validator(packet):
                    saw_invalid_response = True
                    last_error = "响应校验失败（共享密钥或报文不匹配）"
                    continue
                latency_ms = max(1, int(round((time.monotonic() - started) * 1000)))
                return bytes(data), packet, latency_ms
        except OSError as exc:
            last_error = str(exc) or "UDP 通信失败"
            saw_transport_error = True
        finally:
            sock.close()
    if not matched_info and source_addr is not None:
        raise RadiusUdpError("转发源 IP 协议族与目标地址不匹配")
    if saw_invalid_response:
        raise RadiusUdpInvalidResponse(last_error)
    if saw_timeout and not saw_transport_error:
        raise RadiusUdpTimeout(last_error or "等待响应超时")
    if saw_timeout and not last_error:
        raise RadiusUdpTimeout("等待响应超时")
    raise RadiusUdpError(last_error or "UDP 通信失败")


def _probe_with_access_request(
    server: RadiusExternalServer,
    secret_bytes: bytes,
    timeout: float,
    *,
    source_ip: str = "",
) -> int:
    """用合成 Access-Request 探测外部 RADIUS，返回延迟毫秒。

    随机不存在用户名 + 随机密码；合法 Access-Accept / Access-Reject / Access-Challenge
    且 Response Authenticator 通过校验即说明服务器在线、端口可达且共享密钥一致。
    """
    packet = build_access_request_packet(
        secret=secret_bytes,
        username=f"netauto-probe-{secrets.token_hex(6)}",
        password=secrets.token_hex(12),
        nas_identifier="netauto-probe",
        include_message_authenticator=True,
    )
    request_auth = packet["authenticator"]
    _raw, _response_packet, latency_ms = _udp_exchange(
        server.host,
        server.auth_port,
        packet["raw"],
        timeout,
        expected_identifier=packet["identifier"],
        validator=lambda resp: int(resp["code"])
        in (
            RADIUS_ACCESS_ACCEPT,
            RADIUS_ACCESS_REJECT,
            RADIUS_ACCESS_CHALLENGE,
        )
        and verify_response_authenticator(resp, request_auth, secret_bytes),
        source_ip=source_ip,
    )
    return latency_ms


def probe_radius_external_server(
    server: RadiusExternalServer,
    timeout_seconds: float = 2.0,
    *,
    source_ip: str = "",
) -> dict[str, Any]:
    """主动探测外部 RADIUS：Status-Server 优先，失败时回退合成 Access-Request。"""
    total_started = time.monotonic()
    timeout = max(0.2, float(timeout_seconds))
    secret = _try_decrypt(
        server.shared_secret_enc, f"外部 RADIUS「{server.name}」共享密钥"
    )
    if not secret:
        return {
            "success": False,
            "latency_ms": 0,
            "error": "共享密钥不可用",
            "method": "",
        }
    secret_bytes = secret.encode("utf-8")
    packet_id = secrets.randbelow(256)
    first_error = ""
    # Status-Server 只分配一半时间预算，为回退 Access-Request 保留探测时间
    status_timeout = max(0.2, min(timeout, timeout * 0.5))
    try:
        payload, request_authenticator = build_status_server_request(
            packet_id, secret_bytes
        )
        _raw, _packet, latency_ms = _udp_exchange(
            server.host,
            server.auth_port,
            payload,
            status_timeout,
            expected_identifier=packet_id,
            validator=lambda packet: packet["code"] in PROBE_RESPONSE_CODES
            and verify_response_authenticator(
                packet, request_authenticator, secret_bytes
            ),
            source_ip=source_ip,
        )
        return {
            "success": True,
            "latency_ms": latency_ms,
            "error": "",
            "method": "status-server",
        }
    except (RadiusUdpTimeout, RadiusUdpInvalidResponse) as exc:
        first_error = str(exc) or "Status-Server 无有效响应"
    except Exception as exc:
        # DNS 解析失败 / 源 IP 绑定失败等与协议无关错误无需再回退
        return {
            "success": False,
            "latency_ms": 0,
            "error": str(exc) or "探测失败",
            "method": "",
        }

    remaining = timeout - (time.monotonic() - total_started)
    if remaining < 0.15:
        return {
            "success": False,
            "latency_ms": 0,
            "error": f"Status-Server 探测失败且剩余时间不足：{first_error}",
            "method": "",
        }
    try:
        _probe_with_access_request(
            server,
            secret_bytes,
            max(0.15, remaining),
            source_ip=source_ip,
        )
        latency_ms = max(1, int(round((time.monotonic() - total_started) * 1000)))
        return {
            "success": True,
            "latency_ms": latency_ms,
            "error": "",
            "method": "access-request",
        }
    except Exception as exc:
        return {
            "success": False,
            "latency_ms": 0,
            "error": f"Status-Server 失败（{first_error}），合成 Access-Request 探测失败：{exc}",
            "method": "",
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
        server.probe_method = str(result.get("method") or "")
        # 探测成功说明链路恢复，同步复位该服务器的代理熔断状态
        try:
            from app.radius.proxy import reset_proxy_breaker

            reset_proxy_breaker(int(server.id or 0))
        except Exception:
            pass
    else:
        server.online = False
        server.latency_ms = 0
        server.last_error = str(result.get("error") or "探测失败")
        server.consecutive_failures = int(server.consecutive_failures or 0) + 1
        server.probe_method = ""
    db.commit()
    return previous_online != bool(server.online)


def probe_and_update_radius_external_server(
    db: Session,
    server: RadiusExternalServer,
    timeout_seconds: float | None = None,
) -> bool:
    """执行一次外部服务器主动探测并写回在线 / 延迟 / 错误 / 探测方式。"""
    routing = get_radius_failover_config_dict(db)
    if timeout_seconds is None:
        timeout_seconds = float(routing["probe_timeout_seconds"])
    source_ip = str(routing.get("proxy_source_ip") or "")
    result = probe_radius_external_server(
        server, timeout_seconds, source_ip=source_ip
    )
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
    source_ip = str(routing.get("proxy_source_ip") or "")
    servers = [
        item
        for item in get_radius_external_servers(db)
        if bool(item.enabled)
    ]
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
            result = probe_radius_external_server(
                item, timeout, source_ip=source_ip
            )
            _apply_external_probe_result(probe_db, item, result)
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
