"""RADIUS 真实 UDP 认证测试。

与 simulate_radius_auth（仅复用内置认证逻辑）不同，本模块通过真实 UDP 向平台
RADIUS 服务监听端口发送标准 Access-Request（PAP + Message-Authenticator），
校验响应报文 Response Authenticator，用于验证：
- 共享密钥（NAS 独立密钥 / 全局默认密钥）是否正确；
- 监听地址与端口是否可达、独立 RADIUS 服务进程是否在线；
- 当前主备路由下的外部转发 / 自动回退完整链路是否可用。

测试日志由 run_radius_auth_test 回写到预创建的 pending 审计记录。
"""

from __future__ import annotations

import ipaddress
from typing import Any

from sqlalchemy.orm import Session

from app.models import RadiusNasClient
from app.radius.config import (
    get_radius_builtin_config_dict,
    get_radius_failover_config_dict,
    resolve_radius_nas,
)
from app.radius.constants import (
    ATTR_REPLY_MESSAGE,
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_CHALLENGE,
    RADIUS_ACCESS_REJECT,
    VENDOR_VALUES,
)
from app.radius.probe import _udp_exchange
from app.radius.protocol import (
    build_access_request_packet,
    decode_string,
    describe_attributes,
    first_attribute,
    verify_response_authenticator,
)
from app.radius.runtime import get_radius_runtime_status


def _representative_nas_ip(client: RadiusNasClient | None) -> str:
    """为指定 NAS 客户端生成一个落入其网段的代表性 NAS-IP-Address 属性值。"""
    if client is None:
        return ""
    raw = str(client.ip_cidr or "").strip()
    if not raw:
        return ""
    try:
        if "/" not in raw:
            return str(ipaddress.ip_address(raw))
        network = ipaddress.ip_network(raw, strict=False)
        first_host = next(network.hosts(), network.network_address)
        return str(first_host)
    except ValueError:
        return ""


def _resolve_local_target(db: Session) -> tuple[str, int]:
    """解析本机真实 UDP 测试目标地址与端口。"""
    runtime = get_radius_runtime_status(db)
    config = get_radius_builtin_config_dict(db)
    port = int(runtime.get("auth_port") or 0) or int(config.get("auth_port") or 1812)
    bind_host = str(runtime.get("bind_host") or config.get("bind_host") or "0.0.0.0")
    if bind_host in ("0.0.0.0", "*", ""):
        host = "127.0.0.1"
    elif bind_host == "::":
        host = "::1"
    else:
        host = bind_host
    return host, port


def run_udp_auth_test(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """通过真实 UDP 向本机 RADIUS 服务发起 Access-Request 认证测试。"""
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    runtime = get_radius_runtime_status(db)
    target_host, target_port = _resolve_local_target(db)
    target = f"{target_host}:{target_port}"
    base_result: dict[str, Any] = {
        "ok": False,
        "status": "error",
        "reply_code": None,
        "reply_message": "",
        "auth_source": "udp",
        "username": username,
        "groups": [],
        "authorization": None,
        "reply_attributes": [],
        "vendor": "",
        "udp_test": True,
        "target": target,
        "latency_ms": 0,
    }
    if not runtime.get("online"):
        base_result["reply_message"] = (
            "独立 RADIUS 服务进程未在线（无有效心跳），无法执行真实 UDP 测试"
        )
        return base_result

    nas_client: RadiusNasClient | None = None
    nas_client_id = payload.get("nas_client_id")
    if nas_client_id:
        try:
            nas_client = db.get(RadiusNasClient, int(nas_client_id))
        except (TypeError, ValueError):
            nas_client = None
    nas_ip_attr = str(payload.get("nas_ip") or "").strip()
    if not nas_ip_attr and nas_client is not None:
        nas_ip_attr = _representative_nas_ip(nas_client)
    # 服务端看到的来源 IP 通常是本机目标地址（通配监听时为 127.0.0.1），用相同输入解析密钥
    expected_source_ip = (
        target_host
        if target_host not in ("0.0.0.0", "::")
        else ("::1" if ":" in target_host else "127.0.0.1")
    )
    resolved_nas = resolve_radius_nas(db, expected_source_ip, nas_ip_attr)
    secret = str(resolved_nas.get("secret") or "")
    vendor = str(resolved_nas.get("vendor") or "generic")
    if vendor not in VENDOR_VALUES:
        vendor = "generic"
    base_result["vendor"] = vendor
    if not secret:
        base_result["reply_message"] = (
            "未匹配到可用共享密钥（请配置 NAS 客户端独立密钥或全局默认密钥）"
        )
        return base_result

    secret_bytes = secret.encode("utf-8")
    routing = get_radius_failover_config_dict(db)
    # 真实 UDP 测试可能需要经过外部转发与自动回退，超时覆盖整体转发预算并留出余量
    total_budget = float(routing.get("proxy_total_timeout_seconds") or 6)
    timeout = max(5.0, min(15.0, total_budget + 2.0))
    try:
        packet = build_access_request_packet(
            secret=secret_bytes,
            username=username,
            password=password,
            nas_identifier=str(payload.get("nas_identifier") or "netauto").strip()
            or "netauto",
            nas_ip=nas_ip_attr,
            calling_station_id=str(payload.get("calling_station_id") or "").strip(),
            called_station_id=str(payload.get("called_station_id") or "").strip(),
            include_message_authenticator=True,
        )
        request_auth = packet["authenticator"]
        _raw, response, latency_ms = _udp_exchange(
            target_host,
            target_port,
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
        )
    except Exception as exc:
        base_result["reply_message"] = f"真实 UDP 认证测试失败：{exc}"
        return base_result

    code = int(response["code"])
    reply_message = decode_string(first_attribute(response, ATTR_REPLY_MESSAGE)).strip()
    described = describe_attributes(response)
    result = {
        **base_result,
        "reply_code": code,
        "latency_ms": int(latency_ms),
        "reply_attributes": described,
        "reply_attributes_raw": described,
    }
    if code == RADIUS_ACCESS_ACCEPT:
        result["ok"] = True
        result["status"] = "accept"
        result["reply_message"] = reply_message or "认证通过（真实 UDP 测试）"
    elif code == RADIUS_ACCESS_REJECT:
        result["status"] = "reject"
        result["reply_message"] = reply_message or "认证拒绝（真实 UDP 测试）"
    elif code == RADIUS_ACCESS_CHALLENGE:
        result["status"] = "challenge"
        result["reply_message"] = reply_message or "挑战认证（真实 UDP 测试）"
    return result
