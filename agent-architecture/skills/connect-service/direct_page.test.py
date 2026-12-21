#!/usr/bin/env python3
"""Тесты direct_page.py: порт от помощника, одноразовый HTTPS-сервер, закрытие порта."""

from __future__ import annotations

import importlib.util
import logging
import os
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).with_name("scripts") / "direct_page.py"
spec = importlib.util.spec_from_file_location("direct_page", SCRIPT)
dp = importlib.util.module_from_spec(spec)
sys.modules["direct_page"] = dp
spec.loader.exec_module(dp)

PATH = "/labops/callback"
SECRET = "SECRET-code-7f3a9c"
TIMEOUT = 8.0


@dataclass
class FakeCert:
    """Минимальный аналог direct_acme.Certificate: пути к цепочке и ключу."""

    host: str
    cert: Path
    key: Path


def make_cert(directory: Path) -> FakeCert:
    """Самоподписанный сертификат на 127.0.0.1 через openssl."""
    key, cert = directory / "key.pem", directory / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "2", "-subj", "/CN=test",
         "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True)
    return FakeCert("127.0.0.1", cert, key)


def client_ctx() -> ssl.SSLContext:
    """Клиент без проверки сертификата: проверяем сервер, а не доверие."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def raw_get(port: int, request: bytes, timeout: float = TIMEOUT) -> bytes:
    """Отправляет сырые байты по TLS и читает ответ до закрытия."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as raw:
        with client_ctx().wrap_socket(raw, server_hostname="127.0.0.1") as tls:
            tls.sendall(request)
            data = b""
            try:
                while True:
                    chunk = tls.recv(65536)
                    if not chunk:
                        break
                    data += chunk
            except (ssl.SSLError, OSError):
                pass
            return data


OTHER_ADDR = "127.0.0.2"  # другой «адрес человека» на той же машине


def get_from(port: int, target: str, source: str) -> bytes:
    """Запрос с заданного исходного адреса (loopback принимает любой 127.x)."""
    with socket.create_connection(("127.0.0.1", port), timeout=TIMEOUT,
                                  source_address=(source, 0)) as raw:
        with client_ctx().wrap_socket(raw, server_hostname="127.0.0.1") as tls:
            tls.sendall(f"GET {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            data = b""
            try:
                while True:
                    chunk = tls.recv(65536)
                    if not chunk:
                        break
                    data += chunk
            except (ssl.SSLError, OSError):
                pass
            return data


def get(port: int, target: str, method: str = "GET") -> bytes:
    """Обычный запрос."""
    return raw_get(port, f"{method} {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode())


def port_closed(port: int) -> bool:
    """True, если на порту больше никто не слушает."""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
    except OSError:
        return True
    return False


class Run:
    """serve_once в отдельном потоке на свободном порту."""

    def __init__(self, test: unittest.TestCase, handler, seconds: float = 20.0) -> None:
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        self.cert = make_cert(Path(self.dir.name))
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(64)
        self.port = self.listener.getsockname()[1]
        self.result: object = None
        self.error: BaseException | None = None
        deadline = time.monotonic() + seconds
        self.thread = threading.Thread(target=self._run, args=(handler, deadline), daemon=True)
        self.thread.start()

    def _run(self, handler, deadline: float) -> None:
        try:
            self.result = dp.serve_once(self.listener, self.cert, PATH, handler, deadline)
        except BaseException as exc:  # noqa: BLE001 - передаём в тест
            self.error = exc

    def join(self, seconds: float = TIMEOUT) -> None:
        self.thread.join(seconds)
        assert not self.thread.is_alive(), "serve_once не завершился"


def good_handler(calls: list):
    """Принимает только state=good; запоминает параметры."""

    def handler(params):
        calls.append(params)
        ok = params.get("state") == ["good"]
        return ok, ok

    return handler


class OpenPortTest(unittest.TestCase):
    """open_port: подставной помощник вместо sudo."""

    def helper(self, body: str) -> str:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "helper"
        path.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(body))
        path.chmod(0o755)
        return str(path)

    def test_returns_listening_socket(self) -> None:
        helper = self.helper('''
            import socket, sys
            s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(4)
            assert sys.argv[1:] == ["443"]
            socket.send_fds(socket.socket(fileno=0), [b"L"], [s.fileno()])
        ''')
        sock = dp.open_port(helper, sudo=())
        self.addCleanup(sock.close)
        port = sock.getsockname()[1]
        socket.create_connection(("127.0.0.1", port), timeout=2).close()

    def test_busy_no_right_error(self) -> None:
        cases = {3: dp.PortBusy, 1: dp.NoRight, 4: dp.PortError, 2: dp.PortError}
        for code, exc in cases.items():
            with self.subTest(code=code):
                helper = self.helper(f"import sys; sys.exit({code})\n")
                with self.assertRaises(exc) as ctx:
                    dp.open_port(helper, sudo=())
                if exc is not dp.PortBusy and exc is not dp.NoRight:
                    self.assertIs(type(ctx.exception), dp.PortError)

    def test_hierarchy(self) -> None:
        self.assertTrue(issubclass(dp.PortBusy, dp.PortError))
        self.assertTrue(issubclass(dp.NoRight, dp.PortError))

    def test_exit_zero_without_socket(self) -> None:
        with self.assertRaises(dp.PortError):
            dp.open_port(self.helper("pass\n"), sudo=())

    def test_missing_sudo_or_helper(self) -> None:
        with self.assertRaises(dp.NoRight):
            dp.open_port("/нет/такого", sudo=())
        with self.assertRaises(dp.NoRight):
            dp.open_port("/bin/true", sudo=("/нет/такого-sudo", "-n"))

    def test_non_stream_socket_rejected(self) -> None:
        helper = self.helper('''
            import socket
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            socket.send_fds(socket.socket(fileno=0), [b"L"], [s.fileno()])
        ''')
        with self.assertRaises(dp.PortError):
            dp.open_port(helper, sudo=())


class ServeTest(unittest.TestCase):
    """serve_once: страницы, фильтрация запросов, закрытие порта."""

    def test_good_return_done_and_port_closed(self) -> None:
        calls: list = []
        run = Run(self, good_handler(calls))
        reply = get(run.port, f"{PATH}?state=good&code={SECRET}&state2=%D1%8F")
        run.join()
        self.assertEqual(run.result, "done")
        self.assertIn(b"HTTP/1.1 200 OK", reply)
        self.assertIn("Готово, вернитесь в Telegram".encode(), reply)
        self.assertEqual(calls, [{"state": ["good"], "code": [SECRET], "state2": ["я"]}])
        self.assertTrue(port_closed(run.port))

    def test_page_headers(self) -> None:
        run = Run(self, lambda params: (True, True))
        reply = get(run.port, PATH)
        run.join()
        head, _, body = reply.partition(b"\r\n\r\n")
        low = head.lower()
        self.assertIn(b"content-type: text/html; charset=utf-8", low)
        self.assertIn(b"cache-control: no-store", low)
        self.assertIn(b"referrer-policy: no-referrer", low)
        self.assertIn(b"content-security-policy: default-src 'none'", low)
        self.assertIn(b"x-content-type-options: nosniff", low)
        self.assertTrue(body.lower().startswith(b"<!doctype html>"))
        self.assertIn(b'<meta charset="utf-8">', body)
        self.assertIn(b'rel="icon" href="data:,"', body)
        self.assertIn(b"Done.", body)
        self.assertNotIn(b"<script", body.lower())

    def test_failure_page(self) -> None:
        run = Run(self, lambda params: (True, False))
        reply = get(run.port, PATH)
        run.join()
        self.assertEqual(run.result, "done")
        self.assertIn("Не получилось, вернитесь в Telegram".encode(), reply)
        self.assertNotIn("Готово".encode(), reply)

    def test_nothing_from_request_is_echoed(self) -> None:
        run = Run(self, lambda params: (True, True))
        reply = get(run.port, f"{PATH}?x=<script>alert(1)</script>{SECRET}&state=<b>")
        run.join()
        self.assertNotIn(SECRET.encode(), reply)
        self.assertNotIn(b"alert", reply)

    def test_foreign_requests_get_404_and_waiting_continues(self) -> None:
        calls: list = []
        run = Run(self, good_handler(calls))
        for target, method in [("/", "GET"), ("/favicon.ico", "GET"), (PATH + "/", "GET"),
                               (PATH + "x?state=good", "GET"), ("/x" + PATH, "GET"),
                               (PATH.upper(), "GET"), (PATH + "?state=good", "POST"),
                               (PATH + "?state=good", "HEAD"), (PATH + "?state=good", "PUT"),
                               ("http://evil" + PATH + "?state=good", "GET")]:
            with self.subTest(target=target, method=method):
                self.assertIn(b"404", get(run.port, target, method).split(b"\r\n")[0])
        self.assertEqual(calls, [])
        # чужой state доходит до обработчика, получает 404, ожидание живо
        self.assertIn(b"404", get(run.port, PATH + "?state=alien").split(b"\r\n")[0])
        self.assertEqual(len(calls), 1)
        self.assertTrue(run.thread.is_alive())
        reply = get(run.port, PATH + "?state=good")
        run.join()
        self.assertIn(b"200 OK", reply)
        self.assertEqual(run.result, "done")

    def test_garbage_instead_of_tls_does_not_interfere(self) -> None:
        calls: list = []
        run = Run(self, good_handler(calls))
        for junk in (b"GET / HTTP/1.1\r\n\r\n", os.urandom(300), b"\x16\x03\x01\x00\x05abc",
                     b"\x00" * 2000, b""):
            with socket.create_connection(("127.0.0.1", run.port), timeout=2) as raw:
                raw.sendall(junk)
        reply = get(run.port, PATH + "?state=good")
        run.join()
        self.assertIn(b"200 OK", reply)
        self.assertEqual(len(calls), 1)

    def test_thirty_hanging_connections_do_not_block(self) -> None:
        run = Run(self, good_handler([]))
        hanging = [socket.create_connection(("127.0.0.1", run.port), timeout=2)
                   for _ in range(30)]
        self.addCleanup(lambda: [s.close() for s in hanging])
        reply = b""
        end = time.monotonic() + 6
        while not reply and time.monotonic() < end:  # человек обновил бы страницу
            try:
                reply = get_from(run.port, PATH + "?state=good", OTHER_ADDR)
            except OSError:
                time.sleep(0.3)
        run.join()
        self.assertIn(b"200 OK", reply)
        self.assertEqual(run.result, "done")

    def test_connection_limit_is_16(self) -> None:
        with mock.patch.object(dp, "EVICT_AGE", 1000.0):
            run = Run(self, good_handler([]), seconds=6)
            # 24 соединения с шести адресов по четыре: предел адреса не мешает, общий - 16
            hanging = [socket.create_connection(("127.0.0.1", run.port), timeout=2,
                                                source_address=(f"127.0.1.{n // 4}", 0))
                       for n in range(24)]
            self.addCleanup(lambda: [s.close() for s in hanging])
            time.sleep(1.0)
            closed = 0
            for sock in hanging:
                sock.settimeout(0.2)
                try:
                    if sock.recv(1) == b"":
                        closed += 1
                except socket.timeout:
                    pass
                except OSError:
                    closed += 1
            self.assertGreaterEqual(closed, 4)  # сверх 16 соединения отброшены
            run.join(10)

    def test_slow_reader_is_cut_after_connection_timeout(self) -> None:
        with mock.patch.object(dp, "CONNECTION_TIMEOUT", 1.5):
            run = Run(self, good_handler([]), seconds=8)
            raw = socket.create_connection(("127.0.0.1", run.port), timeout=6)
            tls = client_ctx().wrap_socket(raw, server_hostname="127.0.0.1")
            started = time.monotonic()
            cut = False
            try:
                for byte in b"GET /labops/callback?state=good HTTP/1.1\r\n" + b"X" * 200:
                    tls.sendall(bytes([byte]))
                    time.sleep(0.2)  # по байту: каждая операция укладывается, всё вместе — нет
                    if time.monotonic() - started > 5:
                        break
            except OSError:
                cut = True
            self.assertTrue(cut, "медленный клиент не отрезан")
            self.assertLess(time.monotonic() - started, 5)
            tls.close()
            self.assertEqual(run.thread.is_alive(), True)
            run.join(10)
            self.assertEqual(run.result, "timeout")

    def test_long_request_line_rejected(self) -> None:
        calls: list = []
        run = Run(self, good_handler(calls))
        long_target = PATH + "?state=good&pad=" + "a" * (dp.MAX_REQUEST_LINE + 10)
        reply = get(run.port, long_target)
        self.assertNotIn(b"200 OK", reply)
        self.assertEqual(calls, [])
        ok = get(run.port, PATH + "?state=good")
        run.join()
        self.assertIn(b"200 OK", ok)

    def test_duplicate_return_handler_called_once_and_not_parallel(self) -> None:
        state = {"calls": 0, "running": 0, "max_running": 0}
        lock = threading.Lock()

        def handler(params):
            with lock:
                state["calls"] += 1
                state["running"] += 1
                state["max_running"] = max(state["max_running"], state["running"])
            time.sleep(0.4)
            with lock:
                state["running"] -= 1
            return True, True

        run = Run(self, handler)
        replies: list[bytes] = []

        def hit() -> None:
            try:
                replies.append(get(run.port, PATH + "?state=good"))
            except OSError:
                replies.append(b"")

        threads = [threading.Thread(target=hit) for _ in range(5)]
        for item in threads:
            item.start()
        for item in threads:
            item.join(TIMEOUT)
        run.join()
        self.assertEqual(state["calls"], 1)
        self.assertEqual(state["max_running"], 1)
        # повтор с тем же state получает ту же страницу, второго обмена нет (М1)
        self.assertGreaterEqual(sum(b"200 OK" in r for r in replies), 2)
        self.assertFalse(any(b"404" in r for r in replies))

    def test_address_key(self) -> None:
        """IPv4 как есть, IPv6 по /64, IPv4-mapped приводится к IPv4 (И2)."""
        self.assertEqual(dp.address_key("203.0.113.5"), "203.0.113.5")
        self.assertEqual(dp.address_key("::ffff:203.0.113.5"), "203.0.113.5")
        self.assertEqual(dp.address_key("2001:db8:0:1::1"), dp.address_key("2001:db8:0:1::ffff"))
        self.assertNotEqual(dp.address_key("2001:db8:0:1::1"), dp.address_key("2001:db8:0:2::1"))
        self.assertNotEqual(dp.address_key("203.0.113.5"), dp.address_key("203.0.113.6"))

    def test_per_address_limit_closes_extra_and_keeps_earlier(self) -> None:
        """Сверх MAX_PER_ADDRESS соединения одного адреса закрываются, ранние живут (И2)."""
        with mock.patch.object(dp, "EVICT_AGE", 0.0):  # вытеснение не должно подменять предел
            run = Run(self, good_handler([]), seconds=6)
            hanging = []
            for _ in range(dp.MAX_PER_ADDRESS + 3):
                hanging.append(socket.create_connection(("127.0.0.1", run.port), timeout=2))
                time.sleep(0.05)
            self.addCleanup(lambda: [s.close() for s in hanging])
            time.sleep(0.5)
            states = []
            for sock in hanging:
                sock.settimeout(0.2)
                try:
                    states.append("closed" if sock.recv(1) == b"" else "open")
                except socket.timeout:
                    states.append("open")
                except OSError:
                    states.append("closed")
            self.assertEqual(states[:dp.MAX_PER_ADDRESS], ["open"] * dp.MAX_PER_ADDRESS)
            self.assertEqual(states[dp.MAX_PER_ADDRESS:], ["closed"] * 3)
            run.join(10)

    def test_full_table_evicts_from_busiest_address_not_oldest_overall(self) -> None:
        """Место освобождает адрес с наибольшим числом соединений, а не самое старое вообще (И2)."""
        with mock.patch.object(dp, "EVICT_AGE", 0.0):
            run = Run(self, good_handler([]), seconds=8)
            socks: dict[str, list[socket.socket]] = {}

            def open_from(source: str) -> None:
                socks.setdefault(source, []).append(socket.create_connection(
                    ("127.0.0.1", run.port), timeout=2, source_address=(source, 0)))
                time.sleep(0.05)

            open_from("127.0.2.1")  # человек: одно соединение, самое старое из всех
            for source, count in (("127.0.1.1", 4), ("127.0.1.2", 4), ("127.0.1.3", 4),
                                  ("127.0.1.4", 3)):
                for _ in range(count):
                    open_from(source)
            self.addCleanup(lambda: [s.close() for v in socks.values() for s in v])
            open_from("127.0.3.1")  # реестр полон (16): кто-то должен уступить место

            def closed(sock: socket.socket) -> bool:
                sock.settimeout(0.2)
                try:
                    return sock.recv(1) == b""
                except socket.timeout:
                    return False
                except OSError:
                    return True

            self.assertFalse(closed(socks["127.0.2.1"][0]), "самое старое чужое вытеснено")
            self.assertFalse(closed(socks["127.0.3.1"][0]))
            evicted = sum(closed(s) for k in ("127.0.1.1", "127.0.1.2", "127.0.1.3")
                          for s in socks[k])
            self.assertEqual(evicted, 1)
            run.join(10)

    def test_slow_client_passes_during_flood_from_one_address(self) -> None:
        """Поток пустых соединений с одного адреса не мешает медленному человеку (И2)."""
        run = Run(self, good_handler([]), seconds=15)
        stop = threading.Event()
        kept: list[socket.socket] = []

        def flood() -> None:
            while not stop.is_set():
                try:
                    kept.append(socket.create_connection(("127.0.0.1", run.port), timeout=1))
                except OSError:
                    pass
                if len(kept) > 40:
                    for old in kept[:20]:
                        old.close()
                    del kept[:20]
                time.sleep(0.005)

        thread = threading.Thread(target=flood, daemon=True)
        thread.start()
        self.addCleanup(lambda: [s.close() for s in kept])
        self.addCleanup(stop.set)
        time.sleep(0.5)
        reply = b""
        try:
            with socket.create_connection(("127.0.0.1", run.port), timeout=5,
                                          source_address=(OTHER_ADDR, 0)) as raw:
                time.sleep(0.6)
                tls = client_ctx().wrap_socket(raw, server_hostname="127.0.0.1")
                time.sleep(0.6)
                tls.sendall(f"GET {PATH}?state=good HTTP/1.1\r\nHost: x\r\n\r\n".encode())
                reply = tls.recv(65536)
                tls.close()
        finally:
            stop.set()
        run.join(10)
        self.assertIn(b"200 OK", reply)

    def test_reload_with_same_state_during_exchange_gets_same_page(self) -> None:
        """Повтор с тем же state во время обмена ждёт итога и не запускает второй обмен (М1)."""
        started, release = threading.Event(), threading.Event()
        calls: list = []

        def handler(params):
            calls.append(params)
            started.set()
            release.wait(10)
            return True, True

        run = Run(self, handler)
        replies: dict[str, bytes] = {}

        def hit(name: str, target: str) -> None:
            replies[name] = get(run.port, target)

        first = threading.Thread(target=hit, args=("first", PATH + "?state=good&code=a"))
        first.start()
        self.assertTrue(started.wait(5))
        second = threading.Thread(target=hit, args=("second", PATH + "?state=good&code=a"))
        other = threading.Thread(target=hit, args=("other", PATH + "?state=zzz&code=a"))
        second.start()
        other.start()
        time.sleep(0.5)
        release.set()
        for item in (first, second, other):
            item.join(TIMEOUT)
        run.join()
        self.assertEqual(len(calls), 1)
        self.assertIn(b"200 OK", replies["first"])
        self.assertIn(b"200 OK", replies["second"])
        self.assertIn("Готово, вернитесь в Telegram".encode(), replies["second"])
        self.assertIn(b"404", replies.get("other", b"404"))  # чужой state страницы не получает

    def test_foreign_state_does_not_hold_places_during_exchange(self) -> None:
        """Н6: занятыми считаются только обмен и повтор с тем же state, чужие - нет."""
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def handler(params):
            started.set()
            release.wait(10)
            return True, True

        servers: list = []
        real = dp._Server

        def make(*args):
            servers.append(real(*args))
            return servers[-1]

        with mock.patch.object(dp, "_Server", make):
            run = Run(self, handler)
            for state in ("good", "good", "zzz", "yyy"):
                threading.Thread(target=get, args=(run.port, f"{PATH}?state={state}&code=a"),
                                 daemon=True).start()
                self.assertTrue(started.wait(5))
            time.sleep(0.5)
            with servers[0].lock:
                busy = sorted(conn.busy for conn in servers[0].active.values())
            self.assertEqual(busy, [False, False, True, True])
            release.set()
            run.join()

    def test_long_handler_is_not_cut_by_sweep_or_eviction(self) -> None:
        """Handler работает дольше предела соединения, вокруг 30 чужих — ответ всё равно придёт."""
        started = threading.Event()

        def handler(params):
            started.set()
            time.sleep(3.5)  # втрое дольше укороченного предела соединения
            return True, True

        with mock.patch.object(dp, "CONNECTION_TIMEOUT", 1.0), \
                mock.patch.object(dp, "EVICT_AGE", 0.2):
            run = Run(self, handler)
            box: list[bytes] = []
            client = threading.Thread(
                target=lambda: box.append(get(run.port, PATH + "?state=good")))
            client.start()
            self.assertTrue(started.wait(5))
            hanging = []
            for _ in range(30):
                try:
                    hanging.append(socket.create_connection(("127.0.0.1", run.port), timeout=2))
                except OSError:
                    pass
                time.sleep(0.05)
            self.addCleanup(lambda: [s.close() for s in hanging])
            client.join(15)
            run.join(10)
        self.assertEqual(run.result, "done")
        self.assertIn("Готово, вернитесь в Telegram".encode(), box[0])

    def test_deadline_during_handler_waits_and_returns_done(self) -> None:
        """Срок вышел, пока handler обрабатывает верный возврат: порт закрыт сразу, итог done."""
        started = threading.Event()
        calls: list = []

        def handler(params):
            calls.append(params)
            started.set()
            time.sleep(2.0)
            return True, True

        run = Run(self, handler, seconds=1.0)
        box: list[bytes] = []
        client = threading.Thread(target=lambda: box.append(get(run.port, PATH + "?state=good")))
        client.start()
        self.assertTrue(started.wait(5))
        time.sleep(1.5)  # срок вышел, handler ещё работает
        self.assertTrue(port_closed(run.port), "порт не закрыт сразу по сроку")
        self.assertTrue(run.thread.is_alive(), "serve_once не дождался handler")
        client.join(10)
        run.join(10)
        self.assertEqual(run.result, "done")
        self.assertIn("Готово".encode(), box[0])
        self.assertEqual(len(calls), 1)

    def test_no_new_handler_calls_after_deadline(self) -> None:
        """Запрос, пришедший к замку handler после срока, handler не вызывает."""
        entered = threading.Event()
        release = threading.Event()
        calls: list = []

        def handler(params):
            calls.append(params)
            entered.set()
            release.wait(10)
            return False, False  # возврат не завершён: ждём дальше

        run = Run(self, handler, seconds=1.0)
        first = threading.Thread(target=lambda: get(run.port, PATH + "?state=a"))
        first.start()
        self.assertTrue(entered.wait(5))
        second_reply: list[bytes] = []
        second = threading.Thread(
            target=lambda: second_reply.append(get(run.port, PATH + "?state=b")))
        second.start()  # встал в очередь к замку handler
        time.sleep(1.5)  # срок вышел
        release.set()
        first.join(10)
        second.join(10)
        run.join(10)
        self.assertEqual(len(calls), 1)
        self.assertEqual(run.result, "timeout")
        self.assertTrue(port_closed(run.port))

    def test_timeout_closes_port(self) -> None:
        run = Run(self, good_handler([]), seconds=0.6)
        run.join()
        self.assertEqual(run.result, "timeout")
        self.assertTrue(port_closed(run.port))

    def test_handler_exception_closes_port_and_raises(self) -> None:
        def handler(params):
            raise RuntimeError("boom")

        run = Run(self, handler)
        reply = get(run.port, PATH)
        run.join()
        self.assertIsInstance(run.error, RuntimeError)
        self.assertIn("Не получилось".encode(), reply)
        self.assertTrue(port_closed(run.port))

    def test_bad_certificate_closes_port(self) -> None:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        bad = FakeCert("x", Path("/нет/cert"), Path("/нет/key"))
        with self.assertRaises(OSError):
            dp.serve_once(listener, bad, PATH, lambda p: (True, True), time.monotonic() + 5)
        self.assertTrue(port_closed(port))

    def test_tls_version_at_least_1_2(self) -> None:
        run = Run(self, good_handler([]))
        old = client_ctx()
        old.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        try:
            old.maximum_version = ssl.TLSVersion.TLSv1_1
        except (ValueError, ssl.SSLError):
            old = None
        if old is not None:
            try:
                with socket.create_connection(("127.0.0.1", run.port), timeout=3) as raw:
                    old.wrap_socket(raw, server_hostname="127.0.0.1").close()
                negotiated_old = True
            except (ssl.SSLError, OSError):
                negotiated_old = False
            self.assertFalse(negotiated_old, "сервер принял TLS старше 1.2")
        with socket.create_connection(("127.0.0.1", run.port), timeout=3) as raw:
            with client_ctx().wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                self.assertIn(tls.version(), ("TLSv1.2", "TLSv1.3"))
                tls.sendall(f"GET {PATH}?state=good HTTP/1.1\r\n\r\n".encode())
                tls.recv(10)
        run.join()

    def test_no_secrets_in_logs_or_output(self) -> None:
        records: list[logging.LogRecord] = []

        class Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        root = logging.getLogger()
        handler = Collect(level=logging.DEBUG)
        root.addHandler(handler)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        self.addCleanup(lambda: (root.removeHandler(handler), root.setLevel(old_level)))

        def explode(params):
            raise ValueError(f"token {SECRET} path {PATH}")

        calls: list = []
        run = Run(self, good_handler(calls))
        get(run.port, f"{PATH}?state=alien&code={SECRET}")
        get(run.port, f"/other?code={SECRET}")
        raw_get(run.port, b"\x00garbage " + SECRET.encode())
        get(run.port, f"{PATH}?state=good&code={SECRET}")
        run.join()
        run2 = Run(self, explode)
        get(run2.port, f"{PATH}?code={SECRET}")
        run2.join()
        text = "\n".join(r.getMessage() + str(r.args) + str(r.exc_text) for r in records)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(PATH, text)
        self.assertNotIn("alien", text)


LISTENER_PROGRAM = textwrap.dedent('''
    import importlib.util, socket, sys, time, os, signal
    spec = importlib.util.spec_from_file_location("direct_page", sys.argv[1])
    dp = importlib.util.module_from_spec(spec); sys.modules["direct_page"] = dp
    spec.loader.exec_module(dp)
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(8)
    print(s.getsockname()[1], flush=True)
    mode = sys.argv[2]
    if mode == "alarm":
        dp.arm_deadline(1.0)
        time.sleep(30)
    elif mode == "disarm":
        dp.arm_deadline(0.5); dp.disarm(); time.sleep(1.5); print("alive", flush=True)
    else:
        class C: cert = sys.argv[3]; key = sys.argv[4]
        dp.serve_once(s, C, "/labops/callback", lambda p: (False, False), time.monotonic() + 60)
''')


class ProcessTest(unittest.TestCase):
    """Порт после SIGKILL и аварийный предел — в отдельных процессах."""

    def start(self, mode: str, *extra: str) -> tuple[subprocess.Popen, int]:
        proc = subprocess.Popen([sys.executable, "-c", LISTENER_PROGRAM, str(SCRIPT), mode, *extra],
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdout.close()))
        return proc, int(proc.stdout.readline())

    def test_port_closed_after_sigkill(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cert = make_cert(Path(directory.name))
        proc, port = self.start("serve", str(cert.cert), str(cert.key))
        self.assertFalse(port_closed(port))
        proc.send_signal(signal.SIGKILL)
        proc.wait(5)
        self.assertTrue(port_closed(port))

    def test_alarm_exits_and_closes_port(self) -> None:
        proc, port = self.start("alarm")
        self.assertEqual(proc.wait(10), dp.DEADLINE_EXIT_CODE)
        self.assertTrue(port_closed(port))

    def test_disarm_cancels_alarm(self) -> None:
        proc, _port = self.start("disarm")
        self.assertEqual(proc.stdout.readline().strip(), "alive")
        self.assertEqual(proc.wait(10), 0)

    def test_arm_rejects_nonpositive(self) -> None:
        with self.assertRaises(ValueError):
            dp.arm_deadline(0)


FORM_PATH = "/connect/app/TOKEN-0123456789abcdefghijklmnopqrstuvwxyz"
FORM_ID, FORM_SECRET = "1234567890", "AppSecretValue0123456789"
FORM_TARGET = "https://www.instagram.com/oauth/authorize?state=x"
FORM_HTML = b"<!doctype html><html><body><form method=post>FORM</form></body></html>"
FORM_ERR_HTML = b"<!doctype html><html><body>FORM-ERROR</body></html>"


class FormCase(unittest.TestCase):
    """serve_once с формой: GET/POST на одноразовый путь рядом с обычным возвратом."""

    def start(self, submit=None, handler=None, seconds: float = 10.0):
        self.submitted: list = []

        def default_submit(fields):
            self.submitted.append(fields)
            ok = fields.get("client_id") == [FORM_ID]
            return FORM_TARGET if ok else None

        form = dp.FormRoute(FORM_PATH, lambda error: FORM_ERR_HTML if error else FORM_HTML,
                            submit or default_submit)
        run = Run.__new__(Run)
        run.dir = tempfile.TemporaryDirectory()
        self.addCleanup(run.dir.cleanup)
        run.cert = make_cert(Path(run.dir.name))
        run.listener = socket.socket()
        run.listener.bind(("127.0.0.1", 0))
        run.listener.listen(64)
        run.port = run.listener.getsockname()[1]
        run.result, run.error = None, None
        deadline = time.monotonic() + seconds

        def target() -> None:
            try:
                run.result = dp.serve_once(run.listener, run.cert, PATH,
                                           handler or (lambda params: (True, True)), deadline,
                                           form=form)
            except BaseException as exc:  # noqa: BLE001
                run.error = exc

        run.thread = threading.Thread(target=target, daemon=True)
        run.thread.start()
        return run

    @staticmethod
    def post(port: int, body: bytes | str, target: str = FORM_PATH,
             content_type: str | None = "application/x-www-form-urlencoded",
             length: int | None = -1, extra: str = "") -> bytes:
        data = body.encode() if isinstance(body, str) else body
        head = f"POST {target} HTTP/1.1\r\nHost: x\r\n"
        if content_type is not None:
            head += f"Content-Type: {content_type}\r\n"
        if length is not None:
            head += f"Content-Length: {len(data) if length == -1 else length}\r\n"
        return raw_get(port, (head + extra + "\r\n").encode() + data)

    @staticmethod
    def good_body() -> str:
        return f"client_id={FORM_ID}&client_secret={FORM_SECRET}"

    def test_get_returns_form_with_contract_headers(self) -> None:
        run = self.start()
        reply = get(run.port, FORM_PATH)
        head, _, body = reply.partition(b"\r\n\r\n")
        self.assertIn(b"HTTP/1.1 200 OK", head)
        self.assertEqual(body, FORM_HTML)
        low = head.lower()
        self.assertIn(b"content-type: text/html; charset=utf-8", low)
        self.assertIn(b"cache-control: no-store", low)
        self.assertIn(b"referrer-policy: no-referrer", low)
        self.assertIn(b"content-security-policy: default-src 'none'; style-src 'unsafe-inline'; "
                      b"form-action 'self'", low)
        self.assertIn(b"x-frame-options: deny", low)
        self.assertIn(b"content-length: " + str(len(FORM_HTML)).encode(), low)

    def test_form_get_does_not_finish_waiting(self) -> None:
        run = self.start()
        get(run.port, FORM_PATH)
        get(run.port, FORM_PATH)
        self.assertTrue(run.thread.is_alive())
        self.assertFalse(port_closed(run.port))

    def test_good_post_gives_303_and_burns_path(self) -> None:
        run = self.start()
        reply = self.post(run.port, self.good_body())
        head = reply.partition(b"\r\n\r\n")[0]
        self.assertTrue(head.startswith(b"HTTP/1.1 303 See Other"))
        self.assertIn(f"Location: {FORM_TARGET}".encode(), head)
        self.assertIn(b"content-length: 0", head.lower())
        self.assertIn(b"cache-control: no-store", head.lower())
        self.assertIn(b"referrer-policy: no-referrer", head.lower())
        self.assertEqual(self.submitted, [{"client_id": [FORM_ID],
                                           "client_secret": [FORM_SECRET]}])
        for again in (get(run.port, FORM_PATH), self.post(run.port, self.good_body())):
            self.assertIn(b"HTTP/1.1 404 Not Found", again)
            self.assertNotIn(b"FORM", again)
        self.assertEqual(len(self.submitted), 1)
        self.assertTrue(run.thread.is_alive())  # возврат всё ещё ждём

    def test_wrong_shape_returns_form_with_error_without_echo(self) -> None:
        run = self.start()
        reply = self.post(run.port, f"client_id=abc&client_secret={FORM_SECRET}")
        self.assertIn(b"200 OK", reply.partition(b"\r\n")[0])
        self.assertTrue(reply.endswith(FORM_ERR_HTML))
        self.assertNotIn(FORM_SECRET.encode(), reply)
        self.assertNotIn(b"abc", reply.partition(b"\r\n\r\n")[2])
        self.assertIn(b"form-action 'self'", reply)
        # путь не сгорел: верный POST после неверного проходит
        self.assertIn(b"303 See Other", self.post(run.port, self.good_body()))

    def test_only_exact_path(self) -> None:
        run = self.start()
        for target in (FORM_PATH + "/", FORM_PATH + "?a=1", FORM_PATH[:-1], FORM_PATH.upper(),
                       FORM_PATH + "x", "/x" + FORM_PATH, "/connect/app/", "/connect/app",
                       "/connect/app/%s" % FORM_PATH.rsplit("/", 1)[1].replace("T", "%54", 1)):
            with self.subTest(target=target):
                self.assertIn(b"404 Not Found", get(run.port, target))
                self.assertIn(b"404 Not Found", self.post(run.port, self.good_body(), target))
        self.assertEqual(self.submitted, [])

    def test_other_methods_get_404(self) -> None:
        run = self.start()
        for method in ("PUT", "DELETE", "HEAD", "OPTIONS", "PATCH"):
            with self.subTest(method):
                self.assertIn(b"404 Not Found", get(run.port, FORM_PATH, method))
        self.assertEqual(self.submitted, [])

    def test_content_type_and_length_rules(self) -> None:
        run = self.start()
        body = self.good_body()
        self.assertIn(b"415", self.post(run.port, body, content_type="text/plain").partition(
            b"\r\n")[0])
        self.assertIn(b"415", self.post(run.port, body, content_type=None).partition(b"\r\n")[0])
        self.assertIn(b"411", self.post(run.port, body, length=None).partition(b"\r\n")[0])
        self.assertIn(b"400", self.post(run.port, body, extra="Transfer-Encoding: chunked\r\n"
                                        ).partition(b"\r\n")[0])
        self.assertIn(b"400", self.post(run.port, body, extra="Content-Length: 3\r\n"
                                        ).partition(b"\r\n")[0])  # повтор заголовка
        self.assertEqual(self.submitted, [])
        # charset допустим
        ok = self.post(run.port, body,
                       content_type="application/x-www-form-urlencoded; charset=UTF-8")
        self.assertIn(b"303 See Other", ok)

    def test_body_limit_4096(self) -> None:
        run = self.start()
        over = self.post(run.port, "a=" + "x" * 4095)  # 4097 байт
        self.assertIn(b"413", over.partition(b"\r\n")[0])
        # заявленный большой размер отвергается ДО чтения тела
        lie = self.post(run.port, "a=b", length=10_000_000)
        self.assertIn(b"413", lie.partition(b"\r\n")[0])
        exact = self.post(run.port, "a=" + "x" * 4094)  # ровно 4096: читается, вид неверный
        self.assertIn(b"200 OK", exact.partition(b"\r\n")[0])
        self.assertTrue(exact.endswith(FORM_ERR_HTML))
        self.assertEqual(self.submitted, [{"a": ["x" * 4094]}])
        self.assertTrue(run.thread.is_alive())

    def test_negative_or_garbage_length(self) -> None:
        run = self.start()
        for value in ("-1", "abc", "1e3", "١٢", ""):
            with self.subTest(value):
                reply = raw_get(run.port, (
                    f"POST {FORM_PATH} HTTP/1.1\r\nHost: x\r\n"
                    f"Content-Type: application/x-www-form-urlencoded\r\n"
                    f"Content-Length: {value}\r\n\r\n").encode())
                self.assertNotIn(b"303", reply)
        self.assertEqual(self.submitted, [])

    def test_slow_body_is_cut_by_connection_timeout(self) -> None:
        run = self.start()
        with mock.patch.object(dp, "CONNECTION_TIMEOUT", 1.5):
            started = time.monotonic()
            with socket.create_connection(("127.0.0.1", run.port), timeout=TIMEOUT) as raw:
                with client_ctx().wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                    tls.sendall((f"POST {FORM_PATH} HTTP/1.1\r\nHost: x\r\n"
                                 "Content-Type: application/x-www-form-urlencoded\r\n"
                                 "Content-Length: 100\r\n\r\nclient_id=").encode())
                    data = b""
                    try:
                        while chunk := tls.recv(4096):
                            data += chunk
                    except (ssl.SSLError, OSError):
                        pass
            self.assertLess(time.monotonic() - started, 6)
        self.assertNotIn(b"303", data)
        self.assertEqual(self.submitted, [])
        self.assertIn(b"303 See Other", self.post(run.port, self.good_body()))

    def test_body_split_across_packets(self) -> None:
        run = self.start()
        body = self.good_body().encode()
        with socket.create_connection(("127.0.0.1", run.port), timeout=TIMEOUT) as raw:
            with client_ctx().wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                tls.sendall((f"POST {FORM_PATH} HTTP/1.1\r\nHost: x\r\n"
                             "Content-Type: application/x-www-form-urlencoded\r\n"
                             f"Content-Length: {len(body)}\r\n\r\n").encode())
                time.sleep(0.2)
                tls.sendall(body[:10])
                time.sleep(0.2)
                tls.sendall(body[10:])
                data = b""
                while chunk := tls.recv(4096):
                    data += chunk
        self.assertIn(b"303 See Other", data)

    def test_non_ascii_or_malformed_body_is_error_form(self) -> None:
        run = self.start()
        reply = self.post(run.port, "client_id=\u044f".encode())
        self.assertTrue(reply.endswith(FORM_ERR_HTML))
        raw_utf8 = self.post(run.port, b"client_id=%FF%FE&client_secret=x")
        self.assertNotIn(b"303", raw_utf8)

    def test_location_injection_is_refused_and_path_stays(self) -> None:
        targets = ["https://a.test/x\r\nSet-Cookie: s=1", "https://a.test/x\nX: y",
                   "http://a.test/x", "javascript:alert(1)", "https://a.test/ x",
                   "https://a.test/\u044f", "", "//a.test/x"]
        for target in targets:
            with self.subTest(target=target):
                run = self.start(submit=lambda fields, t=target: t)
                with self.assertLogs("direct_page", "ERROR"):
                    reply = self.post(run.port, self.good_body())
                self.assertIn(b"500", reply.partition(b"\r\n")[0])
                self.assertNotIn(b"Set-Cookie", reply)
                self.assertNotIn(b"Location", reply)
                self.assertTrue(run.thread.is_alive())

    def test_submit_exception_gives_500_without_burning(self) -> None:
        calls: list[int] = []

        def submit(fields):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError(FORM_SECRET)
            return FORM_TARGET

        run = self.start(submit=submit)
        with self.assertLogs("direct_page", "ERROR") as logs:
            first = self.post(run.port, self.good_body())
        self.assertIn(b"500", first.partition(b"\r\n")[0])
        self.assertNotIn(FORM_SECRET.encode(), first)
        self.assertNotIn(FORM_SECRET, "\n".join(logs.output))
        self.assertIn(b"303 See Other", self.post(run.port, self.good_body()))

    def test_concurrent_posts_submit_once(self) -> None:
        count: list[int] = []

        def submit(fields):
            count.append(1)
            time.sleep(0.3)
            return FORM_TARGET

        run = self.start(submit=submit)
        replies: list[bytes] = []
        threads = [threading.Thread(
            target=lambda: replies.append(self.post(run.port, self.good_body())))
            for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(TIMEOUT * 2)
        self.assertEqual(len(count), 1)
        self.assertEqual(sum(b"303 See Other" in r for r in replies), 1)
        self.assertEqual(sum(b"404 Not Found" in r for r in replies), 2)

    def test_callback_still_finishes_and_form_is_then_gone(self) -> None:
        calls: list = []
        run = self.start(handler=good_handler(calls))
        self.assertIn(b"303", self.post(run.port, self.good_body()))
        reply = get(run.port, f"{PATH}?state=good")
        run.join()
        self.assertEqual(run.result, "done")
        self.assertIn("Готово, вернитесь в Telegram".encode(), reply)
        self.assertTrue(port_closed(run.port))

    def test_form_path_does_not_reach_callback_handler(self) -> None:
        calls: list = []
        run = self.start(handler=good_handler(calls))
        get(run.port, FORM_PATH)
        self.post(run.port, self.good_body())
        self.assertEqual(calls, [])

    def test_timeout_closes_port_with_form(self) -> None:
        run = self.start(seconds=1.0)
        get(run.port, FORM_PATH)
        run.join(TIMEOUT)
        self.assertEqual(run.result, "timeout")
        self.assertTrue(port_closed(run.port))

    def test_without_form_form_path_is_plain_404(self) -> None:
        run = Run(self, lambda params: (True, True))
        self.assertIn(b"404 Not Found", get(run.port, FORM_PATH))
        self.assertIn(b"404 Not Found", FormCase.post(run.port, "a=b"))
        reply = get(run.port, PATH)
        run.join()
        # заголовки возврата прежние: CSP с form-action 'none'
        self.assertIn(b"form-action 'none'", reply)
        self.assertNotIn(b"x-frame-options", reply.lower())

    def test_no_secret_in_logs(self) -> None:
        run = self.start()
        with self.assertLogs("direct_page", "DEBUG") as logs:
            logging.getLogger("direct_page").debug("пробная запись")
            self.post(run.port, self.good_body())
            self.post(run.port, f"client_id=bad&client_secret={FORM_SECRET}", "/zzz")
        text = "\n".join(logs.output)
        self.assertNotIn(FORM_SECRET, text)
        self.assertNotIn(FORM_PATH, text)


if __name__ == "__main__":
    unittest.main()
