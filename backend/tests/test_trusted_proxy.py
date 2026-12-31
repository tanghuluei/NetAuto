"""反向代理来源 IP / HTTPS 解析单元测试。"""

from __future__ import annotations

import socket
import sys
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
            proxy.socket, "getaddrinfo", return_value=_addrinfo("172.18.0.5")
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
            proxy.socket, "getaddrinfo", return_value=_addrinfo("172.18.0.5")
        ):
            request = _make_request("172.18.0.5", forwarded_for="203.0.113.9")
            self.assertEqual(proxy.resolve_client_ip(request), "203.0.113.9")

    def test_invalid_forwarded_header_falls_back_to_peer(self) -> None:
        request = _make_request("10.0.0.8", forwarded_for="unknown")
        self.assertEqual(proxy.resolve_client_ip(request), "10.0.0.8")

    def test_hostname_resolution_failure_returns_false(self) -> None:
        with mock.patch.object(
            proxy.socket,
            "getaddrinfo",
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
