#!/usr/bin/env python3
"""Тесты direct_acme.py: подписи, имя и IP, память отказов, ответ на tls-alpn-01, Pebble.

Часть тестов идёт против Pebble (тестовый ACME-сервер) и включается переменными окружения
ТОЛЬКО В ТЕСТЕ (сама функция окружения не читает):
  PEBBLE_DIRECTORY   адрес каталога, например https://pebble:14000/dir
  PEBBLE_CA          файл корня, которому доверяет клиент (pebble.minica.pem)
  PEBBLE_CLIENT_IP   адрес этого контейнера в сети Pebble
  PEBBLE_CLIENT_NAME имя этого контейнера в сети Pebble (псевдоним сети, с точкой)
  PEBBLE_TLS_PORT    порт tls-alpn-01 у Pebble (по умолчанию 5001); слушаем на нём сами
"""

from __future__ import annotations

import importlib.util
import os
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).with_name("scripts")))  # соседние модули (direct_page...)
SCRIPT = Path(__file__).with_name("scripts") / "direct_acme.py"
spec = importlib.util.spec_from_file_location("direct_acme", SCRIPT)
da = importlib.util.module_from_spec(spec)
sys.modules["direct_acme"] = da
spec.loader.exec_module(da)

PEBBLE = os.environ.get("PEBBLE_DIRECTORY", "")
PUBLIC_IP = "93.184.216.34"
NAME = "host1.example.test"


class FakeNet(da.HostInfo):
    """Хост с заданными ответами DNS; адрес не проверяется на публичность."""

    def __init__(self, ip: str = PUBLIC_IP, reverse: str | None = NAME,
                 forward: list[str] | None = None, hosts_loopback: bool = False) -> None:
        self.ip = ip
        self.reverse = reverse
        self.forward = [ip] if forward is None else forward
        self.loop = hosts_loopback

    def local_ip(self) -> str:
        return self.ip

    def reverse_name(self, address: str) -> str | None:
        return self.reverse

    def forward_addresses(self, name: str) -> list[str]:
        return list(self.forward)

    def hosts_loopback(self, name: str) -> bool:
        return self.loop


def openssl(*args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["openssl", *args], input=data, capture_output=True,
                          check=True).stdout


def self_signed(directory: Path, san: str, days: int) -> tuple[Path, Path]:
    """Самоподписанный сертификат с нужным SAN — «готовый» сертификат для проверки повтора."""
    sub = Path(tempfile.mkdtemp(dir=directory))  # у каждого сертификата свои файлы
    key, cert = sub / "k.pem", sub / "c.pem"
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", str(key), "-out", str(cert), "-days", str(days),
            "-subj", "/CN=x", "-addext", f"subjectAltName={san}")
    return key, cert


def raw_to_der(raw: bytes) -> bytes:
    """r||s обратно в DER — чтобы проверить подпись самим openssl."""
    def integer(value: bytes) -> bytes:
        value = value.lstrip(b"\0") or b"\0"
        if value[0] & 0x80:
            value = b"\0" + value
        return bytes([2, len(value)]) + value
    body = integer(raw[:32]) + integer(raw[32:])
    return bytes([0x30, len(body)]) + body


class CryptoTest(unittest.TestCase):
    """Подпись JWS, JWK, DER."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.key = self.dir / "a.key"
        self.key.write_bytes(da.new_ec_key())
        self.pub = self.dir / "a.pub"
        self.pub.write_bytes(openssl("ec", "-in", str(self.key), "-pubout"))

    def test_signature_verifies_with_openssl(self) -> None:
        for number in range(25):  # у DER-подписи разная длина: ловим и короткие r/s
            data = f"payload-{number}".encode()
            raw = da.sign_es256(self.key, data)
            self.assertEqual(len(raw), 64)
            (self.dir / "sig").write_bytes(raw_to_der(raw))
            (self.dir / "data").write_bytes(data)
            out = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(self.pub),
                                  "-signature", str(self.dir / "sig"), str(self.dir / "data")],
                                 capture_output=True)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_signature_of_other_data_does_not_verify(self) -> None:
        raw = da.sign_es256(self.key, b"one")
        (self.dir / "sig").write_bytes(raw_to_der(raw))
        (self.dir / "data").write_bytes(b"two")
        out = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(self.pub),
                              "-signature", str(self.dir / "sig"), str(self.dir / "data")],
                             capture_output=True)
        self.assertNotEqual(out.returncode, 0)

    def test_der_to_raw_forms(self) -> None:
        short = bytes([0x30, 0x06, 2, 1, 5, 2, 1, 7])
        self.assertEqual(da.der_to_raw(short), (5).to_bytes(32, "big") + (7).to_bytes(32, "big"))
        big = bytes([0x30, 0x44, 2, 0x20]) + b"\x81" * 32 + bytes([2, 0x20]) + b"\x82" * 32
        self.assertEqual(da.der_to_raw(big), b"\x81" * 32 + b"\x82" * 32)
        with self.assertRaises(da.AcmeError):
            da.der_to_raw(b"\x00\x01")
        with self.assertRaises(da.AcmeError):
            da.der_to_raw(b"")

    def test_jwk_and_thumbprint(self) -> None:
        jwk = da.jwk_of(self.key)
        self.assertEqual(set(jwk), {"crv", "kty", "x", "y"})
        self.assertEqual(jwk["crv"], "P-256")
        self.assertEqual(len(da.b64u(b"x" * 32)), 43)
        self.assertEqual(len(da.thumbprint(jwk)), 43)
        import hashlib
        import json
        canonical = json.dumps(jwk, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(da.thumbprint(jwk), da.b64u(hashlib.sha256(canonical).digest()))
        self.assertTrue(canonical.startswith(b'{"crv":"P-256","kty":"EC","x":"'))


class HostnameTest(unittest.TestCase):
    """Имя из обратной записи и проверка прямой."""

    def test_valid_hostname(self) -> None:
        good = ["a.example.com", "host-1.fornex.cloud", "A.Example.COM.", "x.y.z.example.org"]
        bad = ["", "localhost", "host", "1.2.3.4", "a..b.com", "-a.example.com",
               "a-.example.com", "a_b.example.com", "x.local", "x.arpa", "4.3.2.1.in-addr.arpa",
               "a.internal", "a" * 64 + ".com", ("a." * 130) + "com", "пример.рф", "a b.com"]
        for name in good:
            self.assertTrue(da.valid_hostname(name), name)
        for name in bad:
            self.assertFalse(da.valid_hostname(name), name)

    def test_find_hostname(self) -> None:
        self.assertEqual(da.find_hostname(FakeNet(), PUBLIC_IP), (NAME, ""))
        self.assertEqual(da.find_hostname(FakeNet(reverse=NAME.upper() + "."), PUBLIC_IP)[0], NAME)
        self.assertIsNone(da.find_hostname(FakeNet(reverse=None), PUBLIC_IP)[0])
        self.assertIsNone(da.find_hostname(FakeNet(reverse="myhost"), PUBLIC_IP)[0])
        self.assertIsNone(da.find_hostname(FakeNet(forward=["203.0.113.9"]), PUBLIC_IP)[0])
        self.assertIsNone(da.find_hostname(FakeNet(forward=[]), PUBLIC_IP)[0])
        # прямая запись на loopback — только если так сказано в /etc/hosts
        self.assertEqual(da.find_hostname(FakeNet(forward=["127.0.1.1"], hosts_loopback=True),
                                          PUBLIC_IP)[0], NAME)
        self.assertIsNone(da.find_hostname(FakeNet(forward=["127.0.1.1"]), PUBLIC_IP)[0])
        self.assertIsNone(da.find_hostname(FakeNet(forward=["127.0.1.1", "8.8.8.8"],
                                                   hosts_loopback=True), PUBLIC_IP)[0])

    def test_local_ip_must_be_global(self) -> None:
        def fake_socket(address: str):
            sock = mock.MagicMock()
            sock.__enter__.return_value = sock
            sock.getsockname.return_value = (address, 1234)
            return sock

        for address in ("10.0.0.5", "192.168.1.2", "172.17.0.2", "127.0.0.1", "169.254.1.1",
                        "100.64.0.1"):
            with mock.patch.object(da.socket, "socket", return_value=fake_socket(address)):
                with self.assertRaises(da.AcmeError, msg=address):
                    da.HostInfo().local_ip()
        with mock.patch.object(da.socket, "socket", return_value=fake_socket(PUBLIC_IP)):
            self.assertEqual(da.HostInfo().local_ip(), PUBLIC_IP)
        with mock.patch.object(da.socket, "socket", side_effect=OSError("нет сети")):
            with self.assertRaises(da.AcmeError):
                da.HostInfo().local_ip()


class FilesTest(unittest.TestCase):
    """Права и атомарность."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def mode(self, path: Path) -> int:
        return stat.S_IMODE(path.stat().st_mode)

    def test_prepare_dir_modes(self) -> None:
        target = self.dir / "tls"
        da.prepare_dir(target)
        self.assertEqual(self.mode(target), 0o700)
        target.chmod(0o755)
        da.prepare_dir(target)
        self.assertEqual(self.mode(target), 0o700)

    def test_prepare_dir_parents_are_0700_with_open_umask(self) -> None:
        """Недостающие родители получают 0700, а не права по umask (С4)."""
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        target = self.dir / "shared" / "secrets" / "connect-direct" / "tls"
        da.prepare_dir(target)
        for part in (target, target.parent, target.parent.parent, target.parent.parent.parent):
            self.assertEqual(self.mode(part), 0o700, str(part))

    def test_prepare_dir_refuses_symlink(self) -> None:
        real = self.dir / "real"
        real.mkdir()
        link = self.dir / "link"
        link.symlink_to(real)
        with self.assertRaises(da.AcmeError):
            da.prepare_dir(link)

    def test_atomic_write_is_0600_even_with_open_umask(self) -> None:
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        target = self.dir / "key.pem"
        da.atomic_write(target, b"one")
        self.assertEqual(self.mode(target), 0o600)
        da.atomic_write(target, b"two")
        self.assertEqual(target.read_bytes(), b"two")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["key.pem"])

    def test_atomic_write_failure_leaves_old_file(self) -> None:
        target = self.dir / "key.pem"
        da.atomic_write(target, b"old")
        with mock.patch.object(da.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                da.atomic_write(target, b"new")
        self.assertEqual(target.read_bytes(), b"old")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["key.pem"])

    def test_stale_work_dirs_removed(self) -> None:
        tls = self.dir / "tls"
        da.prepare_dir(tls)
        old = tls / ".work-old"
        old.mkdir()
        (old / "key.pem").write_bytes(b"x")
        os.utime(old, (1, 1))
        fresh = tls / ".work-fresh"
        fresh.mkdir()
        da.prepare_dir(tls)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())


class AcmeClientTest(unittest.TestCase):
    """Адреса из ответов, лимиты."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        key = Path(self.tmp.name) / "a.key"
        key.write_bytes(da.new_ec_key())
        self.acme = da._Acme("https://ca.example.test/dir", None, key, da.Deadline(30))

    def test_check_url_only_same_https_host(self) -> None:
        ok = "https://ca.example.test/acme/authz/1"
        self.assertEqual(self.acme.check_url(ok), ok)
        for url in ("http://ca.example.test/x", "https://evil.test/x", "https://ca.example.test:444/x",
                    "https://ca.example.test.evil.test/x", "ftp://ca.example.test/x", None, 5,
                    "https://user@evil.test/x", "//ca.example.test/x"):
            with self.assertRaises(da.AcmeError, msg=str(url)):
                self.acme.check_url(url)

    def test_directory_must_be_https(self) -> None:
        with self.assertRaises(da.AcmeError):
            da._Acme("http://ca.example.test/dir", None, Path(self.tmp.name) / "a.key",
                     da.Deadline(5))

    def test_request_refuses_foreign_host_without_network(self) -> None:
        with mock.patch.object(self.acme.opener, "open", side_effect=AssertionError("сеть")):
            with self.assertRaises(da.AcmeError):
                self.acme.request("GET", "https://evil.test/x")

    def test_redirect_is_an_error(self) -> None:
        handler = da._NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://x/"))

    def test_bad_nonce_is_retried_then_gives_up(self) -> None:
        self.acme.urls = {"newNonce": "https://ca.example.test/nonce"}
        self.acme.kid = "https://ca.example.test/acct/1"
        calls: list[str] = []

        def fake_request(method, url, body=None, headers=None):
            calls.append(method)
            self.acme.nonce = f"n{len(calls)}"
            if len(calls) < 3:
                return 400, {}, b'{"type":"urn:ietf:params:acme:error:badNonce"}'
            return 200, {}, b"{}"

        with mock.patch.object(self.acme, "request", side_effect=fake_request):
            status, _h, _b = self.acme.post("https://ca.example.test/x", {})
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 3)

        def always_bad(method, url, body=None, headers=None):
            self.acme.nonce = "n"
            return 400, {}, b'{"type":"urn:ietf:params:acme:error:badNonce"}'

        with mock.patch.object(self.acme, "request", side_effect=always_bad):
            with self.assertRaises(da.AcmeError):
                self.acme.post("https://ca.example.test/x", {})

    def test_other_error_not_retried_and_message_is_short(self) -> None:
        self.acme.nonce = "n"
        self.acme.kid = "https://ca.example.test/acct/1"
        calls: list[int] = []

        def fake_request(method, url, body=None, headers=None):
            calls.append(1)
            self.acme.nonce = "n"
            return 429, {}, b'{"type":"urn:ietf:params:acme:error:rateLimited","detail":"' + \
                b"S" * 5000 + b'"}'

        with mock.patch.object(self.acme, "request", side_effect=fake_request):
            with self.assertRaises(da.AcmeError) as ctx:
                self.acme.post("https://ca.example.test/x", {})
        self.assertEqual(len(calls), 1)
        self.assertLess(len(str(ctx.exception)), 300)
        self.assertNotIn("SSSS", str(ctx.exception))


class ChallengeTest(unittest.TestCase):
    """Сертификат проверки и ответ на неё без настоящего ACME-сервера."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.key = self.dir / "k.pem"
        self.key.write_bytes(da.new_ec_key())

    def text(self, cert: Path) -> str:
        return openssl("x509", "-in", str(cert), "-noout", "-text").decode()

    def test_challenge_cert_has_critical_acme_identifier(self) -> None:
        for ident, want in (({"type": "dns", "value": NAME}, f"DNS:{NAME}"),
                            ({"type": "ip", "value": PUBLIC_IP}, f"IP Address:{PUBLIC_IP}")):
            cert = da.make_challenge_cert(self.key, ident, "token.thumb", self.dir)
            text = self.text(cert)
            self.assertIn(want, text)
            line = [ln for ln in text.splitlines() if "1.3.6.1.5.5.7.1.31" in ln
                    or "ACME Identifier" in ln]
            self.assertTrue(line, text)
            self.assertIn("critical", line[0])
            import hashlib
            digest = hashlib.sha256(b"token.thumb").digest()
            der = openssl("x509", "-in", str(cert), "-outform", "DER")
            # extnValue = OCTET STRING { OCTET STRING (32) { sha256(keyAuthorization) } }
            self.assertIn(b"\x04\x22\x04\x20" + digest, der)

    def test_csr_has_only_requested_name(self) -> None:
        csr = da.make_csr(self.key, {"type": "dns", "value": NAME}, self.dir)
        out = openssl("req", "-inform", "DER", "-noout", "-text", data=csr).decode()
        self.assertIn(f"DNS:{NAME}", out)
        csr = da.make_csr(self.key, {"type": "ip", "value": PUBLIC_IP}, self.dir)
        out = openssl("req", "-inform", "DER", "-noout", "-text", data=csr).decode()
        self.assertIn(f"IP Address:{PUBLIC_IP}", out)

    def probe(self, port: int, alpn: list[str] | None, sni: str | None) -> tuple[bytes, str | None]:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        if alpn:
            ctx.set_alpn_protocols(alpn)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            with ctx.wrap_socket(raw, server_hostname=sni) as tls:
                return tls.getpeercert(binary_form=True), tls.selected_alpn_protocol()

    def test_challenge_server_answers_and_leaves_listener_open(self) -> None:
        ident = {"type": "ip", "value": PUBLIC_IP}
        cert = da.make_challenge_cert(self.key, ident, "t.k", self.dir)
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        port = listener.getsockname()[1]
        self.assertIsNone(listener.gettimeout())
        with da._ChallengeServer(listener, cert, self.key):
            # проверяющий для IP шлёт SNI вида in-addr.arpa; сверять его нельзя
            der, proto = self.probe(port, [da.ALPN_PROTOCOL], "34.216.184.93.in-addr.arpa")
            self.assertEqual(proto, da.ALPN_PROTOCOL)
            pem = ssl.DER_cert_to_PEM_cert(der).encode()
            self.assertIn(f"IP Address:{PUBLIC_IP}",
                          openssl("x509", "-noout", "-text", data=pem).decode())
            self.probe(port, [da.ALPN_PROTOCOL], None)
            # мусор вместо TLS не мешает
            with socket.create_connection(("127.0.0.1", port), timeout=2) as raw:
                raw.sendall(b"garbage\r\n\r\n")
            self.probe(port, [da.ALPN_PROTOCOL], "x")
        # после выхода: сокет жив, режим прежний, соединения принимаются вызывающим
        self.assertIsNone(listener.gettimeout())
        client = socket.create_connection(("127.0.0.1", port), timeout=2)
        self.addCleanup(client.close)
        listener.settimeout(2)
        conn, _ = listener.accept()
        conn.close()

    def test_challenge_server_limits_connections_per_address(self) -> None:
        """Висящие соединения одного адреса не плодят потоки; другой адрес проходит (С3)."""
        ident = {"type": "ip", "value": PUBLIC_IP}
        cert = da.make_challenge_cert(self.key, ident, "t.k", self.dir)
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        with da._ChallengeServer(listener, cert, self.key):
            base = threading.active_count()
            hanging = [socket.create_connection(("127.0.0.1", port), timeout=2)
                       for _ in range(60)]
            self.addCleanup(lambda: [s.close() for s in hanging])
            time.sleep(1.0)
            self.assertLessEqual(threading.active_count() - base, 4)  # MAX_PER_ADDRESS
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ctx.set_alpn_protocols([da.ALPN_PROTOCOL])
            with socket.create_connection(("127.0.0.1", port), timeout=5,
                                          source_address=("127.0.0.2", 0)) as raw:
                with ctx.wrap_socket(raw, server_hostname="x") as tls:
                    self.assertEqual(tls.selected_alpn_protocol(), da.ALPN_PROTOCOL)

    def test_challenge_server_total_limit(self) -> None:
        """Предел на всех есть (С3), но 16 чужих соединений проверяющего не вытесняют (Н5)."""
        ident = {"type": "ip", "value": PUBLIC_IP}
        cert = da.make_challenge_cert(self.key, ident, "t.k", self.dir)
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        with da._ChallengeServer(listener, cert, self.key):
            base = threading.active_count()
            hanging = [socket.create_connection(("127.0.0.1", port), timeout=2,
                                                source_address=(f"127.0.1.{n // 4}", 0))
                       for n in range(100)]  # 25 адресов по четыре
            self.addCleanup(lambda: [s.close() for s in hanging])
            time.sleep(1.0)
            busy = threading.active_count() - base
            self.assertGreater(busy, 16)
            self.assertLessEqual(busy, da.CHALLENGE_MAX_CONNECTIONS)


class FlowTest(unittest.TestCase):
    """ensure_certificate: повтор без сети, память отказов, имя и IP — без сети (_issue подменён)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.tls = self.dir / "tls"
        self.listener = socket.socket()
        self.addCleanup(self.listener.close)
        self.idents: list[dict[str, str]] = []

    def fake_issue(self, fail_names: bool = False, fail_ip: bool = False,
                   net_names: bool = False, net_ip: bool = False):
        """fail_* — отказ самого ACME (запоминается); net_* — сбой сети (не запоминается)."""
        def issue(listener, tls_dir, identifier, directory, ca_file, budget):
            self.idents.append(identifier)
            is_ip = identifier["type"] == "ip"
            if (not is_ip and fail_names) or (is_ip and fail_ip):
                raise da.AcmeRefused("отказ для проверки")
            if (not is_ip and net_names) or (is_ip and net_ip):
                raise da.AcmeError("сервер ACME недоступен (URLError)")
            san = ("DNS:" if identifier["type"] == "dns" else "IP:") + identifier["value"]
            key, cert = self_signed(self.dir, san, 10)
            tls_dir = Path(tls_dir)
            da.atomic_write(tls_dir / da.KEY_FILE, key.read_bytes())
            da.atomic_write(tls_dir / da.CERT_FILE, cert.read_bytes())
            info = da.inspect_certificate(cert.read_bytes())
            return da.Certificate(identifier["value"], tls_dir / da.CERT_FILE,
                                  tls_dir / da.KEY_FILE, info.not_after, info.issuer,
                                  "ip" if identifier["type"] == "ip" else "name")
        return issue

    def ensure(self, net: da.HostInfo | None = None, **kwargs):
        return da.ensure_certificate(self.listener, self.tls, net=net or FakeNet(), **kwargs)

    def test_name_first_then_reuse_without_network(self) -> None:
        with mock.patch.object(da, "_issue", self.fake_issue()):
            first = self.ensure()
        self.assertEqual((first.host, first.kind), (NAME, "name"))
        self.assertEqual(self.idents, [{"type": "dns", "value": NAME}])
        with mock.patch.object(da, "_issue", side_effect=AssertionError("ушли в сеть")), \
                mock.patch.object(da._Acme, "request", side_effect=AssertionError("сеть")):
            second = self.ensure()
        self.assertEqual(second.host, NAME)
        self.assertEqual(stat.S_IMODE(self.tls.stat().st_mode), 0o700)
        for name in (da.KEY_FILE, da.CERT_FILE, da.STATE_FILE):
            self.assertEqual(stat.S_IMODE((self.tls / name).stat().st_mode), 0o600, name)

    def test_name_failure_falls_back_to_ip_and_is_remembered_for_a_day(self) -> None:
        with mock.patch.object(da, "_issue", self.fake_issue(fail_names=True)):
            cert = self.ensure()
        self.assertEqual((cert.host, cert.kind), (PUBLIC_IP, "ip"))
        self.assertEqual([i["type"] for i in self.idents], ["dns", "ip"])
        # срок IP-сертификата вышел: новый выпуск, по имени в течение суток не пробуем
        self.idents.clear()
        (self.tls / da.CERT_FILE).unlink()
        with mock.patch.object(da, "_issue", self.fake_issue(fail_names=True)):
            self.ensure()
        self.assertEqual([i["type"] for i in self.idents], ["ip"])
        # через сутки имя пробуем снова
        self.idents.clear()
        (self.tls / da.CERT_FILE).unlink()
        real = time.time()
        with mock.patch.object(da.time, "time", return_value=real + 25 * 3600), \
                mock.patch.object(da, "_issue", self.fake_issue(fail_names=True)):
            self.ensure()
        self.assertEqual([i["type"] for i in self.idents], ["dns", "ip"])

    def test_total_failure_is_remembered_for_an_hour(self) -> None:
        with mock.patch.object(da, "_issue", self.fake_issue(True, True)):
            with self.assertRaises(da.AcmeError):
                self.ensure()
        self.assertEqual([i["type"] for i in self.idents], ["dns", "ip"])
        self.idents.clear()
        with mock.patch.object(da, "_issue", side_effect=AssertionError("повтор")):
            with self.assertRaises(da.AcmeError) as ctx:
                self.ensure()
        self.assertIn("позже", str(ctx.exception))
        real = time.time()
        with mock.patch.object(da.time, "time", return_value=real + 3700), \
                mock.patch.object(da, "_issue", self.fake_issue(False, False)):
            # час прошёл, а отказ по имени помнится сутки: пробуем сразу IP
            self.assertEqual(self.ensure().kind, "ip")
        self.assertEqual([i["type"] for i in self.idents], ["ip"])

    def test_dns_problems_are_not_remembered(self) -> None:
        with mock.patch.object(da, "_issue", self.fake_issue(fail_ip=True)):
            with self.assertRaises(da.AcmeError):
                self.ensure(FakeNet(reverse=None))
        self.assertEqual([i["type"] for i in self.idents], ["ip"])
        # DNS починили — имя пробуется сразу, но IP-отказ ещё помнится: ждём час
        state = da.load_state(self.tls)
        state.pop("all_fail", None)
        da.save_state(self.tls, state)
        self.idents.clear()
        with mock.patch.object(da, "_issue", self.fake_issue()):
            self.assertEqual(self.ensure().kind, "name")

    def test_network_failures_are_not_remembered(self) -> None:
        """Минутный обрыв сети не должен выключить прямое подключение на сутки или час."""
        with mock.patch.object(da, "_issue", self.fake_issue(net_names=True, net_ip=True)):
            with self.assertRaises(da.AcmeError):
                self.ensure()
        self.assertEqual([i["type"] for i in self.idents], ["dns", "ip"])
        state = da.load_state(self.tls)
        self.assertNotIn("name_fail", state)
        self.assertNotIn("all_fail", state)
        self.idents.clear()
        with mock.patch.object(da, "_issue", self.fake_issue()):  # сеть вернулась
            self.assertEqual(self.ensure().kind, "name")
        self.assertEqual([i["type"] for i in self.idents], ["dns"])

    def test_network_failure_with_required_hostname_not_remembered(self) -> None:
        with mock.patch.object(da, "_issue", self.fake_issue(net_names=True)):
            with self.assertRaises(da.AcmeError):
                self.ensure(require_hostname=True)
        self.assertNotIn("all_fail", da.load_state(self.tls))
        with mock.patch.object(da, "_issue", self.fake_issue()):
            self.assertEqual(self.ensure(require_hostname=True).kind, "name")

    def test_refusal_is_remembered_but_ip_network_failure_is_not_total(self) -> None:
        with mock.patch.object(da, "_issue", self.fake_issue(fail_names=True, net_ip=True)):
            with self.assertRaises(da.AcmeError):
                self.ensure()
        state = da.load_state(self.tls)
        self.assertIn("name_fail", state)      # отказ ACME по имени помнится сутки
        self.assertNotIn("all_fail", state)    # а сеть на IP — нет

    def test_refusal_classification(self) -> None:
        self.assertTrue(issubclass(da.AcmeRefused, da.AcmeError))
        acme = da._Acme("https://ca.example.test/dir", None, self.dir / "a.key"
                        if (self.dir / "a.key").exists() else self._key(), da.Deadline(30))
        acme.urls = {"newNonce": "https://ca.example.test/n"}
        acme.kid = "https://ca.example.test/acct/1"
        for status, expected in ((403, da.AcmeRefused), (429, da.AcmeRefused),
                                 (500, da.AcmeError), (503, da.AcmeError)):
            def fake(method, url, body=None, headers=None, code=status):
                acme.nonce = "n"
                return code, {}, b'{"type":"urn:ietf:params:acme:error:x"}'
            with mock.patch.object(acme, "request", side_effect=fake):
                with self.assertRaises(da.AcmeError) as ctx:
                    acme.post("https://ca.example.test/x", {})
            self.assertIs(type(ctx.exception), expected, status)

    def _key(self) -> Path:
        key = self.dir / "a.key"
        key.write_bytes(da.new_ec_key())
        return key

    def test_ip_order_asks_for_shortlived_profile_and_name_does_not(self) -> None:
        orders: list[dict] = []

        def fake_post(self_acme, url, payload, **kwargs):
            if url.endswith("/order"):
                orders.append(payload)
                raise da.AcmeError("стоп после заказа")
            return 200, {"location": "https://ca.example.test/acct/1"}, b"{}"

        def fake_start(self_acme):
            self_acme.urls = {"newNonce": "https://ca.example.test/n",
                              "newAccount": "https://ca.example.test/a",
                              "newOrder": "https://ca.example.test/order"}
            self_acme.kid = "https://ca.example.test/acct/1"

        with mock.patch.object(da._Acme, "start", fake_start), \
                mock.patch.object(da._Acme, "post", fake_post):
            for ident in ({"type": "dns", "value": NAME}, {"type": "ip", "value": PUBLIC_IP}):
                da.prepare_dir(self.tls)
                with self.assertRaises(da.AcmeError):
                    da._issue(self.listener, self.tls, ident, "https://ca.example.test/dir",
                              None, 30)
        self.assertEqual(orders[0], {"identifiers": [{"type": "dns", "value": NAME}]})
        self.assertEqual(orders[1], {"identifiers": [{"type": "ip", "value": PUBLIC_IP}],
                                     "profile": "shortlived"})

    def test_lock_wait_is_short_and_counts_in_total_budget(self) -> None:
        self.assertLessEqual(da.LOCK_WAIT, 5.0)
        self.assertLessEqual(da.TOTAL_BUDGET, 45.0)
        self.assertLessEqual(da.NAME_BUDGET, 25.0)
        self.assertNotIn("labops", da.USER_AGENT.lower())
        import fcntl
        da.prepare_dir(self.tls)
        fd = os.open(self.tls / da.LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        started = time.monotonic()
        with mock.patch.object(da, "LOCK_WAIT", 0.5):
            with self.assertRaises(da.AcmeError):
                self.ensure()
        self.assertLess(time.monotonic() - started, 3)
        started = time.monotonic()
        with mock.patch.object(da, "TOTAL_BUDGET", 0.3):  # срок кончился, пока ждали замок
            with self.assertRaises(da.AcmeError):
                self.ensure()
        self.assertLess(time.monotonic() - started, 2)

    def test_require_hostname_never_uses_ip(self) -> None:
        with mock.patch.object(da, "_issue", side_effect=AssertionError("выпуск")):
            with self.assertRaises(da.AcmeError):
                self.ensure(FakeNet(reverse=None), require_hostname=True)
        with mock.patch.object(da, "_issue", self.fake_issue(fail_names=True)):
            with self.assertRaises(da.AcmeError):
                self.ensure(require_hostname=True)
        self.assertEqual([i["type"] for i in self.idents], ["dns"])

    def test_ip_cert_not_reused_when_hostname_required(self) -> None:
        with mock.patch.object(da, "_issue", self.fake_issue(fail_names=True)):
            self.assertEqual(self.ensure().kind, "ip")
        with mock.patch.object(da, "_issue", side_effect=AssertionError("выпуск")):
            with self.assertRaises(da.AcmeError):
                self.ensure(require_hostname=True)

    def test_cert_for_other_address_not_reused(self) -> None:
        with mock.patch.object(da, "_issue", self.fake_issue()):
            self.ensure()
            self.idents.clear()
            self.ensure(FakeNet(ip="93.184.216.99"))
        self.assertEqual(len(self.idents), 1)

    def test_cert_near_expiry_not_reused(self) -> None:
        tls = self.tls
        da.prepare_dir(tls)
        key, cert = self_signed(self.dir, f"DNS:{NAME}", 1)  # ровно сутки: меньше запаса
        da.atomic_write(tls / da.KEY_FILE, key.read_bytes())
        da.atomic_write(tls / da.CERT_FILE, cert.read_bytes())
        da.save_state(tls, {"cert": {"host": NAME, "kind": "name", "ip": PUBLIC_IP}})
        with mock.patch.object(da, "_issue", self.fake_issue()):
            self.ensure()
        self.assertEqual(len(self.idents), 1)

    def test_mismatched_key_not_reused(self) -> None:
        tls = self.tls
        da.prepare_dir(tls)
        _key, cert = self_signed(self.dir, f"DNS:{NAME}", 10)
        other = da.new_ec_key()
        da.atomic_write(tls / da.KEY_FILE, other)
        da.atomic_write(tls / da.CERT_FILE, cert.read_bytes())
        da.save_state(tls, {"cert": {"host": NAME, "kind": "name", "ip": PUBLIC_IP}})
        with mock.patch.object(da, "_issue", self.fake_issue()):
            self.ensure()
        self.assertEqual(len(self.idents), 1)

    def test_private_address_is_an_error(self) -> None:
        class Private(FakeNet):
            def local_ip(self) -> str:
                raise da.AcmeError("не публичный")
        with self.assertRaises(da.AcmeError):
            self.ensure(Private())

    def test_install_validates_certificate(self) -> None:
        key, cert = self_signed(self.dir, "DNS:other.example.test", 10)
        da.prepare_dir(self.tls)
        with self.assertRaises(da.AcmeError):  # не то имя
            da._install(self.tls, key, cert.read_bytes(), {"type": "dns", "value": NAME})
        key2, cert2 = self_signed(self.dir, f"DNS:{NAME}", 10)
        with self.assertRaises(da.AcmeError):  # чужой ключ
            da._install(self.tls, key, cert2.read_bytes(), {"type": "dns", "value": NAME})
        with self.assertRaises(da.AcmeError):  # не сертификат
            da._install(self.tls, key2, "мусор".encode(), {"type": "dns", "value": NAME})
        got = da._install(self.tls, key2, cert2.read_bytes(), {"type": "dns", "value": NAME})
        self.assertEqual(got.host, NAME)

    def test_install_rejects_short_validity(self) -> None:
        key, cert = self_signed(self.dir, f"DNS:{NAME}", 10)
        da.prepare_dir(self.tls)
        with mock.patch.object(da.time, "time", return_value=time.time() + 11 * 86400):
            with self.assertRaises(da.AcmeError):
                da._install(self.tls, key, cert.read_bytes(), {"type": "dns", "value": NAME})


@unittest.skipUnless(PEBBLE, "нет PEBBLE_DIRECTORY: прогон против Pebble пропущен")
class PebbleTest(unittest.TestCase):
    """Полный выпуск против Pebble: tls-alpn-01, имя и IP."""

    def setUp(self) -> None:
        self.ca = os.environ["PEBBLE_CA"]
        self.ip = os.environ["PEBBLE_CLIENT_IP"]
        self.name = os.environ["PEBBLE_CLIENT_NAME"]
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tls = Path(self.tmp.name) / "tls"
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("0.0.0.0", int(os.environ.get("PEBBLE_TLS_PORT", "5001"))))
        self.listener.listen(16)
        self.addCleanup(self.listener.close)

    def ensure(self, net: da.HostInfo, **kwargs):
        return da.ensure_certificate(self.listener, self.tls, directory=PEBBLE, ca_file=self.ca,
                                     net=net, **kwargs)

    def check_files(self, cert: da.Certificate, want: str) -> None:
        info = da.inspect_certificate(cert.cert.read_bytes())
        self.assertEqual(info.sans, (want,))
        self.assertGreater(info.not_after, time.time() + 3600)
        self.assertEqual(info.pubkey.strip(), da.public_key_of(cert.key))
        self.assertEqual(stat.S_IMODE(cert.key.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(cert.cert.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.tls.stat().st_mode), 0o700)
        # порт остался открытым и принимает соединения
        socket.create_connection(("127.0.0.1", self.listener.getsockname()[1]), timeout=3).close()

    def test_certificate_for_name(self) -> None:
        cert = self.ensure(FakeNet(ip=self.ip, reverse=self.name, forward=[self.ip]))
        self.assertEqual((cert.host, cert.kind), (self.name, "name"))
        self.check_files(cert, self.name)

    def test_certificate_for_ip_when_name_fails(self) -> None:
        net = FakeNet(ip=self.ip, reverse="nowhere.acme.test", forward=[self.ip])
        cert = self.ensure(net)
        self.assertEqual((cert.host, cert.kind), (self.ip, "ip"))
        self.check_files(cert, self.ip)
        self.assertIn("name_fail", da.load_state(self.tls))

    def test_certificate_for_ip_without_reverse_record(self) -> None:
        cert = self.ensure(FakeNet(ip=self.ip, reverse=None))
        self.assertEqual(cert.kind, "ip")
        self.check_files(cert, self.ip)

    def test_second_call_uses_saved_certificate_without_network(self) -> None:
        net = FakeNet(ip=self.ip, reverse=self.name, forward=[self.ip])
        first = self.ensure(net)
        with mock.patch.object(da._Acme, "request", side_effect=AssertionError("сеть")):
            second = self.ensure(net)
        self.assertEqual(first.cert.read_bytes(), second.cert.read_bytes())

    def test_require_hostname_with_good_and_bad_name(self) -> None:
        with self.assertRaises(da.AcmeError):
            self.ensure(FakeNet(ip=self.ip, reverse="nowhere.acme.test", forward=[self.ip]),
                        require_hostname=True)
        self.tls_cleanup()
        cert = self.ensure(FakeNet(ip=self.ip, reverse=self.name, forward=[self.ip]),
                           require_hostname=True)
        self.assertEqual(cert.kind, "name")

    def tls_cleanup(self) -> None:
        import shutil
        shutil.rmtree(self.tls)

    def test_wrong_ca_is_refused(self) -> None:
        with self.assertRaises(da.AcmeError):
            da.ensure_certificate(self.listener, self.tls, directory=PEBBLE, ca_file=None,
                                  net=FakeNet(ip=self.ip, reverse=self.name, forward=[self.ip]))


if __name__ == "__main__":
    unittest.main()
