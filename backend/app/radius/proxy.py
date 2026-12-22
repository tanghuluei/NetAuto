"""外部 RADIUS 转发（Access-Request / Accounting-Request）与熔断退避。

增强点：
- 转发总时间预算：多台外部服务器共享 proxy_total_timeout_seconds，单次等待时间取
  min(proxy_timeout_seconds, 剩余预算)，避免多台依次超时导致 NAS 长时间无响应；
- 失败退避 / 熔断：UDP 超时、校验失败等运行期失败按服务器维度指数退避（5s 起，
  最长 60s），冷却期间跳过该服务器；任意一次转发成功或主动探测恢复即复位；
- 转发源 IP：按配置绑定本机出口 IP，外部 RADIUS 按源 IP 校验 NAS 时不再需要额外放行平台默认出口 IP；
- CHAP 兼容：代理改写 Request Authenticator 时自动补充 CHAP-Challenge（见 protocol 模块）；
- PAP / CHAP / EAP 语义保留：PAP 重加密、Message-Authenticator 重算、其余属性透传。
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from typing import Any

from sqlalchemy.orm import Session

from app.models import RadiusExternalServer
from app.radius.accounting import _extract_accounting_detail
from app.radius.audit import add_audit_log
from app.radius.config import (
    _try_decrypt,
    get_radius_external_servers,
    get_radius_failover_config_dict,
    resolve_radius_nas,
)
from app.radius.constants import (
    ATTR_ACCT_SESSION_ID,
    ATTR_CALLED_STATION_ID,
    ATTR_CALLING_STATION_ID,
    ATTR_MESSAGE_AUTHENTICATOR,
    ATTR_NAS_IDENTIFIER,
    ATTR_NAS_IP_ADDRESS,
    ATTR_REPLY_MESSAGE,
    ATTR_USER_NAME,
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_CHALLENGE,
    RADIUS_ACCESS_REJECT,
    RADIUS_ACCOUNTING_RESPONSE,
)
from app.radius.probe import _udp_exchange
from app.radius.protocol import (
    RadiusProtocolError,
    all_attributes,
    build_accounting_response,
    build_proxy_access_request,
    build_proxy_accounting_request,
    build_response_packet,
    decode_ipaddr,
    decode_string,
    describe_attributes,
    first_attribute,
    parse_packet,
    response_attributes_for_forward,
    verify_accounting_authenticator,
    verify_message_authenticator,
    verify_response_authenticator,
)
from app.radius.sessions import _upsert_radius_session

logger = logging.getLogger(__name__)

# 代理转发失败熔断参数：首次失败冷却 5 秒，连续失败逐次翻倍，最长 60 秒
PROXY_BREAKER_BASE_COOLDOWN_SECONDS = 5.0
PROXY_BREAKER_MAX_COOLDOWN_SECONDS = 60.0


class ProxyCircuitBreaker:
    """按外部服务器 ID 维护的进程内失败退避 / 熔断状态。"""

    def __init__(
        self,
        base_cooldown: float = PROXY_BREAKER_BASE_COOLDOWN_SECONDS,
        max_cooldown: float = PROXY_BREAKER_MAX_COOLDOWN_SECONDS,
    ) -> None:
        self.base_cooldown = max(0.5, float(base_cooldown))
        self.max_cooldown = max(self.base_cooldown, float(max_cooldown))
        self._lock = threading.Lock()
        self._failures: dict[int, int] = {}
        self._open_until: dict[int, float] = {}

    def is_open(self, server_id: int, now: float | None = None) -> bool:
        if not server_id:
            return False
        current = time.monotonic() if now is None else now
        with self._lock:
            return self._open_until.get(server_id, 0.0) > current

    def remaining(self, server_id: int, now: float | None = None) -> float:
        current = time.monotonic() if now is None else now
        with self._lock:
            return max(0.0, self._open_until.get(server_id, 0.0) - current)

    def record_failure(self, server_id: int) -> float:
        """记录一次运行期失败并返回本次冷却秒数。"""
        if not server_id:
            return 0.0
        with self._lock:
            failures = self._failures.get(server_id, 0) + 1
            self._failures[server_id] = failures
            cooldown = min(
                self.max_cooldown,
                self.base_cooldown * (2 ** min(failures - 1, 6)),
            )
            self._open_until[server_id] = time.monotonic() + cooldown
            return cooldown

    def record_success(self, server_id: int) -> None:
        if not server_id:
            return
        with self._lock:
            self._failures.pop(server_id, None)
            self._open_until.pop(server_id, None)

    def reset(self, server_id: int | None = None) -> None:
        with self._lock:
            if server_id is None:
                self._failures.clear()
                self._open_until.clear()
            else:
                self._failures.pop(server_id, None)
                self._open_until.pop(server_id, None)

    def snapshot(self, server_id: int) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            return {
                "failures": self._failures.get(server_id, 0),
                "cooldown_remaining_seconds": max(
                    0.0, self._open_until.get(server_id, 0.0) - now
                ),
            }


_proxy_breaker = ProxyCircuitBreaker()


def get_proxy_breaker() -> ProxyCircuitBreaker:
    return _proxy_breaker


def reset_proxy_breaker(server_id: int | None = None) -> None:
    """外部服务器探测恢复或配置变更时复位熔断状态。"""
    _proxy_breaker.reset(server_id)


def _external_candidates_for_request(
    db: Session, *, builtin_available: bool
) -> list[RadiusExternalServer]:
    """选择可尝试的外部服务器：熔断冷却中的跳过；内置可用时仅在线者，
    内置不可用时在线者优先、离线者作为最后兜底（保持原优先级顺序）。
    """
    servers = [
        item for item in get_radius_external_servers(db) if bool(item.enabled)
    ]
    now = time.monotonic()
    ready = [item for item in servers if not _proxy_breaker.is_open(int(item.id or 0), now)]
    if builtin_available:
        return [item for item in ready if bool(item.online)]
    online = [item for item in ready if bool(item.online)]
    offline = [item for item in ready if not bool(item.online)]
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


def _all_candidates_in_cooldown(db: Session, *, builtin_available: bool) -> bool:
    """判断是否所有可用外部服务器均处于熔断冷却中（用于审计提示）。"""
    servers = [
        item for item in get_radius_external_servers(db) if bool(item.enabled)
    ]
    if not servers:
        return False
    if builtin_available:
        filtered = [item for item in servers if bool(item.online)]
        if not filtered:
            return False
        servers = filtered
    now = time.monotonic()
    return all(
        _proxy_breaker.is_open(int(item.id or 0), now) for item in servers
    )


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
    total_budget = float(routing.get("proxy_total_timeout_seconds") or 6)
    proxy_source_ip = str(routing.get("proxy_source_ip") or "")
    candidates = _external_candidates_for_request(
        db, builtin_available=builtin_available
    )
    if not candidates:
        if _all_candidates_in_cooldown(db, builtin_available=builtin_available):
            message = "外部 RADIUS 均在失败熔断冷却中"
        elif not get_radius_external_servers(db):
            message = "未配置已启用的外部 RADIUS 服务器"
        else:
            message = "外部 RADIUS 无在线服务器"
        write_log("error", None, message, {"external_attempts": []})
        return {"response": None, "fatal": False}

    attempts: list[dict[str, Any]] = []
    deadline = time.monotonic() + total_budget
    budget_exhausted = False
    for server in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            budget_exhausted = True
            break
        attempt_timeout = min(timeout, remaining)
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
        except RadiusProtocolError as exc:
            write_log(
                "error",
                None,
                f"代理转发 Access-Request 报文改写失败：{exc}",
                {"external_attempts": attempts},
            )
            return {"response": None, "fatal": True}
        try:
            _raw_resp, response_packet, latency_ms = _udp_exchange(
                server.host,
                server.auth_port,
                proxy_request["raw"],
                attempt_timeout,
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
                source_ip=proxy_source_ip,
            )
        except Exception as exc:
            cooldown = _proxy_breaker.record_failure(int(server.id or 0))
            attempt = _external_attempt_summary(
                server,
                success=False,
                latency_ms=int((time.monotonic() - started) * 1000),
                error=str(exc) or "转发失败",
                port=server.auth_port,
            )
            attempt["breaker_cooldown_seconds"] = int(round(cooldown))
            attempts.append(attempt)
            continue

        _proxy_breaker.record_success(int(server.id or 0))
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

    if not budget_exhausted and time.monotonic() >= deadline:
        budget_exhausted = True
    write_log(
        "error",
        None,
        "外部 RADIUS 不可用或未响应"
        + ("（转发总超时预算已用尽）" if budget_exhausted else ""),
        {
            "external_attempts": attempts,
            "proxy_timeout_seconds": timeout,
            "proxy_total_timeout_seconds": total_budget,
            "budget_exhausted": budget_exhausted,
        },
    )
    return {"response": None, "fatal": False}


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
    total_budget = float(routing.get("proxy_total_timeout_seconds") or 6)
    proxy_source_ip = str(routing.get("proxy_source_ip") or "")
    candidates = _external_candidates_for_request(
        db, builtin_available=builtin_available
    )
    if not candidates:
        if _all_candidates_in_cooldown(db, builtin_available=builtin_available):
            message = "外部 RADIUS 均在失败熔断冷却中"
        elif not get_radius_external_servers(db):
            message = "未配置已启用的外部 RADIUS 服务器"
        else:
            message = "外部 RADIUS 无在线服务器"
        write_log("error", None, message, {"external_attempts": []})
        return {"response": None, "fatal": False}

    attempts: list[dict[str, Any]] = []
    deadline = time.monotonic() + total_budget
    budget_exhausted = False
    for server in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            budget_exhausted = True
            break
        attempt_timeout = min(timeout, remaining)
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
        except RadiusProtocolError as exc:
            write_log(
                "error",
                None,
                f"代理转发 Accounting-Request 报文改写失败：{exc}",
                {"external_attempts": attempts},
            )
            return {"response": None, "fatal": True}
        try:
            _raw_resp, _response_packet, latency_ms = _udp_exchange(
                server.host,
                server.acct_port,
                proxy_request["raw"],
                attempt_timeout,
                expected_identifier=proxy_request["identifier"],
                validator=lambda resp, req=proxy_request, sec=secret_out_bytes: int(
                    resp["code"]
                )
                == RADIUS_ACCOUNTING_RESPONSE
                and verify_response_authenticator(
                    resp, req["authenticator"], sec
                ),
                source_ip=proxy_source_ip,
            )
        except Exception as exc:
            cooldown = _proxy_breaker.record_failure(int(server.id or 0))
            attempt = _external_attempt_summary(
                server,
                success=False,
                latency_ms=int((time.monotonic() - started) * 1000),
                error=str(exc) or "转发失败",
                port=server.acct_port,
            )
            attempt["breaker_cooldown_seconds"] = int(round(cooldown))
            attempts.append(attempt)
            continue

        _proxy_breaker.record_success(int(server.id or 0))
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
            RADIUS_ACCOUNTING_RESPONSE,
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

    if not budget_exhausted and time.monotonic() >= deadline:
        budget_exhausted = True
    write_log(
        "error",
        None,
        "外部 RADIUS 不可用或未响应"
        + ("（转发总超时预算已用尽）" if budget_exhausted else ""),
        {
            "external_attempts": attempts,
            "proxy_timeout_seconds": timeout,
            "proxy_total_timeout_seconds": total_budget,
            "budget_exhausted": budget_exhausted,
        },
    )
    return {"response": None, "fatal": False}
