#!/usr/bin/env python3
"""Тесты direct_http: SSRF, закреплённые домены, TLS, перенаправления, лимиты, сроки (R8)."""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))
sys.path.insert(0, str(HERE))
import direct_http as dh  # noqa: E402
import direct_testkit as tk  # noqa: E402

HOSTS = ["mcp.test"]


def fake_dns(*addresses: str) -> dh.Transport:
    """Транспорт с подставным DNS, но с боевыми проверками адресов."""
    return dh.Transport(resolver=lambda _h, _p: list(addresses))


class AddressTests(unittest.TestCase):
    """Какие адреса считаются публичными."""

    def test_public_and_private(self) -> None:
        public = ["8.8.8.8", "1.1.1.1", "2606:4700::1111", "64:ff9b::808:808", "2002:808:808::1"]
        private = ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254",
                   "100.64.0.1", "0.0.0.0", "224.0.0.1", "::1", "::", "fe80::1", "fc00::1",
                   "::ffff:10.0.0.1", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
                   "64:ff9b::7f00:1", "64:ff9b::a00:1", "2002:7f00:1::1", "2002:a9fe:a9fe::1",
                   "2001::1", "::10.0.0.1", "not-an-ip", "",
                   # С6: специальные сети, которые ipaddress считает глобальными
                   "fec0::1", "feff::1", "3fff::1", "3fff:fff::1", "192.88.99.1",
                   "::ffff:192.88.99.1", "64:ff9b::c058:6301",
                   "2002:c058:6301::1"]
        for address in public:
            self.assertTrue(dh.is_public_address(address), address)
        for address in private:
            self.assertFalse(dh.is_public_address(address), address)


class RulesTests(unittest.TestCase):
    """Правила адреса и DNS: до сокета дело не доходит."""

    def setUp(self) -> None:
        patcher = mock.patch("socket.create_connection", side_effect=OSError("не должно быть"))
        self.connect = patcher.start()
        self.addCleanup(patcher.stop)

    def refused(self, message: str, *args: object, **kwargs: object) -> None:
        """Запрос отвергнут ИМЕННО правилом (текст ошибки), а сокет не открывался (Т1)."""
        with self.assertRaises(dh.NetError) as ctx:
            dh.request(*args, **kwargs)  # type: ignore[arg-type]
        self.assertEqual(str(ctx.exception), message)
        self.connect.assert_not_called()

    def test_ssrf_addresses_refused(self) -> None:
        for address in ["127.0.0.1", "169.254.169.254", "::1", "::ffff:10.0.0.1",
                        "64:ff9b::7f00:1", "2002:7f00:1::1"]:
            self.refused("адрес сервера не публичный", "GET", "https://mcp.test/x", HOSTS,
                         transport=fake_dns(address))

    def test_mixed_dns_answer_refused(self) -> None:
        for answer in (["8.8.8.8", "10.0.0.1"], ["10.0.0.1", "8.8.8.8"],
                       ["8.8.8.8", "::ffff:10.0.0.1"]):
            self.refused("адрес сервера не публичный", "GET", "https://mcp.test/x", HOSTS,
                         transport=fake_dns(*answer))

    def test_empty_and_failing_dns(self) -> None:
        def boom(_h: str, _p: int) -> list[str]:
            raise OSError("dns")
        for resolver in (lambda _h, _p: [], boom):
            self.refused("не удалось определить адрес сервера", "GET", "https://mcp.test/x",
                         HOSTS, transport=dh.Transport(resolver=resolver))

    def test_url_rules(self) -> None:
        bad = ["http://mcp.test/x", "https://mcp.test:8443/x", "https://u:p@mcp.test/x",
               "https://evil.test/x", "https://mcp.test.evil.test/x", "https://127.0.0.1/x",
               "ftp://mcp.test/x", "https://mcp.test/x y", "https://mcp.test/x\r\nHost: a",
               "https://[::1]/x", ""]
        for url in bad:
            with self.assertRaises(dh.NetError, msg=url) as ctx:
                dh.request("GET", url, HOSTS, transport=fake_dns("8.8.8.8"))
            self.assertNotEqual(str(ctx.exception), "адрес сервера не публичный", url)
        self.connect.assert_not_called()
        self.refused("метод не разрешён", "PUT", "https://mcp.test/x", HOSTS,
                     transport=fake_dns("8.8.8.8"))
        self.refused("недопустимый заголовок", "GET", "https://mcp.test/x", HOSTS,
                     {"X": "a\r\nB: c"}, transport=fake_dns("8.8.8.8"))

    def test_explicit_443_allowed_by_url_check(self) -> None:
        # Порт 443 в адресе допустим; дальше упираемся в подставной DNS с частным адресом.
        self.refused("адрес сервера не публичный", "GET", "https://mcp.test:443/x", HOSTS,
                     transport=fake_dns("10.0.0.1"))

    def test_public_address_does_reach_the_socket(self) -> None:
        """Контроль самого теста: публичный адрес доходит до сокета (его мы и подменили)."""
        with self.assertRaises(dh.NetError):
            dh.request("GET", "https://mcp.test/x", HOSTS, transport=fake_dns("8.8.8.8"))
        self.assertEqual(self.connect.call_count, 1)


class LiveTests(unittest.TestCase):
    """Настоящий TLS к учебному серверу."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.svc = tk.TestService(Path(cls.tmp.name) / "a").start()
        cls.other_ca = tk.Ca(Path(cls.tmp.name) / "b", "other")
        cls.t = cls.svc.transport()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.svc.stop()
        cls.tmp.cleanup()

    def test_get_ok(self) -> None:
        resp = dh.request("GET", "https://mcp.test/.well-known/oauth-authorization-server",
                          HOSTS, transport=self.t)
        self.assertEqual(resp.status, 200)
        self.assertIn(b"issuer", resp.body)
        self.assertIn("content-type", resp.headers)

    def test_redirect_refused(self) -> None:
        with self.assertRaises(dh.NetError) as ctx:
            dh.request("GET", "https://mcp.test/redirect", HOSTS, transport=self.t)
        self.assertNotIn("elsewhere", str(ctx.exception))

    def test_untrusted_ca_refused(self) -> None:
        with self.assertRaises(dh.NetError):
            dh.request("GET", "https://mcp.test/x", HOSTS,
                       transport=self.svc.transport(self.other_ca.cert))

    def test_certificate_name_checked(self) -> None:
        # Сертификат выдан на mcp.test, а мы идём на other.test: имя не совпадает.
        with self.assertRaises(dh.NetError):
            dh.request("GET", "https://other.test/x", ["other.test"], transport=self.t)

    def test_size_limit(self) -> None:
        with self.assertRaises(dh.NetError):
            dh.request("GET", "https://mcp.test/big", HOSTS, max_bytes=1024 * 1024,
                       transport=self.t)

    def test_total_deadline_against_slow_drip(self) -> None:
        began = time.monotonic()
        with self.assertRaises(dh.NetError):
            dh.request("GET", "https://mcp.test/drip", HOSTS, timeout=1.0, transport=self.t)
        self.assertLess(time.monotonic() - began, 3.0)

    def test_environment_proxy_ignored(self) -> None:
        env = {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
               "ALL_PROXY": "http://127.0.0.1:9"}
        with mock.patch.dict(os.environ, env):
            resp = dh.request("GET", "https://mcp.test/.well-known/oauth-authorization-server",
                              HOSTS, transport=self.t)
        self.assertEqual(resp.status, 200)

    def test_stream_reads_lines(self) -> None:
        with dh.open_stream("GET", "https://mcp.test/.well-known/oauth-authorization-server",
                            HOSTS, transport=self.t) as stream:
            self.assertEqual(stream.status, 200)
            self.assertTrue(stream.read(5))

    def test_connects_to_checked_ip_only(self) -> None:
        seen: list[tuple[str, int]] = []
        real = socket.create_connection

        def spy(address: tuple[str, int], *args: object, **kw: object) -> socket.socket:
            seen.append(address)
            return real(address, *args, **kw)  # type: ignore[arg-type]

        with mock.patch("socket.create_connection", side_effect=spy):
            dh.request("GET", "https://mcp.test/.well-known/oauth-authorization-server",
                       HOSTS, transport=self.t)
        self.assertEqual(seen, [("127.0.0.1", self.svc.port)])


if __name__ == "__main__":
    unittest.main()
