"""RADIUS 协议、代理转发、主动探测、去重缓存与真实 UDP 服务端集成测试。"""

from __future__ import annotations

import hashlib
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.crypto import encrypt_value  # noqa: E402
from app.core.db import Base  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.models import (  # noqa: E402
    RadiusAuditLog,
    RadiusExternalServer,
    RadiusSession,
    User,
)
from app.radius import proxy as proxy_module  # noqa: E402
from app.radius.accounting import handle_builtin_radius_accounting_request  # noqa: E402
from app.radius.audit import run_radius_auth_test  # noqa: E402
from app.radius.auth import authenticate_radius_user, simulate_radius_auth  # noqa: E402
from app.radius.builtin import handle_builtin_radius_access_request  # noqa: E402
from app.radius.config import (  # noqa: E402
    get_radius_builtin_config_dict,
    get_radius_failover_config_dict,
    invalidate_radius_runtime_cache,
    save_radius_builtin_config,
    save_radius_external_server,
    save_radius_failover_config,
    save_radius_nas_client,
    save_radius_policy,
)
from app.radius.constants import (  # noqa: E402
    ATTR_ACCT_SESSION_ID,
    ATTR_ACCT_STATUS_TYPE,
    ATTR_CALLED_STATION_ID,
    ATTR_CALLING_STATION_ID,
    ATTR_CHAP_CHALLENGE,
    ATTR_CHAP_PASSWORD,
    ATTR_FRAMED_IP_ADDRESS,
    ATTR_MESSAGE_AUTHENTICATOR,
    ATTR_NAS_IDENTIFIER,
    ATTR_REPLY_MESSAGE,
    ATTR_USER_NAME,
    ATTR_USER_PASSWORD,
    RADIUS_ACCESS_ACCEPT,
    RADIUS_ACCESS_CHALLENGE,
    RADIUS_ACCESS_REJECT,
    RADIUS_ACCESS_REQUEST,
    RADIUS_ACCOUNTING_REQUEST,
    RADIUS_ACCOUNTING_RESPONSE,
    RADIUS_STATUS_SERVER,
)
from app.radius.dedup import RequestDedupCache  # noqa: E402
from app.radius.gateway import (  # noqa: E402
    process_radius_access_request,
    process_radius_accounting_request,
)
from app.radius.probe import (  # noqa: E402
    RadiusUdpTimeout,
    _udp_exchange,
    probe_radius_external_server,
)
from app.radius.protocol import (  # noqa: E402
    RadiusProtocolError,
    all_attributes,
    build_access_request_packet,
    build_accounting_response,
    build_proxy_access_request,
    build_response_packet,
    decode_string,
    decrypt_user_password,
    encrypt_user_password,
    first_attribute,
    pack_attribute,
    pack_ipaddr,
    pack_string,
    pack_uint,
    parse_packet,
    verify_accounting_authenticator,
    verify_chap_password,
    verify_message_authenticator,
    verify_response_authenticator,
)
from app.radius.runtime import (  # noqa: E402
    get_radius_runtime_status,
    mark_radius_runtime_stopped,
    update_radius_runtime_state,
)
from app.servers import radius_server  # noqa: E402


class FakeRadiusServer:
    """本地真实 UDP 伪 RADIUS 服务器：用于探测与代理转发集成测试。"""

    def __init__(
        self,
        secret: bytes,
        *,
        support_status: bool = True,
        responder=None,
        reply_code: int = RADIUS_ACCESS_ACCEPT,
    ) -> None:
        self.secret = secret
        self.support_status = support_status
        self.responder = responder
        self.reply_code = reply_code
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self.received: list[dict] = []
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _make_reply(self, packet: dict) -> bytes | None:
        if packet["code"] == RADIUS_STATUS_SERVER:
            if not self.support_status:
                return None
            return build_response_packet(
                RADIUS_ACCESS_ACCEPT,
                packet["identifier"],
                packet["authenticator"],
                self.secret,
            )
        if self.responder is not None:
            result = self.responder(packet)
            if result is None:
                return None
            code, attrs = result
        else:
            code, attrs = self.reply_code, []
        return build_response_packet(
            code,
            packet["identifier"],
            packet["authenticator"],
            self.secret,
            attrs,
        )

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                packet = parse_packet(data)
            except RadiusProtocolError:
                continue
            self.received.append(packet)
            reply = self._make_reply(packet)
            if reply is not None:
                try:
                    self.sock.sendto(reply, addr)
                except OSError:
                    pass

    def close(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=2.0)
        try:
            self.sock.close()
        except OSError:
            pass


def build_accounting_request(
    secret: bytes,
    *,
    identifier: int = 77,
    username: str = "alice",
    status_type: int = 1,
    session_id: str = "sess-1",
    session_time: int = 10,
    input_octets: int | None = None,
    output_octets: int | None = None,
    framed_ip: str = "",
) -> bytes:
    """构造真实 Accounting-Request 报文并计算 Request Authenticator。"""
    attrs = [
        pack_string(ATTR_USER_NAME, username),
        pack_uint(ATTR_ACCT_STATUS_TYPE, status_type),
        pack_string(ATTR_ACCT_SESSION_ID, session_id),
        pack_uint(46, session_time),
    ]
    if input_octets is not None:
        attrs.append(pack_uint(42, input_octets))
    if output_octets is not None:
        attrs.append(pack_uint(43, output_octets))
    if framed_ip:
        attrs.append(pack_ipaddr(ATTR_FRAMED_IP_ADDRESS, framed_ip))
    body = b"".join(attrs)
    header = struct.pack("!BBH", RADIUS_ACCOUNTING_REQUEST, identifier, 20 + len(body))
    auth = hashlib.md5(header + b"\x00" * 16 + body + secret).digest()
    return header + auth + body


def udp_exchange_once(port: int, payload: bytes, timeout: float = 3.0) -> bytes:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(timeout)
        sock.sendto(payload, ("127.0.0.1", port))
        data, _addr = sock.recvfrom(4096)
        return data
    finally:
        sock.close()


class RadiusProtocolTest(unittest.TestCase):
    def test_user_password_roundtrip_and_chap_vector(self) -> None:
        secret = b"testing123"
        auth = b"0123456789abcdef"
        for password in ("Secret123", "p" * 16, "中文密码A1", "x" * 130, ""):
            cipher = encrypt_user_password(password, secret, auth)
            self.assertGreater(len(cipher), 0)
            self.assertEqual(len(cipher) % 16, 0)
            self.assertEqual(decrypt_user_password(cipher, secret, auth), password[:128])
        with self.assertRaises(RadiusProtocolError):
            decrypt_user_password(b"short", secret, auth)
        # CHAP 标准向量：MD5(ident + password + challenge)
        ident = b"\x05"
        challenge = b"chap-challenge-1"
        digest = hashlib.md5(ident + b"ChapPass1" + challenge).digest()
        self.assertTrue(verify_chap_password(ident + digest, challenge, "ChapPass1"))
        self.assertFalse(verify_chap_password(ident + digest, challenge, "WrongPass"))

    def test_message_authenticator_and_response_authenticator(self) -> None:
        secret = b"shared-secret"
        request = build_access_request_packet(
            secret=secret,
            username="alice",
            password="Secret123",
            identifier=9,
            authenticator=b"A" * 16,
            nas_identifier="nas-1",
            include_message_authenticator=True,
        )
        packet = parse_packet(request["raw"])
        self.assertTrue(verify_message_authenticator(packet, secret))
        self.assertFalse(verify_message_authenticator(packet, b"other-secret"))
        tampered = bytearray(request["raw"])
        tampered[-1] ^= 0xFF
        self.assertFalse(verify_message_authenticator(parse_packet(bytes(tampered)), secret))
        response = build_response_packet(
            RADIUS_ACCESS_ACCEPT,
            packet["identifier"],
            packet["authenticator"],
            secret,
            [pack_string(ATTR_REPLY_MESSAGE, "ok")],
            include_message_authenticator=True,
        )
        response_packet = parse_packet(response)
        self.assertEqual(response_packet["code"], RADIUS_ACCESS_ACCEPT)
        self.assertTrue(
            verify_response_authenticator(response_packet, packet["authenticator"], secret)
        )
        self.assertFalse(
            verify_response_authenticator(response_packet, packet["authenticator"], b"bad")
        )
        self.assertTrue(all_attributes(response_packet, ATTR_MESSAGE_AUTHENTICATOR))

    def test_parse_packet_rejects_malformed_frames(self) -> None:
        with self.assertRaises(RadiusProtocolError):
            parse_packet(b"\x01\x02")
        with self.assertRaises(RadiusProtocolError):
            parse_packet(struct.pack("!BBH", 1, 1, 25) + b"\x00" * 16)
        bad_attr = struct.pack("!BBH", 1, 1, 22) + b"\x00" * 16 + bytes([1, 5])
        with self.assertRaises(RadiusProtocolError):
            parse_packet(bad_attr)

    def test_proxy_rewrite_reencrypts_password_and_injects_chap_challenge(self) -> None:
        inbound = b"in-secret"
        outbound = b"out-secret"
        original_auth = b"B" * 16
        request = build_access_request_packet(
            secret=inbound,
            username="alice",
            password="Secret123",
            identifier=3,
            authenticator=original_auth,
            include_message_authenticator=True,
        )
        packet = parse_packet(request["raw"])
        rewritten = build_proxy_access_request(
            packet,
            inbound,
            outbound,
            identifier=88,
            authenticator=b"C" * 16,
        )
        new_packet = parse_packet(rewritten["raw"])
        self.assertEqual(new_packet["identifier"], 88)
        self.assertEqual(new_packet["authenticator"], b"C" * 16)
        self.assertTrue(verify_message_authenticator(new_packet, outbound))
        self.assertFalse(verify_message_authenticator(new_packet, inbound))
        decrypted = decrypt_user_password(
            first_attribute(new_packet, ATTR_USER_PASSWORD),
            outbound,
            new_packet["authenticator"],
        )
        self.assertEqual(decrypted, "Secret123")

        # CHAP 请求未带 CHAP-Challenge 时，代理补充原 Request Authenticator 作为挑战
        chap_attrs = [
            pack_attribute(ATTR_CHAP_PASSWORD, b"\x01" + b"\x00" * 16),
        ]
        body = pack_string(ATTR_USER_NAME, "bob") + b"".join(chap_attrs)
        header = struct.pack("!BBH", RADIUS_ACCESS_REQUEST, 5, 20 + len(body))
        raw = header + original_auth + body
        chap_packet = parse_packet(raw)
        rewritten_chap = build_proxy_access_request(
            chap_packet,
            inbound,
            outbound,
            identifier=89,
            authenticator=b"D" * 16,
        )
        parsed = parse_packet(rewritten_chap["raw"])
        self.assertEqual(
            first_attribute(parsed, ATTR_CHAP_CHALLENGE), original_auth
        )
        self.assertEqual(
            first_attribute(parsed, ATTR_CHAP_PASSWORD), b"\x01" + b"\x00" * 16
        )


class RadiusDedupCacheTest(unittest.TestCase):
    def test_cached_response_and_concurrent_merge(self) -> None:
        cache = RequestDedupCache(ttl_seconds=5.0)
        calls = {"count": 0}

        def factory() -> bytes:
            calls["count"] += 1
            return b"response-1"

        key = RequestDedupCache.make_key("auth", "10.0.0.1", b"payload")
        first, cached_first = cache.get_or_process(key, factory)
        second, cached_second = cache.get_or_process(key, factory)
        self.assertEqual(first, b"response-1")
        self.assertFalse(cached_first)
        self.assertEqual(second, b"response-1")
        self.assertTrue(cached_second)
        self.assertEqual(calls["count"], 1)

        # 并发重复请求合并等待首个请求结果
        started = threading.Event()
        release = threading.Event()
        concurrent_calls = {"count": 0}

        def slow_factory() -> bytes:
            concurrent_calls["count"] += 1
            started.set()
            release.wait(2.0)
            return b"response-2"

        results: list[tuple[bytes, bool]] = []

        def worker(idx: int) -> None:
            results.append(
                cache.get_or_process(
                    RequestDedupCache.make_key("acct", "10.0.0.2", b"same"),
                    slow_factory,
                )
            )

        t1 = threading.Thread(target=worker, args=(1,))
        t1.start()
        self.assertTrue(started.wait(1.0))
        t2 = threading.Thread(target=worker, args=(2,))
        t2.start()
        time.sleep(0.05)
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        self.assertEqual(concurrent_calls["count"], 1)
        self.assertEqual(len(results), 2)
        self.assertTrue(any(flag for _value, flag in results))

        cache.clear()
        self.assertFalse(cache.get_cached(key)[0])


class RadiusServiceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.temp_dir.name) / "radius-test.db"
        self.engine = create_engine(
            f"sqlite:///{db_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )
        self.db = self.Session()
        invalidate_radius_runtime_cache()
        proxy_module.reset_proxy_breaker()

    def tearDown(self) -> None:
        invalidate_radius_runtime_cache()
        proxy_module.reset_proxy_breaker()
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def seed_builtin_and_policy(self) -> None:
        save_radius_builtin_config(
            self.db,
            {
                "enabled": True,
                "bind_host": "127.0.0.1",
                "auth_port": 1812,
                "acct_port": 1813,
                "default_secret": "in-secret",
                "default_vendor": "cisco",
                "allow_local": True,
                "allow_ldap": False,
                "auth_order": "local_first",
            },
            "admin",
        )
        self.db.add(
            User(
                username="alice",
                full_name="Alice",
                hashed_password=hash_password("Secret123"),
                role="viewer",
                source="local",
                is_active=True,
            )
        )
        self.db.commit()
        save_radius_policy(
            self.db,
            {
                "name": "allow-all",
                "priority": 1,
                "match_type": "all",
                "match_value": "",
                "action": "allow",
                "privilege": 15,
                "vlan_id": 10,
                "filter_id": "",
                "session_timeout": 3600,
                "idle_timeout": 600,
                "custom_attrs": [],
                "enabled": True,
                "remark": "",
            },
        )


class RadiusConfigAndBuiltinTest(RadiusServiceTestBase):
    def test_config_validation_and_failover_new_fields(self) -> None:
        save_radius_builtin_config(
            self.db,
            {
                "enabled": True,
                "bind_host": "127.0.0.1",
                "auth_port": 1812,
                "acct_port": 1813,
                "default_secret": "in-secret",
                "default_vendor": "generic",
                "allow_local": True,
                "allow_ldap": False,
                "auth_order": "local_first",
            },
        )
        with self.assertRaises(ValueError):
            save_radius_builtin_config(
                self.db,
                {"auth_port": 1812, "acct_port": 1812},
            )
        with self.assertRaises(ValueError):
            save_radius_nas_client(
                self.db,
                {
                    "name": "nas-1",
                    "ip_cidr": "10.0.0.0/24",
                    "vendor": "cisco",
                    "shared_secret": "nas-secret",
                },
            )
            save_radius_nas_client(
                self.db,
                {
                    "name": "nas-2",
                    "ip_cidr": "10.0.0.0/24",
                    "vendor": "cisco",
                    "shared_secret": "nas-secret-2",
                },
            )
        with self.assertRaises(ValueError):
            save_radius_failover_config(
                self.db,
                {
                    "primary_source": "external",
                    "proxy_timeout_seconds": 5,
                    "proxy_total_timeout_seconds": 3,
                },
            )
        with self.assertRaises(ValueError):
            save_radius_failover_config(
                self.db,
                {"proxy_source_ip": "not-an-ip"},
            )
        save_radius_failover_config(
            self.db,
            {
                "primary_source": "external",
                "probe_interval_seconds": 15,
                "probe_timeout_seconds": 2,
                "proxy_timeout_seconds": 2,
                "proxy_total_timeout_seconds": 6,
                "proxy_source_ip": "127.0.0.1",
            },
            "admin",
        )
        routing = get_radius_failover_config_dict(self.db)
        self.assertEqual(routing["primary_source"], "external")
        self.assertEqual(routing["proxy_total_timeout_seconds"], 6)
        self.assertEqual(routing["proxy_source_ip"], "127.0.0.1")

    def test_builtin_auth_simulate_and_access_request(self) -> None:
        self.seed_builtin_and_policy()
        self.assertTrue(authenticate_radius_user(self.db, "alice", "Secret123")[0])
        self.assertFalse(authenticate_radius_user(self.db, "alice", "wrong")[0])
        simulate = simulate_radius_auth(
            self.db, {"username": "alice", "password": "Secret123"}
        )
        self.assertTrue(simulate["ok"])
        self.assertEqual(simulate["status"], "accept")
        self.assertIn("reply_attributes", simulate)

        request = build_access_request_packet(
            secret=b"in-secret",
            username="alice",
            password="Secret123",
            identifier=12,
            nas_identifier="nas-1",
            include_message_authenticator=True,
        )
        response = handle_builtin_radius_access_request(
            self.db, request["raw"], source_ip="127.0.0.1"
        )
        self.assertIsNotNone(response)
        parsed = parse_packet(response)
        self.assertEqual(parsed["code"], RADIUS_ACCESS_ACCEPT)
        self.assertTrue(
            verify_response_authenticator(
                parsed, request["authenticator"], b"in-secret"
            )
        )
        names = [
            item["name"]
            for item in __import__("app.radius.protocol", fromlist=["describe_attributes"]).describe_attributes(parsed)
        ]
        self.assertIn("Service-Type", names)
        self.assertIn("Session-Timeout", names)

        # 错误密码拒绝
        bad_request = build_access_request_packet(
            secret=b"in-secret",
            username="alice",
            password="wrong-pass",
            identifier=13,
        )
        bad_response = handle_builtin_radius_access_request(
            self.db, bad_request["raw"], source_ip="127.0.0.1"
        )
        self.assertEqual(parse_packet(bad_response)["code"], RADIUS_ACCESS_REJECT)

        # Message-Authenticator 被篡改时直接丢弃
        tampered = bytearray(request["raw"])
        tampered[-1] ^= 0xFF
        self.assertIsNone(
            handle_builtin_radius_access_request(
                self.db, bytes(tampered), source_ip="127.0.0.1"
            )
        )
        logs = self.db.query(RadiusAuditLog).all()
        self.assertGreaterEqual(len(logs), 3)

    def test_builtin_accounting_updates_session(self) -> None:
        self.seed_builtin_and_policy()
        secret = b"in-secret"
        start = build_accounting_request(
            secret,
            identifier=21,
            status_type=1,
            session_id="sess-abc",
            session_time=5,
            input_octets=100,
            output_octets=200,
            framed_ip="10.1.1.2",
        )
        response = handle_builtin_radius_accounting_request(
            self.db, start, source_ip="127.0.0.1"
        )
        parsed = parse_packet(response)
        self.assertEqual(parsed["code"], RADIUS_ACCOUNTING_RESPONSE)
        self.assertTrue(
            verify_response_authenticator(
                parsed, parse_packet(start)["authenticator"], secret
            )
        )
        session = self.db.query(RadiusSession).filter_by(session_id="sess-abc").one()
        self.assertEqual(session.status, "active")
        self.assertEqual(session.framed_ip, "10.1.1.2")
        self.assertEqual(session.input_octets, 100)

        stop = build_accounting_request(
            secret,
            identifier=22,
            status_type=2,
            session_id="sess-abc",
            session_time=60,
            input_octets=500,
            output_octets=800,
        )
        response = handle_builtin_radius_accounting_request(
            self.db, stop, source_ip="127.0.0.1"
        )
        self.assertEqual(parse_packet(response)["code"], RADIUS_ACCOUNTING_RESPONSE)
        self.db.refresh(session)
        self.assertEqual(session.status, "stopped")
        self.assertEqual(session.acct_session_time, 60)
        self.assertEqual(session.input_octets, 500)

        # 错误密钥的计费请求丢弃
        wrong = build_accounting_request(b"wrong", identifier=23)
        self.assertIsNone(
            handle_builtin_radius_accounting_request(
                self.db, wrong, source_ip="127.0.0.1"
            )
        )
        resp = build_accounting_response(1, b"A" * 16, secret)
        self.assertEqual(parse_packet(resp)["code"], RADIUS_ACCOUNTING_RESPONSE)

    def test_runtime_state_metrics_roundtrip(self) -> None:
        status = get_radius_runtime_status(self.db)
        self.assertFalse(status["online"])
        update_radius_runtime_state(
            self.db,
            instance_id="inst-1",
            hostname="host-a",
            pid=123,
            bind_host="0.0.0.0",
            auth_port=1812,
            acct_port=1813,
            started_at=None,
            listen_config_hash="abc123",
            last_reload_error="",
            auth_requests=10,
            auth_accepts=6,
            auth_rejects=2,
            auth_challenges=1,
            auth_errors=1,
            acct_requests=4,
            acct_accepts=3,
            acct_errors=1,
            dedup_hits=2,
            dropped_rate_limit=5,
            dropped_overload=3,
        )
        status = get_radius_runtime_status(self.db)
        self.assertTrue(status["online"])
        self.assertEqual(status["bind_host"], "0.0.0.0")
        self.assertEqual(status["listen_config_hash"], "abc123")
        self.assertEqual(status["auth_challenges"], 1)
        self.assertEqual(status["acct_accepts"], 3)
        self.assertEqual(status["dedup_hits"], 2)
        self.assertEqual(status["dropped_rate_limit"], 5)
        self.assertEqual(status["dropped_overload"], 3)
        mark_radius_runtime_stopped(self.db, "other-instance")
        self.assertTrue(get_radius_runtime_status(self.db)["online"])
        mark_radius_runtime_stopped(self.db, "inst-1")
        self.assertFalse(get_radius_runtime_status(self.db)["online"])

    def test_auth_test_background_task_supports_simulate_and_udp_offline(self) -> None:
        self.seed_builtin_and_policy()
        log = RadiusAuditLog(
            event_type="auth",
            status="pending",
            username="alice",
            detail={},
        )
        self.db.add(log)
        self.db.commit()
        session_factory = self.Session
        with mock.patch("app.radius.audit.SessionLocal", session_factory):
            run_radius_auth_test(
                log.id,
                {"username": "alice", "password": "Secret123", "test_mode": "simulate"},
                "admin",
            )
        self.db.expire_all()
        updated = self.db.get(RadiusAuditLog, log.id)
        self.assertEqual(updated.status, "accept")
        self.assertEqual(updated.detail.get("test_mode"), "simulate")

        # 服务离线时真实 UDP 测试明确返回错误
        log2 = RadiusAuditLog(
            event_type="auth", status="pending", username="alice", detail={}
        )
        self.db.add(log2)
        self.db.commit()
        with mock.patch("app.radius.audit.SessionLocal", session_factory):
            run_radius_auth_test(
                log2.id,
                {"username": "alice", "password": "Secret123", "test_mode": "udp"},
                "admin",
            )
        self.db.expire_all()
        updated2 = self.db.get(RadiusAuditLog, log2.id)
        self.assertEqual(updated2.status, "error")
        self.assertTrue(updated2.detail.get("udp_test"))
        self.assertIn("未在线", updated2.reply_message)


class RadiusProbeAndProxyTest(RadiusServiceTestBase):
    def test_status_server_probe_success(self) -> None:
        secret = b"ext-secret"
        fake = FakeRadiusServer(secret, support_status=True)
        fake.start()
        try:
            server = RadiusExternalServer(
                name="ext-1",
                host="127.0.0.1",
                auth_port=fake.port,
                acct_port=fake.port,
                shared_secret_enc=encrypt_value(secret.decode()),
                enabled=True,
            )
            result = probe_radius_external_server(server, timeout_seconds=0.8)
        finally:
            fake.close()
        self.assertTrue(result["success"])
        self.assertEqual(result["method"], "status-server")
        self.assertEqual([p["code"] for p in fake.received], [RADIUS_STATUS_SERVER])

    def test_probe_falls_back_to_synthetic_access_request(self) -> None:
        secret = b"ext-secret"
        fake = FakeRadiusServer(
            secret, support_status=False, reply_code=RADIUS_ACCESS_REJECT
        )
        fake.start()
        try:
            server = RadiusExternalServer(
                name="ext-legacy",
                host="127.0.0.1",
                auth_port=fake.port,
                acct_port=fake.port,
                shared_secret_enc=encrypt_value(secret.decode()),
                enabled=True,
            )
            result = probe_radius_external_server(server, timeout_seconds=0.9)
        finally:
            fake.close()
        self.assertTrue(result["success"])
        self.assertEqual(result["method"], "access-request")
        codes = [p["code"] for p in fake.received]
        self.assertIn(RADIUS_STATUS_SERVER, codes)
        self.assertIn(RADIUS_ACCESS_REQUEST, codes)

    def test_udp_exchange_timeout_when_no_response(self) -> None:
        fake = FakeRadiusServer(
            b"ext-secret",
            support_status=False,
            responder=lambda _pkt: None,
        )
        fake.start()
        try:
            raw = b"\x01\x01\x00\x14" + b"\x00" * 16
            started = time.monotonic()
            with self.assertRaises(RadiusUdpTimeout):
                _udp_exchange(
                    "127.0.0.1",
                    fake.port,
                    raw,
                    0.25,
                    expected_identifier=1,
                    validator=lambda _p: True,
                )
            self.assertLess(time.monotonic() - started, 1.5)
        finally:
            fake.close()

    def test_external_access_and_accounting_proxy_roundtrip(self) -> None:
        secret_in = b"in-secret"
        secret_out = b"ext-secret"
        captured: dict = {}

        def responder(packet: dict):
            if packet["code"] == RADIUS_ACCESS_REQUEST:
                captured["access_valid_ma"] = verify_message_authenticator(
                    packet, secret_out
                )
                captured["access_attrs"] = packet
                password = decrypt_user_password(
                    first_attribute(packet, ATTR_USER_PASSWORD),
                    secret_out,
                    packet["authenticator"],
                )
                captured["password"] = password
                return (
                    RADIUS_ACCESS_ACCEPT,
                    [
                        pack_string(ATTR_REPLY_MESSAGE, "external-ok"),
                        pack_vendor_attribute_for_test(),
                    ],
                )
            if packet["code"] == RADIUS_ACCOUNTING_REQUEST:
                captured["acct_valid"] = verify_accounting_authenticator(
                    packet, secret_out
                )
                return (RADIUS_ACCOUNTING_RESPONSE, [])
            return None

        fake = FakeRadiusServer(secret_out, responder=responder)
        fake_acct = FakeRadiusServer(secret_out, responder=responder)
        fake.start()
        fake_acct.start()
        try:
            self.seed_builtin_and_policy()
            save_radius_failover_config(
                self.db,
                {
                    "primary_source": "external",
                    "probe_interval_seconds": 30,
                    "probe_timeout_seconds": 2,
                    "proxy_timeout_seconds": 2,
                    "proxy_total_timeout_seconds": 4,
                    "proxy_source_ip": "",
                },
            )
            external = save_radius_external_server(
                self.db,
                {
                    "name": "ext-main",
                    "host": "127.0.0.1",
                    "auth_port": fake.port,
                    "acct_port": fake_acct.port,
                    "shared_secret": "ext-secret",
                    "priority": 1,
                    "enabled": True,
                    "description": "",
                },
            )
            external.online = True
            self.db.commit()

            request = build_access_request_packet(
                secret=secret_in,
                username="alice",
                password="Secret123",
                identifier=31,
                authenticator=b"A" * 16,
                include_message_authenticator=True,
            )
            response = process_radius_access_request(
                self.db, request["raw"], source_ip="127.0.0.1"
            )
            self.assertIsNotNone(response)
            parsed = parse_packet(response)
            self.assertEqual(parsed["code"], RADIUS_ACCESS_ACCEPT)
            self.assertTrue(
                verify_response_authenticator(
                    parsed, request["authenticator"], secret_in
                )
            )
            self.assertEqual(
                decode_string(first_attribute(parsed, ATTR_REPLY_MESSAGE)),
                "external-ok",
            )
            self.assertTrue(captured.get("access_valid_ma"))
            self.assertEqual(captured.get("password"), "Secret123")
            self.assertEqual(
                self.db.query(RadiusAuditLog)
                .filter(RadiusAuditLog.event_type == "auth")
                .order_by(RadiusAuditLog.id.desc())
                .first()
                .status,
                "accept",
            )

            # 外部计费转发：重签并维护本地计费会话
            acct_raw = build_accounting_request(
                secret_in,
                identifier=32,
                status_type=1,
                session_id="ext-sess",
                framed_ip="10.9.9.9",
            )
            acct_response = process_radius_accounting_request(
                self.db, acct_raw, source_ip="127.0.0.1"
            )
            self.assertIsNotNone(acct_response)
            self.assertEqual(
                parse_packet(acct_response)["code"], RADIUS_ACCOUNTING_RESPONSE
            )
            self.assertTrue(captured.get("acct_valid"))
            session = (
                self.db.query(RadiusSession)
                .filter_by(session_id="ext-sess")
                .one()
            )
            self.assertEqual(session.status, "active")
        finally:
            fake.close()
            fake_acct.close()

    def test_proxy_chap_challenge_injection_and_breaker_skip(self) -> None:
        secret_in = b"in-secret"
        secret_out = b"ext-secret"
        captured = {}

        def responder(packet: dict):
            if packet["code"] == RADIUS_ACCESS_REQUEST:
                captured["challenge_attr"] = first_attribute(
                    packet, ATTR_CHAP_CHALLENGE
                )
                return (RADIUS_ACCESS_ACCEPT, [])
            return None

        fake = FakeRadiusServer(secret_out, responder=responder)
        fake.start()
        try:
            self.seed_builtin_and_policy()
            save_radius_failover_config(
                self.db, {"primary_source": "external"}
            )
            external = save_radius_external_server(
                self.db,
                {
                    "name": "ext-chap",
                    "host": "127.0.0.1",
                    "auth_port": fake.port,
                    "acct_port": fake.port + 1,
                    "shared_secret": "ext-secret",
                    "priority": 1,
                    "enabled": True,
                },
            )
            external.online = True
            self.db.commit()
            original_auth = b"Z" * 16
            chap = b"\x02" + hashlib.md5(b"\x02" + b"ChapPass" + original_auth).digest()
            attrs = pack_string(ATTR_USER_NAME, "bob") + pack_attribute(
                ATTR_CHAP_PASSWORD, chap
            )
            header = struct.pack("!BBH", RADIUS_ACCESS_REQUEST, 7, 20 + len(attrs))
            raw = header + original_auth + attrs
            response = process_radius_access_request(
                self.db, raw, source_ip="127.0.0.1"
            )
            self.assertIsNotNone(response)
            self.assertEqual(parse_packet(response)["code"], RADIUS_ACCESS_ACCEPT)
            self.assertEqual(captured.get("challenge_attr"), original_auth)

            # 熔断冷却期间跳过该外部服务器
            proxy_module.reset_proxy_breaker()
            proxy_module.get_proxy_breaker().record_failure(external.id)
            disabled_req = build_access_request_packet(
                secret=secret_in,
                username="alice",
                password="Secret123",
                identifier=8,
            )
            # 关闭内置使两侧均不可用，便于确认熔断审计提示
            save_radius_builtin_config(self.db, {"enabled": False})
            process_radius_access_request(
                self.db, disabled_req["raw"], source_ip="127.0.0.1"
            )
            logs = (
                self.db.query(RadiusAuditLog)
                .order_by(RadiusAuditLog.id.desc())
                .limit(4)
                .all()
            )
            messages = " | ".join(log.reply_message or "" for log in logs)
            self.assertIn("熔断", messages)
        finally:
            fake.close()
            proxy_module.reset_proxy_breaker()

    def test_proxy_failure_falls_back_to_builtin_and_budget(self) -> None:
        self.seed_builtin_and_policy()
        save_radius_failover_config(
            self.db, {"primary_source": "external", "proxy_timeout_seconds": 1, "proxy_total_timeout_seconds": 2}
        )
        external = save_radius_external_server(
            self.db,
            {
                "name": "ext-offline",
                "host": "127.0.0.1",
                "auth_port": 1812,
                "acct_port": 1813,
                "shared_secret": "ext-secret",
                "priority": 1,
                "enabled": True,
            },
        )
        external.online = False
        self.db.commit()
        request = build_access_request_packet(
            secret=b"in-secret",
            username="alice",
            password="Secret123",
            identifier=41,
        )
        response = process_radius_access_request(
            self.db, request["raw"], source_ip="127.0.0.1"
        )
        self.assertEqual(parse_packet(response)["code"], RADIUS_ACCESS_ACCEPT)

        # 两台在线外部服务器均超时：整体预算耗尽后回退内置并写入预算审计
        for name in ("ext-1", "ext-2"):
            item = save_radius_external_server(
                self.db,
                {
                    "name": name,
                    "host": "127.0.0.1",
                    "auth_port": 1820,
                    "acct_port": 1821,
                    "shared_secret": "ext-secret",
                    "priority": 10,
                    "enabled": True,
                },
            )
            item.online = True
        self.db.commit()
        save_radius_failover_config(
            self.db,
            {
                "primary_source": "external",
                "proxy_timeout_seconds": 1,
                "proxy_total_timeout_seconds": 1,
            },
        )
        calls = {"count": 0}

        def fake_udp(*_args, **_kwargs):
            calls["count"] += 1
            time.sleep(0.55)
            raise proxy_module.RadiusProtocolError("simulated timeout")

        with mock.patch.object(proxy_module, "_udp_exchange", side_effect=fake_udp):
            started = time.monotonic()
            process_radius_access_request(
                self.db, request["raw"], source_ip="127.0.0.1"
            )
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        self.assertGreaterEqual(calls["count"], 1)
        external_error_logs = [
            log
            for log in self.db.query(RadiusAuditLog)
            .filter(RadiusAuditLog.event_type == "auth")
            .all()
            if isinstance(log.detail, dict) and "external_attempts" in log.detail
        ]
        self.assertTrue(external_error_logs)
        self.assertTrue(
            any(
                log.detail.get("budget_exhausted") is True
                or log.reply_message.startswith("外部 RADIUS 不可用")
                for log in external_error_logs
            )
        )


def pack_vendor_attribute_for_test() -> bytes:
    """构造 Cisco shell:priv-lvl=15 VSA，验证外部响应厂商属性透传。"""
    from app.radius.protocol import pack_vendor_attribute  # noqa: E402

    return pack_vendor_attribute(9, 1, b"shell:priv-lvl=15")


class RadiusRealUdpServerTest(RadiusServiceTestBase):
    def test_real_udp_access_accounting_and_dedup(self) -> None:
        self.seed_builtin_and_policy()
        # 服务器模块使用 SessionLocal() 创建独立会话，测试中替换为临时库会话工厂
        with mock.patch.object(radius_server, "SessionLocal", self.Session):
            stats = radius_server.RuntimeStats()
            limiter = radius_server.ConcurrencyLimiter()
            dedup = RequestDedupCache(ttl_seconds=5.0)
            auth_srv, acct_srv = radius_server._create_server_pair(
                "127.0.0.1",
                0,
                0,
                stats=stats,
                limiter=limiter,
                dedup=dedup,
            )
            threads = radius_server._start_server_threads(auth_srv, acct_srv)
            auth_port = auth_srv.server_address[1]
            acct_port = acct_srv.server_address[1]
            try:
                request = build_access_request_packet(
                    secret=b"in-secret",
                    username="alice",
                    password="Secret123",
                    identifier=55,
                    authenticator=b"Q" * 16,
                    include_message_authenticator=True,
                )
                raw_response = udp_exchange_once(auth_port, request["raw"])
                parsed = parse_packet(raw_response)
                self.assertEqual(parsed["code"], RADIUS_ACCESS_ACCEPT)
                self.assertTrue(
                    verify_response_authenticator(
                        parsed, request["authenticator"], b"in-secret"
                    )
                )
                # 重复发送同一报文：命中去重缓存并回放相同响应
                replay = udp_exchange_once(auth_port, request["raw"])
                self.assertEqual(replay, raw_response)
                snapshot = stats.snapshot()
                self.assertEqual(snapshot["auth_requests"], 2)
                self.assertEqual(snapshot["auth_accepts"], 2)
                self.assertEqual(snapshot["dedup_hits"], 1)

                acct_raw = build_accounting_request(
                    b"in-secret",
                    identifier=56,
                    status_type=1,
                    session_id="udp-sess",
                    framed_ip="10.2.2.2",
                )
                acct_response = udp_exchange_once(acct_port, acct_raw)
                self.assertEqual(
                    parse_packet(acct_response)["code"], RADIUS_ACCOUNTING_RESPONSE
                )
                self.assertTrue(
                    verify_response_authenticator(
                        parse_packet(acct_response),
                        parse_packet(acct_raw)["authenticator"],
                        b"in-secret",
                    )
                )
                self.db.expire_all()
                session = (
                    self.db.query(RadiusSession)
                    .filter_by(session_id="udp-sess")
                    .one()
                )
                self.assertEqual(session.status, "active")
                snapshot = stats.snapshot()
                self.assertEqual(snapshot["acct_requests"], 1)
                self.assertEqual(snapshot["acct_accepts"], 1)
            finally:
                radius_server._stop_server_pair(auth_srv, acct_srv, threads)


if __name__ == "__main__":
    unittest.main()
