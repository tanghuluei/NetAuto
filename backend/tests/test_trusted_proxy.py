"""反向代理来源 IP / HTTPS 解析单元测试。"""

from __future__ import annotations

import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from starlette.requests import Request  # noqa: E402

from app.core import proxy  # noqa: E402


def _make_request(
    peer: str,
    forwarded_for: str = "",
    forwarded_proto: str = "",
    scheme: str = "http",
) -> Request:
    """构造携带来源地址与代理头的最小请求。"""
    headers = []
    if forwarded_for:
        headers.append((b"x-forwarded-for", forwarded_for.encode("utf-8")))
    if forwarded_proto:
        headers.append((b"x-forwarded-proto", forwarded_proto.encode("utf-8")))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/auth/login",
            "scheme": scheme,
            "headers": headers,
            "client": (peer, 12345),
            "server": ("testserver", 80),
            "query_string": b"",
        }
    )


def _addrinfo(*ips: str):
    """构造 socket.getaddrinfo 返回值。"""
    result = []
    for ip in ips:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, 0, 0, 0) if family == socket.AF_INET6 else (ip, 0)
        result.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
    return result


class TestTrustedProxy(unittest.TestCase):
    def setUp(self) -> None:
        proxy.clear_proxy_dns_cache()
        self._settings = SimpleNamespace(trusted_proxies="10.0.0.0/24,192.168.1.5,web")
        self._patch = mock.patch.object(
            proxy, "get_settings", return_value=self._settings
        )
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        proxy.clear_proxy_dns_cache()

    def test_is_trusted_proxy_supports_ip_cidr_and_hostname(self) -> None:
        with mock.patch.object(
            proxy, "_getaddrinfo", return_value=_addrinfo("172.18.0.5")
        ) as resolver:
            self.assertTrue(proxy.is_trusted_proxy("10.0.0.8"))
            self.assertTrue(proxy.is_trusted_proxy("192.168.1.5"))
            self.assertTrue(proxy.is_trusted_proxy("172.18.0.5"))
            # 同一主机名命中缓存，不重复解析
            self.assertTrue(proxy.is_trusted_proxy("172.18.0.5"))
            self.assertEqual(resolver.call_count, 1)
            self.assertFalse(proxy.is_trusted_proxy("172.18.0.9"))
            self.assertFalse(proxy.is_trusted_proxy("not-an-ip"))

    def test_untrusted_peer_cannot_spoof_forwarded_for(self) -> None:
        request = _make_request("203.0.113.7", forwarded_for="198.51.100.1")
        self.assertEqual(proxy.resolve_client_ip(request), "203.0.113.7")

    def test_trusted_peer_uses_rightmost_untrusted_address(self) -> None:
        # 客户端伪造左端地址，受信任代理在右侧追加真实地址
        request = _make_request("10.0.0.8", forwarded_for="198.51.100.1, 203.0.113.9")
        self.assertEqual(proxy.resolve_client_ip(request), "203.0.113.9")
        # Nginx 覆盖式写入单个真实地址
        single = _make_request("10.0.0.8", forwarded_for="203.0.113.9")
        self.assertEqual(proxy.resolve_client_ip(single), "203.0.113.9")

    def test_hostname_proxy_resolves_docker_service_name(self) -> None:
        with mock.patch.object(
            proxy, "_getaddrinfo", return_value=_addrinfo("172.18.0.5")
        ):
            request = _make_request("172.18.0.5", forwarded_for="203.0.113.9")
            self.assertEqual(proxy.resolve_client_ip(request), "203.0.113.9")

    def test_invalid_forwarded_header_falls_back_to_peer(self) -> None:
        request = _make_request("10.0.0.8", forwarded_for="unknown")
        self.assertEqual(proxy.resolve_client_ip(request), "10.0.0.8")

    def test_ip_and_cidr_matching_does_not_resolve_hostname(self) -> None:
        """IP / CIDR 字面量命中与非 IP 来源都不应触发主机名 DNS 解析。"""
        with mock.patch.object(
            proxy,
            "_getaddrinfo",
            side_effect=AssertionError("不应解析主机名"),
        ) as resolver:
            self.assertTrue(proxy.is_trusted_proxy("10.0.0.8"))
            self.assertTrue(proxy.is_trusted_proxy("192.168.1.5"))
            self.assertFalse(proxy.is_trusted_proxy("not-an-ip"))
            self.assertEqual(resolver.call_count, 0)

    def test_slow_hostname_resolution_does_not_block_request_thread(self) -> None:
        """慢 DNS 只让首个请求等待有界时间，后续请求立即返回并在完成后命中缓存。"""
        release = threading.Event()
        started = threading.Event()

        def slow_resolve(*_args, **_kwargs):
            started.set()
            release.wait(3.0)
            return _addrinfo("172.18.0.5")

        # 仅替换 proxy 模块内的解析函数，避免测试期间其他线程调用全局
        # socket.getaddrinfo 被误计入 resolver.call_count 导致偶发失败。
        with mock.patch.object(
            proxy, "_getaddrinfo", side_effect=slow_resolve
        ) as resolver, mock.patch.object(proxy, "_PROXY_DNS_WAIT_SECONDS", 0.15):
            try:
                begin = time.monotonic()
                self.assertFalse(proxy.is_trusted_proxy("172.18.0.5"))
                first_elapsed = time.monotonic() - begin
                self.assertTrue(started.wait(0.5))
                self.assertLess(first_elapsed, 1.0)

                # 同一主机名解析仍在进行中：后续请求不再等待，也不重复启动解析
                begin = time.monotonic()
                self.assertFalse(proxy.is_trusted_proxy("172.18.0.5"))
                second_elapsed = time.monotonic() - begin
                self.assertLess(second_elapsed, 0.1)
                self.assertEqual(resolver.call_count, 1)

                # 后台解析完成后写入正缓存，后续请求直接命中
                release.set()
                deadline = time.monotonic() + 1.0
                resolved = False
                while time.monotonic() < deadline:
                    if proxy.is_trusted_proxy("172.18.0.5"):
                        resolved = True
                        break
                    time.sleep(0.005)
                self.assertTrue(resolved)
                self.assertEqual(resolver.call_count, 1)
            finally:
                release.set()

    def test_negative_cache_ttl_starts_at_resolution_completion(self) -> None:
        """解析耗时超过负缓存 TTL 时，失败结果仍按解析完成时刻重新计时。"""
        clock = [100.0]

        def fake_monotonic() -> float:
            return clock[0]

        def slow_failure(*_args, **_kwargs):
            # 模拟 DNS 阻塞 10 秒后失败（大于 5 秒负缓存）
            clock[0] += 10.0
            raise socket.gaierror("dns timeout")

        with mock.patch.object(
            proxy.time, "monotonic", side_effect=fake_monotonic
        ), mock.patch.object(
            proxy, "_getaddrinfo", side_effect=slow_failure
        ) as resolver, mock.patch.object(proxy, "_PROXY_DNS_WAIT_SECONDS", 1.0):
            self.assertFalse(proxy.is_trusted_proxy("172.18.0.5"))
            self.assertEqual(resolver.call_count, 1)
            # 解析在 110 完成，负缓存应到 115；111 时命中缓存不重复解析
            clock[0] = 111.0
            self.assertFalse(proxy.is_trusted_proxy("172.18.0.5"))
            self.assertEqual(resolver.call_count, 1)
            # 115 过期后（116.5）才重新解析
            clock[0] = 116.5
            self.assertFalse(proxy.is_trusted_proxy("172.18.0.5"))
            self.assertEqual(resolver.call_count, 2)

    def test_hostname_resolution_failure_returns_false(self) -> None:
        with mock.patch.object(
            proxy,
            "_getaddrinfo",
            side_effect=socket.gaierror("dns failure"),
        ):
            self.assertFalse(proxy.is_trusted_proxy("172.18.0.5"))

    def test_is_https_request_respects_trusted_proxy(self) -> None:
        self.assertTrue(_make_request("10.0.0.8", scheme="https").url.scheme == "https")
        self.assertTrue(
            proxy.is_https_request(_make_request("10.0.0.8", forwarded_proto="https"))
        )
        # 非受信任来源伪造 X-Forwarded-Proto 无效
        self.assertFalse(
            proxy.is_https_request(_make_request("203.0.113.7", forwarded_proto="https"))
        )
        self.assertFalse(proxy.is_https_request(_make_request("10.0.0.8")))


if __name__ == "__main__":
    unittest.main()
