#!/usr/bin/env python3
"""Сквозной тест пути «подключение через своё приложение человека».

Настоящие модули: direct_connect, direct_apps, direct_page, direct_store, direct_bridge и
настоящий apps.json (Instagram). Заглушка direct_apps_stub не используется.
Подменяется только внешнее:
  * Meta - учебный HTTPS-сервер на 127.0.0.1 (``Transport`` из direct_http);
  * порт 443 - слушающий сокет на 127.0.0.1 со свободным номером;
  * сертификат - самоподписанный (openssl), хост страницы - 127.0.0.1;
  * право на порт и сигнал аварийного срока - пустышки (сигналы только в главном потоке).
Страницу открывает настоящий TLS-клиент. Сети и живых агентов тест не касается.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import io
import json
import logging
import queue
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))
sys.path.insert(0, str(HERE))

import connect_service as cs  # noqa: E402
import direct_apps  # noqa: E402
import direct_bridge  # noqa: E402
import direct_connect as dc  # noqa: E402
import direct_page  # noqa: E402
import direct_store  # noqa: E402
import direct_testkit as kit  # noqa: E402

KEY = "instagram"
NAME = "Instagram"
CHAT = "4242"
HOST = "127.0.0.1"
REDIRECT = f"https://{HOST}/connect/callback"
IG_HOSTS = ("www.instagram.com", "api.instagram.com", "graph.instagram.com")
JOIN_S = 20.0
HTTP_TIMEOUT_S = 15.0
DAY = 86400.0
LONG_LIFETIME_S = 60 * DAY
FILE_MODE = 0o600
BAD_ID = "QQQ-not-a-number"
BAD_SECRET = "tooshort-Zq7"
HEX_BYTES = 16


# --- учебная Meta -------------------------------------------------------------------------
class FakeMeta:
    """Учебные серверы Instagram: один HTTPS-сервер, одно имя на все три домена.

    Атрибуты-переключатели: ``refresh_mode`` ("" | "reject"), ``refresh_delay``,
    ``me_401_once`` (первый запрос профиля получает 401), ``expires_in``.
    """

    def __init__(self, directory: Path, app_id: str, app_secret: str) -> None:
        self.ca = kit.Ca(directory)
        cert, key = self.ca.issue(list(IG_HOSTS))
        self.app_id, self.app_secret = app_id, app_secret
        self.lock = threading.Lock()
        self.requests: list[dict[str, str]] = []   # метод, host, path, query, body
        self.issued: list[str] = []                # все выданные учебные секреты
        self.codes: dict[str, str] = {}            # код -> адрес возврата
        self.short: set[str] = set()
        self.valid: set[str] = set()               # действующие долгие ключи
        self.refresh_mode = ""
        self.refresh_delay = 0.0
        self.me_401_once = False
        self.expires_in = int(LONG_LIFETIME_S)
        self.exchange_secrets: list[str] = []      # client_secret, пришедшие в обмене
        meta = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a: object) -> None:
                """Тишина."""

            def _send(self, status: int, obj: Any) -> None:
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self, method: str) -> None:
                host = (self.headers.get("Host") or "").split(":")[0]
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode() if length else ""
                parts = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                form = {k: v[0] for k, v in parse_qs(body).items()}
                with meta.lock:
                    meta.requests.append({"method": method, "host": host, "path": parts.path,
                                          "query": parts.query, "body": body})
                status, obj = meta.route(method, host, parts.path, query, form)
                self._send(status, obj)

            def do_GET(self) -> None:  # noqa: N802
                self._handle("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._handle("POST")

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        self.server = kit.QuietServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """Останавливает сервер."""
        self.server.shutdown()
        self.server.server_close()

    def transport(self) -> Any:
        """Любое имя ведёт на этот сервер; доверие - нашему CA."""
        return kit.make_transport(self.port, self.ca.cert)

    def secret(self, prefix: str) -> str:
        """Новое учебное значение (буквы и цифры); запоминается для поиска утечек."""
        value = prefix + secrets.token_hex(HEX_BYTES)
        with self.lock:
            self.issued.append(value)
        return value

    def count(self, method: str, path: str) -> int:
        """Сколько запросов пришло на путь."""
        with self.lock:
            return sum(1 for r in self.requests if (r["method"], r["path"]) == (method, path))

    def human_allows(self, location: str) -> dict[str, str]:
        """Человек нажал «Разрешить» на странице Instagram: параметры возврата (код и state)."""
        parts = urlsplit(location)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        assert (parts.scheme, parts.hostname, parts.path) == (
            "https", "www.instagram.com", "/oauth/authorize"), location
        assert query["client_id"] == self.app_id and query["redirect_uri"] == REDIRECT
        assert query["response_type"] == "code" and query["scope"] == "instagram_business_basic"
        code = self.secret("code")
        with self.lock:
            self.codes[code] = query["redirect_uri"]
        return {"code": code, "state": query["state"]}

    def route(self, method: str, host: str, path: str, query: dict[str, str],
              form: dict[str, str]) -> tuple[int, Any]:
        """Ответ Meta на один запрос."""
        err190 = {"error": {"message": "Invalid token", "code": 190}}
        if method == "POST" and (host, path) == ("api.instagram.com", "/oauth/access_token"):
            with self.lock:
                redirect = self.codes.pop(form.get("code", ""), None)
                self.exchange_secrets.append(form.get("client_secret", ""))
            ok = (redirect == REDIRECT and form.get("client_id") == self.app_id
                  and form.get("client_secret") == self.app_secret
                  and form.get("grant_type") == "authorization_code"
                  and form.get("redirect_uri") == REDIRECT)
            if not ok:
                return 400, {"error_type": "OAuthException", "code": 400,
                             "error_message": "Invalid client secret or code"}
            token = self.secret("short")
            with self.lock:
                self.short.add(token)
            return 200, {"data": [{"access_token": token, "user_id": "17841400000000000"}]}
        if method == "GET" and (host, path) == ("graph.instagram.com", "/access_token"):
            ok = (query.get("grant_type") == "ig_exchange_token"
                  and query.get("client_secret") == self.app_secret
                  and query.get("access_token") in self.short)
            if not ok:
                return 400, err190
            token = self.secret("long")
            with self.lock:
                self.valid.add(token)
            return 200, {"access_token": token, "token_type": "bearer",
                         "expires_in": self.expires_in}
        if method == "GET" and (host, path) == ("graph.instagram.com", "/refresh_access_token"):
            if self.refresh_delay:
                time.sleep(self.refresh_delay)
            ok = (query.get("grant_type") == "ig_refresh_token"
                  and query.get("access_token") in self.valid and not self.refresh_mode)
            if not ok:
                return 400, err190
            token = self.secret("renew")
            with self.lock:
                self.valid.add(token)
            return 200, {"access_token": token, "token_type": "bearer",
                         "expires_in": self.expires_in}
        if method == "GET" and host == "graph.instagram.com" and path.endswith("/me"):
            with self.lock:
                once, self.me_401_once = self.me_401_once, False
                good = query.get("access_token") in self.valid
            if once or not good:
                return 401, err190
            return 200, {"user_id": "17841400000000000", "username": "demo_account",
                         "followers_count": 5, "media_count": 3,
                         "private_extra": "must-not-pass"}
        if method == "GET" and host == "graph.instagram.com" and path.endswith("/me/media"):
            if query.get("access_token") not in self.valid:
                return 401, err190
            return 200, {"data": [{"id": str(n), "caption": f"post {n}", "owner_email": "x@y"}
                                  for n in range(30)]}
        return 404, {"error": {"code": 1}}


# --- окружение: порт, сертификат, клиент ---------------------------------------------------
@dataclass
class SelfCert:
    """Самоподписанный сертификат: как direct_acme.Certificate (host, cert, key)."""

    host: str
    cert: Path
    key: Path


def make_cert(directory: Path) -> SelfCert:
    """Самоподписанный сертификат на 127.0.0.1 через openssl."""
    key, cert = directory / "page.key", directory / "page.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "2", "-subj", "/CN=page",
         "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
    return SelfCert(HOST, cert, key)


class Port:
    """Порт 443 на этом компьютере: слушающий сокет со свободным номером (по одному за раз)."""

    def __init__(self) -> None:
        self.made: list[socket.socket] = []
        self.number = 0

    def open_port(self) -> socket.socket:
        """Как direct_page.open_port: новый слушающий сокет."""
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, 0))
        sock.listen(64)
        self.made.append(sock)
        self.number = sock.getsockname()[1]
        return sock

    def is_closed(self) -> bool:
        """Никто не слушает на последнем открытом порту."""
        if not self.number:
            return True
        try:
            socket.create_connection((HOST, self.number), timeout=2).close()
        except OSError:
            return True
        return False


class Reply:
    """Ответ страницы: статус, заголовки (в нижнем регистре), тело."""

    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status, self.headers, self.body = status, headers, body

    @property
    def text(self) -> str:
        """Тело как текст."""
        return self.body.decode("utf-8", "replace")


def tls_client() -> ssl.SSLContext:
    """Клиент без проверки сертификата: проверяем сервер, а не доверие."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def fetch(port: int, method: str, target: str, form: dict[str, str] | None = None) -> Reply:
    """Один запрос к странице агента (редиректы не идут)."""
    conn = http.client.HTTPSConnection(HOST, port, timeout=HTTP_TIMEOUT_S, context=tls_client())
    try:
        headers: dict[str, str] = {}
        body = None
        if form is not None:
            body = urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, target, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        return Reply(resp.status, {k.lower(): v for k, v in resp.getheaders()}, data)
    finally:
        conn.close()


class LogCatcher(logging.Handler):
    """Собирает тексты всех записей журнала, вместе с трассировками."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.texts: list[str] = []
        self._fmt = logging.Formatter()

    def emit(self, record: logging.LogRecord) -> None:
        """Запоминает готовое сообщение и трассировку."""
        self.texts.append(self._fmt.format(record))


class FakeBackend:
    """Прежний бэкенд: путь «через своё приложение» к нему не обращается."""

    name = "codex"

    def __getattr__(self, item: str) -> Any:
        raise AssertionError(f"прежний бэкенд не должен вызываться: {item}")


class FlowPipe:
    """Вывод моста: строки JSON попадают в очередь."""

    def __init__(self) -> None:
        self.lines: queue.Queue[dict[str, Any]] = queue.Queue()
        self.raw: list[str] = []

    def write(self, text: str) -> int:
        """Разбирает строки."""
        for line in text.splitlines():
            self.raw.append(line)
            self.lines.put(json.loads(line))
        return len(text)

    def flush(self) -> None:
        """Ничего."""


def link_args(**kw: Any) -> argparse.Namespace:
    """Аргументы link."""
    base: dict[str, Any] = {"name": NAME, "url": None, "chat_id": CHAT, "no_watch": False,
                            "account": False, "command": "link"}
    base.update(kw)
    return argparse.Namespace(**base)


class ClassCa:
    """Разделяемый на класс сертификат страницы (openssl - самая медленная часть)."""

    tmp: Path
    cert: SelfCert


class FlowCase(unittest.TestCase):
    """Каталоги, учебная Meta, порт, сертификат, перехват журналов и вывода."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.class_tmp = Path(tempfile.mkdtemp(prefix="daf-class-"))
        cls.page_cert = make_cert(cls.class_tmp)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.class_tmp, True)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="daf-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lab = self.tmp / "lab"
        self.ws = self.lab / "agent"
        self.ws.mkdir(parents=True)
        self.app_id = "".join(secrets.choice("0123456789") for _ in range(15))
        self.app_secret = secrets.token_hex(HEX_BYTES)       # 32 знака: подходит под шаблон
        self.wrong_secret = secrets.token_hex(HEX_BYTES)
        self.meta = FakeMeta(self.tmp / "meta", self.app_id, self.app_secret)
        self.addCleanup(self.meta.stop)
        self.transport = self.meta.transport()
        self.port = Port()
        self.addCleanup(lambda: [s.close() for s in self.port.made])
        self.helper = self.tmp / "helper"
        self.helper.write_text("x")
        self.threads: list[threading.Thread] = []
        self.thread_errors: list[BaseException] = []
        self.cert_calls: list[bool] = []
        self.outputs: list[str] = []      # всё, что видел бы человек или агент
        env = {"AGENT_WORKSPACE": str(self.ws), "AGENT_ID": "agent",
               "CLAUDE_LAB": str(self.lab)}
        patcher = mock.patch.dict("os.environ", env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.out_buf, self.err_buf = io.StringIO(), io.StringIO()
        for name, buf in (("stdout", self.out_buf), ("stderr", self.err_buf)):
            p = mock.patch.object(sys, name, buf)
            p.start()
            self.addCleanup(p.stop)
        self.catcher = LogCatcher()
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(self.catcher)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, old_level)
        self.addCleanup(root.removeHandler, self.catcher)
        patch_pause = mock.patch.object(dc, "TOOLS_RETRY_PAUSE_S", 0.0)
        patch_pause.start()
        self.addCleanup(patch_pause.stop)
        self.ctx = self.make_ctx()

    # --- сборка ---------------------------------------------------------------------------
    def make_ctx(self, **kw: Any) -> dc.Ctx:
        """Окружение: настоящие модули, настоящий apps.json, подменён только внешний мир."""
        opts: dict[str, Any] = {
            "workspace": self.ws, "lab": self.lab, "agent_id": "agent",
            "env": {dc.ENV_BRIDGE: "1"}, "helper": self.helper, "catalog": [],
            "transport": self.transport, "spawner": self.thread_spawner,
            "ready_wait_s": 20.0, "tools_budget_s": 20.0, "host_finder": lambda: HOST,
            "right_runner": lambda *a, **k: SimpleNamespace(returncode=0), "euid": lambda: 1000,
            "terminate": lambda pid: None}
        opts.update(kw)
        return dc.Ctx(**opts)

    def deps(self) -> dc.Deps:
        """Настоящая страница и порт-сокет; сертификат самоподписанный; сигналов нет."""
        def cert(listener: Any, tls_dir: Path, require_hostname: bool = False) -> SelfCert:
            self.cert_calls.append(require_hostname)
            return self.page_cert
        return dc.Deps(self.port.open_port, cert, direct_page.serve_once,
                       lambda seconds: None, lambda: None, "codex", None)

    def thread_spawner(self, ctx: dc.Ctx, key: str, chat: str, write_fd: int,
                       log: Path) -> Any:
        """Сторож в потоке вместо отдельного процесса; pipe настоящий."""
        def run() -> None:
            try:
                dc.run_child(ctx, self.deps(), key, chat, write_fd)
            except BaseException as error:  # noqa: BLE001
                self.thread_errors.append(error)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)
        return SimpleNamespace(kill_group=lambda: None)

    def join_threads(self) -> None:
        """Ждёт конца всех сторожей."""
        for thread in self.threads:
            thread.join(JOIN_S)
            self.assertFalse(thread.is_alive(), "сторож не завершился")
        self.assertEqual(self.thread_errors, [])

    # --- действия ------------------------------------------------------------------------
    def link(self, **kw: Any) -> dict[str, Any]:
        """Один вызов link (настоящий direct_connect)."""
        out = dc.link(link_args(**kw), FakeBackend(), cs.legacy_link, self.ctx)
        self.outputs.append(json.dumps(out, ensure_ascii=False))
        return out

    def command(self, command: str, **kw: Any) -> dict[str, Any]:
        """disconnect / direct-status."""
        kw.setdefault("app", False)
        args = argparse.Namespace(command=command, name=NAME, chat_id=CHAT, **kw)
        out = dc.run_command(args, self.ctx)
        self.outputs.append(json.dumps(out, ensure_ascii=False))
        return out

    def page(self, method: str, target: str, form: dict[str, str] | None = None) -> Reply:
        """Запрос к странице агента; всё, что она ответила, идёт в проверку утечек."""
        reply = fetch(self.port.number, method, target, form)
        self.outputs.append(f"{reply.status} {reply.headers} {reply.text}")
        return reply

    def app_store(self) -> Any:
        """Хранилище приложения (настоящее)."""
        return direct_apps.AppStore(self.ws)

    def store(self) -> direct_store.Store:
        """Хранилище подключений (настоящее)."""
        return direct_store.Store(self.ws, self.lab, self.transport)

    def form_path(self, out: dict[str, Any]) -> str:
        """Путь формы из ответа link (порт 443 в адресе, а у нас свой номер)."""
        parts = urlsplit(out["url"])
        self.assertEqual((parts.scheme, parts.hostname, parts.port), ("https", HOST, None))
        self.assertTrue(parts.path.startswith("/connect/app/"))
        return parts.path

    def start_form(self) -> tuple[dict[str, Any], str]:
        """Шаги сделаны: link и link --app-ready; возвращает (ответ, путь формы)."""
        setup = self.link()
        self.assertEqual(setup["status"], "app_setup")
        out = self.link(app_ready=True)
        self.assertEqual(out["status"], "pending", out)
        return out, self.form_path(out)

    def enter_creds(self, path: str, secret: str | None = None) -> str:
        """Человек вводит id и секрет; возвращает адрес «Разрешить» из 303."""
        reply = self.page("POST", path, {"client_id": self.app_id,
                                         "client_secret": secret or self.app_secret})
        self.assertEqual(reply.status, 303, reply.text)
        return reply.headers["location"]

    def callback(self, params: dict[str, str]) -> Reply:
        """Возврат человека на адрес агента."""
        return self.page("GET", "/connect/callback?" + urlencode(params))

    def full_connect(self) -> dict[str, Any]:
        """Весь путь до итога «подключено»; возвращает ответ link."""
        out, path = self.start_form()
        location = self.enter_creds(path)
        self.callback(self.meta.human_allows(location))
        self.join_threads()
        conn = self.store().get(KEY)
        self.assertIsNotNone(conn)
        self.assertEqual(conn.state, "active")
        return out

    def inbox(self) -> list[dict[str, Any]]:
        """Сообщения итога агенту (харнес codex кладёт их файлами)."""
        folder = self.ws / cs.INBOX_SUBDIR
        if not folder.is_dir():
            return []
        return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))]

    def secrets_everywhere(self) -> list[str]:
        """Все учебные секреты: Meta выдала, человек ввёл, плюс неверные вводы."""
        return [*self.meta.issued, self.app_secret, self.wrong_secret, BAD_SECRET, BAD_ID]

    def scan_leaks(self) -> None:
        """Секреты не встречаются в ответах, журнале, stdout/stderr и лишних файлах."""
        allowed = {self.ws / "secrets" / "connect-apps" / f"{KEY}.json",
                   self.ws / "secrets" / "connect-direct" / f"{KEY}.json"}
        blobs = [(f"вывод {i}", text) for i, text in enumerate(self.outputs)]
        blobs += [("журнал", "\n".join(self.catcher.texts)),
                  ("stdout", self.out_buf.getvalue()), ("stderr", self.err_buf.getvalue())]
        for base in (self.ws, self.lab):
            for path in base.rglob("*"):
                if path.is_file() and path not in allowed:
                    blobs.append((str(path), path.read_text(errors="replace")))
        # Адрес «Разрешить» несёт client_id (не секрет): его ищем только среди секретов Meta.
        needles = [s for s in self.secrets_everywhere() if s != BAD_ID] + [self.app_secret]
        self.assertTrue(needles)
        for name, text in blobs:
            for secret in needles:
                self.assertNotIn(secret, text, f"секрет найден: {name}")
        for name, text in blobs[:len(self.outputs)]:
            self.assertNotIn(BAD_ID, text, f"эхо неверного ввода: {name}")


def mode_of(path: Path) -> int:
    """Права файла."""
    return path.stat().st_mode & 0o777


# --- сценарии -----------------------------------------------------------------------------
class SetupAndFormTests(FlowCase):
    def test_1_no_app_gives_setup_without_open_port(self) -> None:
        out = self.link()
        self.assertEqual((out["status"], out["path"], out["watching"], out["url"]),
                         ("app_setup", "app", False, None))
        self.assertEqual(out["redirect_uri"], REDIRECT)
        self.assertTrue(any(REDIRECT in step for step in out["steps"]))
        blob = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("{redirect_uri}", blob)
        self.assertEqual(self.port.made, [])          # порт не открыт
        self.assertEqual(self.threads, [])            # сторож не запущен
        rec = self.app_store().get(KEY)
        self.assertEqual((rec.redirect_uri, rec.ready), (REDIRECT, False))
        # Повтор без «готово» не меняет ни адрес, ни состояние.
        again = self.link()
        self.assertEqual((again["status"], again["redirect_uri"]), ("app_setup", REDIRECT))
        self.assertEqual(self.port.made, [])

    def test_2_form_get_post_and_burn(self) -> None:
        out, path = self.start_form()
        self.assertEqual((out["path"], out["watching"]), ("app", True))
        self.assertRegex(path, r"^/connect/app/[A-Za-z0-9_-]{22,}$")   # >= 128 бит
        self.assertEqual(self.cert_calls, [False])    # адрес - IP: имени не требуем
        # GET формы.
        page = self.page("GET", path)
        self.assertEqual(page.status, 200)
        csp = page.headers["content-security-policy"]
        self.assertIn("form-action 'self' https://www.instagram.com", csp)
        for host in IG_HOSTS:
            self.assertIn(f"https://{host}", csp)
        self.assertIn("default-src 'none'", csp)
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertEqual(page.headers["referrer-policy"], "no-referrer")
        self.assertEqual(page.headers["x-frame-options"], "DENY")
        for label in ("Instagram App ID", "Instagram app secret", REDIRECT):
            self.assertIn(label, page.text)
        self.assertNotIn("<script", page.text.lower())
        # Чужой путь - 404.
        self.assertEqual(self.page("GET", path + "x").status, 404)
        self.assertEqual(self.page("GET", "/connect/app/" + "A" * 32).status, 404)
        # Неверный вид: форма с ошибкой, без эха и без сохранения.
        bad = self.page("POST", path, {"client_id": BAD_ID, "client_secret": BAD_SECRET})
        self.assertEqual(bad.status, 200)
        self.assertIn("Значения не подошли", bad.text)
        self.assertNotIn(BAD_ID, bad.text)
        self.assertNotIn(BAD_SECRET, bad.text)
        self.assertFalse(self.app_store().get(KEY).ready)
        # Верный ввод: 303 на Instagram, секрет сохранён.
        location = self.enter_creds(path)
        parts = urlsplit(location)
        query = parse_qs(parts.query)
        self.assertEqual((parts.scheme, parts.hostname, parts.path),
                         ("https", "www.instagram.com", "/oauth/authorize"))
        self.assertEqual(query["client_id"], [self.app_id])
        self.assertEqual(query["redirect_uri"], [REDIRECT])
        self.assertEqual(query["scope"], ["instagram_business_basic"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertGreaterEqual(len(query["state"][0]), 22)
        self.assertNotIn(self.app_secret, location)
        rec = self.app_store().get(KEY)
        self.assertTrue(rec.ready)
        self.assertEqual((rec.client_id, rec.client_secret), (self.app_id, self.app_secret))
        # Повторный GET и POST формы - 404.
        self.assertEqual(self.page("GET", path).status, 404)
        # POST на сгоревший путь: сервер отвечает 404, но закрывает соединение, не дочитав тело
        # запроса; клиент иногда получает сброс вместо ответа (известный недочёт direct_page,
        # см. отчёт). Любой из двух исходов значит «отказано»; 200 и 303 - нет.
        try:
            status = self.page("POST", path, {"client_id": self.app_id,
                                              "client_secret": self.app_secret}).status
        except (http.client.RemoteDisconnected, ConnectionError):
            status = 404
        self.assertEqual(status, 404)
        # Завершаем ожидание, чтобы сторож не висел до срока.
        self.callback({"error": "access_denied", "state": query["state"][0]})
        self.join_threads()
        self.assertTrue(self.port.is_closed())
        self.scan_leaks()


class ConnectTests(FlowCase):
    def test_3_callback_exchange_profile_and_files(self) -> None:
        self.full_connect()
        # Обмен: секрет приложения пришёл в теле POST именно к api.instagram.com.
        self.assertEqual(self.meta.exchange_secrets, [self.app_secret])
        exchange = [r for r in self.meta.requests if r["method"] == "POST"]
        self.assertEqual([(r["host"], r["path"]) for r in exchange],
                         [("api.instagram.com", "/oauth/access_token")])
        self.assertIn(self.app_secret, exchange[0]["body"])
        self.assertEqual(self.meta.count("GET", "/access_token"), 1)
        profile = [r for r in self.meta.requests if r["path"].endswith("/me")]
        self.assertEqual(len(profile), 1)               # одна проверка ключа
        self.assertTrue(self.port.is_closed())
        self.assertEqual(cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY).state.exists(), False)
        conn = self.store().get(KEY)
        self.assertEqual((conn.kind, conn.flavor, conn.state, conn.shared),
                         ("app", "meta_instagram", "active", False))
        self.assertEqual((conn.client_id, conn.client_secret), (self.app_id, self.app_secret))
        self.assertIsNone(conn.refresh_token)
        self.assertGreater(conn.expires_at - time.time(), 59 * DAY)
        self.assertEqual([t["name"] for t in self.store().load_tools(KEY)],
                         ["profile", "recent_media"])
        conn_file = self.ws / "secrets" / "connect-direct" / f"{KEY}.json"
        app_file = self.ws / "secrets" / "connect-apps" / f"{KEY}.json"
        self.assertEqual(mode_of(conn_file), FILE_MODE)
        self.assertEqual(mode_of(app_file), FILE_MODE)
        self.assertEqual(mode_of(app_file.parent), 0o700)
        self.assertEqual(json.loads(app_file.read_text())["client_secret"], self.app_secret)
        self.assertFalse((self.lab / "shared" / "secrets" / "connect-direct"
                          / f"{KEY}.json").exists())     # общим не бывает
        item = self.inbox()[0]
        self.outputs.append(json.dumps(item, ensure_ascii=False))
        self.assertIn("is now connected", item["text"])
        self.assertIn(f"{KEY}__", item["text"])
        # Следующий link - уже «подключено».
        again = self.link()
        self.assertEqual((again["status"], again["path"]), ("connected", "app"))
        status = self.command("direct-status")
        self.assertEqual(status["apps"], [{"key": KEY, "ready": True}])
        self.assertEqual([c["kind"] for c in status["connections"]], ["app"])
        self.scan_leaks()

    def test_6_reconnect_with_saved_app_goes_straight_to_allow(self) -> None:
        self.full_connect()
        removed = self.command("disconnect")
        self.assertEqual(removed["status"], "disconnected")
        self.assertIsNone(self.store().get(KEY))
        self.assertTrue(self.app_store().get(KEY).ready)
        out = self.link()                       # без --app-ready и без формы
        self.assertEqual((out["status"], out["path"], out["watching"]), ("pending", "app", True))
        parts = urlsplit(out["url"])
        self.assertEqual((parts.hostname, parts.path), ("www.instagram.com", "/oauth/authorize"))
        query = parse_qs(parts.query)
        self.assertEqual((query["client_id"], query["redirect_uri"]),
                         ([self.app_id], [REDIRECT]))
        self.assertNotIn(self.app_secret, out["url"])
        # Страницы ввода нет: любой путь формы - 404.
        self.assertEqual(self.page("GET", "/connect/app/" + "B" * 32).status, 404)
        self.callback(self.meta.human_allows(out["url"]))
        self.join_threads()
        self.assertEqual(self.store().get(KEY).state, "active")
        self.assertEqual(len(self.meta.exchange_secrets), 2)
        self.scan_leaks()

    def test_7_exchange_rejected_resets_app_to_setup(self) -> None:
        out, path = self.start_form()
        location = self.enter_creds(path, secret=self.wrong_secret)   # вид верный, секрет не тот
        self.assertTrue(self.app_store().get(KEY).ready)
        reply = self.callback(self.meta.human_allows(location))
        self.join_threads()
        self.assertNotEqual(reply.status, 500)
        self.assertEqual(self.meta.exchange_secrets, [self.wrong_secret])
        self.assertIsNone(self.store().get(KEY))
        self.assertEqual(self.meta.count("GET", "/access_token"), 0)
        rec = self.app_store().get(KEY)
        self.assertEqual((rec.ready, rec.redirect_uri, rec.client_id, rec.client_secret),
                         (False, REDIRECT, "", ""))
        items = self.inbox()
        self.assertEqual(len(items), 1)
        self.outputs.append(json.dumps(items, ensure_ascii=False))
        self.assertNotIn("is now connected", items[0]["text"])
        self.assertTrue(self.port.is_closed())
        # Дальше - снова шаги с тем же адресом возврата.
        again = self.link()
        self.assertEqual((again["status"], again["redirect_uri"]), ("app_setup", REDIRECT))
        self.assertEqual(len(self.port.made), 1)
        self.scan_leaks()

    def test_8_disconnect_keeps_app_and_app_flag_forgets_it(self) -> None:
        self.full_connect()
        conn_file = self.ws / "secrets" / "connect-direct" / f"{KEY}.json"
        app_file = self.ws / "secrets" / "connect-apps" / f"{KEY}.json"
        out = self.command("disconnect")
        self.assertEqual((out["status"], out["revoked"], out["scope"]),
                         ("disconnected", False, "own"))
        self.assertIn("Instagram", out["note"])
        self.assertFalse(conn_file.exists())
        self.assertTrue(app_file.exists())
        self.assertTrue(self.app_store().get(KEY).ready)
        self.assertNotIn("app_forgotten", out)
        # Подключаемся снова (приложение сохранено) и отключаем вместе с приложением.
        self.reconnect_with_saved_app()
        self.assertTrue(conn_file.exists())
        gone = self.command("disconnect", app=True)
        self.assertEqual((gone["status"], gone["revoked"], gone["app_forgotten"]),
                         ("disconnected", False, True))
        self.assertFalse(conn_file.exists())
        self.assertFalse(app_file.exists())
        self.assertIsNone(self.app_store().get(KEY))
        # Приложения нет: следующий link снова с шагов.
        self.assertEqual(self.link()["status"], "app_setup")
        self.scan_leaks()

    def reconnect_with_saved_app(self) -> None:
        """link без формы, «Разрешить», возврат, итог."""
        out = self.link()
        self.assertEqual(out["status"], "pending")
        self.callback(self.meta.human_allows(out["url"]))
        self.join_threads()
        self.assertEqual(self.store().get(KEY).state, "active")


class BridgeAndRefreshTests(FlowCase):
    def make_bridge(self) -> tuple[direct_bridge.Bridge, FlowPipe]:
        """Настоящий мост на настоящем хранилище; вывод - в очередь."""
        pipe = FlowPipe()
        bridge = direct_bridge.Bridge(self.store(), self.transport, pipe, poll_s=0.1)
        self.addCleanup(bridge.close)
        return bridge, pipe

    def rpc(self, bridge: direct_bridge.Bridge, pipe: FlowPipe, method: str,
            params: dict[str, Any] | None = None, rid: int = 1) -> dict[str, Any]:
        """Один запрос к мосту и его ответ."""
        bridge.handle({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        msg = pipe.lines.get(timeout=JOIN_S)
        self.outputs.append(json.dumps(msg, ensure_ascii=False))
        self.assertEqual(msg["id"], rid)
        return msg

    def age_key(self, key_age_s: float, left_s: float) -> direct_store.Connection:
        """Сдвигает время: ключ создан давно, до конца срока осталось ``left_s``."""
        store = self.store()
        conn = store.get(KEY)
        aged = replace(conn, created_at=time.time() - key_age_s, expires_at=time.time() + left_s)
        store.save(aged)
        return aged

    def test_4_bridge_lists_and_calls_with_retry_after_401(self) -> None:
        self.full_connect()
        bridge, pipe = self.make_bridge()
        listing = self.rpc(bridge, pipe, "tools/list")
        names = sorted(t["name"] for t in listing["result"]["tools"])
        self.assertEqual(names, [f"{KEY}__profile", f"{KEY}__recent_media"])
        before = self.meta.count("GET", "/v23.0/me")
        reply = self.rpc(bridge, pipe, "tools/call", {"name": f"{KEY}__profile",
                                                      "arguments": {}}, rid=2)
        result = reply["result"]
        self.assertNotIn("isError", result)
        data = json.loads(result["content"][0]["text"])
        self.assertEqual(data["username"], "demo_account")
        self.assertNotIn("private_extra", data)         # только белый список
        me = [r for r in self.meta.requests if r["path"].endswith("/me")][before:]
        self.assertEqual(len(me), 1)
        self.assertEqual((me[0]["method"], me[0]["host"], me[0]["path"]),
                         ("GET", "graph.instagram.com", "/v23.0/me"))
        token = self.store().get(KEY).access_token
        self.assertEqual(parse_qs(me[0]["query"])["access_token"], [token])
        self.assertEqual(me[0]["body"], "")
        media = self.rpc(bridge, pipe, "tools/call", {"name": f"{KEY}__recent_media",
                                                      "arguments": {"limit": 2}}, rid=3)
        self.assertEqual(len(json.loads(media["result"]["content"][0]["text"])["items"]), 2)
        # 401 на первом запросе: ровно одно продление и ровно один повтор с новым ключом.
        self.meta.me_401_once = True
        refreshes = self.meta.count("GET", "/refresh_access_token")
        before = self.meta.count("GET", "/v23.0/me")
        retry = self.rpc(bridge, pipe, "tools/call", {"name": f"{KEY}__profile",
                                                      "arguments": {}}, rid=4)
        self.assertNotIn("isError", retry["result"])
        self.assertEqual(self.meta.count("GET", "/refresh_access_token"), refreshes + 1)
        self.assertEqual(self.meta.count("GET", "/v23.0/me"), before + 2)
        me = [r for r in self.meta.requests if r["path"].endswith("/me")][before:]
        first, second = (parse_qs(r["query"])["access_token"][0] for r in me)
        self.assertNotEqual(first, second)
        self.assertEqual(second, self.store().get(KEY).access_token)
        # Постоянный отказ: повтор один, не больше (цикла нет).
        before = self.meta.count("GET", "/v23.0/me")
        with self.meta.lock:
            self.meta.valid.clear()
        self.meta.refresh_mode = "reject"
        dead = self.rpc(bridge, pipe, "tools/call", {"name": f"{KEY}__profile",
                                                     "arguments": {}}, rid=5)
        self.assertTrue(dead["result"]["isError"])
        self.assertLessEqual(self.meta.count("GET", "/v23.0/me") - before, 2)
        self.scan_leaks()

    def test_5_refresh_exactly_once_under_parallel_calls(self) -> None:
        self.full_connect()
        old = self.age_key(2 * DAY, 3 * DAY).access_token
        self.meta.refresh_delay = 0.4                  # расширяет окно гонки
        workers, results, errors = 8, [], []
        gate = threading.Barrier(workers)

        def work() -> None:
            try:
                store = self.store()                   # у каждого «процесса» свой объект
                gate.wait(JOIN_S)
                results.append(store.access_token(KEY))
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        pool = [threading.Thread(target=work) for _ in range(workers)]
        for thread in pool:
            thread.start()
        for thread in pool:
            thread.join(JOIN_S)
        self.assertEqual(errors, [])
        self.assertEqual(self.meta.count("GET", "/refresh_access_token"), 1)
        self.assertEqual(len(set(results)), 1)
        self.assertNotEqual(results[0], old)
        conn = self.store().get(KEY)
        self.assertEqual((conn.access_token, conn.state), (results[0], "active"))
        self.assertGreater(conn.expires_at - time.time(), 59 * DAY)
        self.assertLess(time.time() - conn.created_at, 60)          # сутки считаются заново
        refresh = [r for r in self.meta.requests if r["path"] == "/refresh_access_token"][0]
        self.assertEqual(refresh["host"], "graph.instagram.com")
        self.assertEqual(parse_qs(refresh["query"])["grant_type"], ["ig_refresh_token"])
        # Свежий ключ (меньше суток) и далёкий срок: сети больше нет.
        self.assertEqual(self.store().access_token(KEY), results[0])
        self.assertEqual(self.meta.count("GET", "/refresh_access_token"), 1)
        self.scan_leaks()

    def test_5b_no_refresh_when_fresh_or_far_from_expiry(self) -> None:
        self.full_connect()
        token = self.store().get(KEY).access_token
        self.age_key(2 * DAY, 30 * DAY)                # срок далеко
        self.assertEqual(self.store().access_token(KEY), token)
        self.age_key(3600, 3 * DAY)                    # срок близко, но ключу нет суток
        self.assertEqual(self.store().access_token(KEY), token)
        self.assertEqual(self.meta.count("GET", "/refresh_access_token"), 0)

    def test_5c_refresh_rejected_marks_expired(self) -> None:
        self.full_connect()
        self.age_key(2 * DAY, 3 * DAY)
        self.meta.refresh_mode = "reject"
        with self.assertRaises(direct_store.Expired):
            self.store().access_token(KEY)
        self.assertEqual(self.store().get(KEY).state, "expired")
        self.assertEqual(self.store().get(KEY).access_token, "")
        self.assertEqual(self.meta.count("GET", "/refresh_access_token"), 1)
        with self.assertRaises(direct_store.Expired):            # повтор без сети
            self.store().access_token(KEY)
        self.assertEqual(self.meta.count("GET", "/refresh_access_token"), 1)
        # Мост говорит человеку про вход, а не падает.
        bridge, pipe = self.make_bridge()
        out = self.rpc(bridge, pipe, "tools/call", {"name": f"{KEY}__profile",
                                                    "arguments": {}}, rid=9)
        self.assertTrue(out["result"]["isError"])
        self.assertEqual(self.command("direct-status")["connections"][0]["state"], "expired")
        self.scan_leaks()

    def test_5d_refresh_network_failure_keeps_live_key(self) -> None:
        self.full_connect()
        aged = self.age_key(2 * DAY, 3 * DAY)
        broken = kit.make_transport(1, self.meta.ca.cert)       # порт, где никто не слушает
        store = direct_store.Store(self.ws, self.lab, broken)
        self.assertEqual(store.access_token(KEY), aged.access_token)   # ключ ещё живой
        self.assertEqual(self.store().get(KEY).state, "active")


if __name__ == "__main__":
    unittest.main()
