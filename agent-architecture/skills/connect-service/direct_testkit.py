#!/usr/bin/env python3
"""Учебный OAuth + MCP сервер на 127.0.0.1 с https и собственным CA (для тестов и полного прохода).

Импортируется тестами (``TestService``) и запускается как программа:

    python3 direct_testkit.py [--dir <каталог>]

Программа печатает JSON с портом, путём к CA и записью каталога, затем работает до SIGTERM.
CA и сертификат делает команда ``openssl``. Все секреты (коды, ключи) случайные, создаются на
лету и собираются в ``TestService.issued`` - тесты ищут их в выводах и журналах.

Что умеет сервер: метаданные RFC 8414, регистрация RFC 7591 (способ выбирается опцией),
authorize (метод ``approve``), token (authorization_code и refresh_token, ротация, задержка,
счётчики), revoke, MCP streamable HTTP (``/mcp``): сессии, JSON и SSE, запросы сервера внутри
SSE, 401 при чужом ключе, 404 при потерянной сессии.
"""

from __future__ import annotations

import argparse
import atexit
import base64
import hashlib
import json
import secrets
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
import direct_http  # noqa: E402

HOST = "mcp.test"
CERT_DAYS = "2"
SESSION_WAIT_S = 5.0
LATEST_PROTOCOL = "2025-06-18"
TOOLS: list[dict[str, Any]] = [
    {"name": "echo", "description": "Echo text", "title": "Echo",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
     "outputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
    {"name": "write.item/1", "description": "Mutating call with odd name",
     "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
    {"name": "slow", "description": "Sleeps", "inputSchema": {"type": "object"}},
    {"name": "ask_client", "description": "Server asks client inside SSE",
     "inputSchema": {"type": "object"}},
]


def run_openssl(*args: str) -> None:
    """Запускает openssl, при сбое - исключение без вывода ключей."""
    subprocess.run(["openssl", *args], check=True, capture_output=True)


class Ca:
    """Собственный центр сертификации: файлы лежат в каталоге ``directory``."""

    def __init__(self, directory: Path, name: str = "ca") -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cert = self.dir / f"{name}.pem"
        self.key = self.dir / f"{name}.key"
        run_openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-subj", f"/CN=Test CA {name}", "-days", CERT_DAYS,
                    "-addext", "basicConstraints=critical,CA:TRUE",
                    "-addext", "keyUsage=critical,keyCertSign",
                    "-keyout", str(self.key), "-out", str(self.cert))

    def issue(self, names: list[str], prefix: str = "srv") -> tuple[Path, Path]:
        """Сертификат сервера для имён (DNS) и 127.0.0.1; возвращает (cert, key)."""
        key, csr, cert = (self.dir / f"{prefix}.{ext}" for ext in ("key", "csr", "pem"))
        ext = self.dir / f"{prefix}.ext"
        sans = [f"DNS:{n}" for n in names] + ["IP:127.0.0.1"]
        ext.write_text("subjectAltName=" + ",".join(sans) + "\nextendedKeyUsage=serverAuth\n")
        run_openssl("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-subj", f"/CN={names[0]}", "-keyout", str(key), "-out", str(csr))
        run_openssl("x509", "-req", "-in", str(csr), "-CA", str(self.cert), "-CAkey",
                    str(self.key), "-CAcreateserial", "-days", CERT_DAYS, "-extfile", str(ext),
                    "-out", str(cert))
        return cert, key


_SHARED: dict[str, tuple[Ca, Path, Path]] = {}
_SHARED_DIR: list[str] = []


def shared_ca(host: str) -> tuple[Ca, Path, Path]:
    """Один CA и сертификат на процесс и имя (openssl - самая медленная часть тестов)."""
    if host not in _SHARED:
        if not _SHARED_DIR:
            _SHARED_DIR.append(tempfile.mkdtemp(prefix="direct-testkit-ca-"))
            atexit.register(shutil.rmtree, _SHARED_DIR[0], True)
        folder = Path(_SHARED_DIR[0]) / host
        ca = Ca(folder)
        cert, key = ca.issue([host])
        _SHARED[host] = (ca, cert, key)
    return _SHARED[host]


def make_transport(port: int, ca_cert: Path | str) -> direct_http.Transport:
    """Транспорт для учебного сервера: любое имя -> 127.0.0.1:port, доверяет данному CA."""
    ctx = ssl.create_default_context(cafile=str(ca_cert))
    return direct_http.Transport(resolver=lambda _h, _p: ["127.0.0.1"], ssl_context=ctx,
                                 port=port, allow_private=True)


def pkce_challenge(verifier: str) -> str:
    """S256-образ verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class QuietServer(ThreadingHTTPServer):
    """Сервер без трассировок в stderr при обрывах (они в тестах намеренные)."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Тишина."""


class TestService:
    """Учебный сервис: сервер авторизации и MCP в одном процессе (потоки).

    Attributes (опции, меняются до или во время работы):
        register_method: способ клиента, который сервер вернёт при регистрации.
        token_lifetime: expires_in в ответах (None - поле отсутствует).
        rotate: выдавать новый refresh token при каждом обновлении.
        refresh_delay: пауза внутри обновления (расширяет окно гонки).
        reject_refresh: на обновление отвечать invalid_grant.
        refresh_status: если задан - обновление отвечает этим HTTP-статусом (например, 503).
        iss_supported / send_iss: объявлять и отдавать ``iss`` в возврате.
        meta_patch: словарь, накладываемый на метаданные (для тестов подделки).
        sse: отвечать на MCP-запросы потоком SSE.
        drop_redirect: регистрация «забывает» вернуть наш redirect_uri.
        initialized_status: если задан - на notifications/initialized сервис отвечает этим
            статусом (например, 404: сессия потеряна между двумя запросами).
        silent_calls: инструменты, на которые сервис открывает поток SSE и замолкает
            на ``silent_seconds``.
        revoke_status: статус отзыва по подсказке типа ключа (``refresh_token``/``access_token``).
        secret_expires_at: client_secret_expires_at в ответе регистрации (None - поля нет).
    """

    __test__ = False  # не тест для pytest

    def __init__(self, directory: Path, host: str = HOST, issuer_path: str = "",
                 fresh_ca: bool = False) -> None:
        self.host = host
        self.dir = Path(directory)
        if fresh_ca:
            self.ca = Ca(self.dir)
            self.cert, self.key = self.ca.issue([host])
        else:
            self.ca, self.cert, self.key = shared_ca(host)
        self.issuer = f"https://{host}{issuer_path}"
        # Ресурс OAuth намеренно не совпадает с адресом MCP (так у Airtable).
        self.resource = f"https://{host}"
        self.address = f"https://{host}/mcp"
        self.register_method = "none"
        self.token_lifetime: float | None = 3600
        self.rotate = False
        self.refresh_delay = 0.0
        self.reject_refresh = False
        self.refresh_status: int | None = None
        self.iss_supported = True
        self.send_iss = True
        self.meta_patch: dict[str, Any] = {}
        self.sse = False
        self.drop_redirect = False
        self.initialized_status: int | None = None
        self.silent_calls: set[str] = set()
        self.silent_seconds = 8.0
        self.revoke_status: dict[str, int] = {}
        self.secret_expires_at: int | None = None
        self.drop_calls: set[str] = set()   # инструменты, на которые сервер рвёт соединение
        self.paths: list[str] = []          # пути GET (метаданные)
        self.last_register_body: dict[str, Any] = {}
        self.lock = threading.Lock()
        self.issued: list[str] = []
        self.clients: dict[str, dict[str, Any]] = {}
        self.codes: dict[str, dict[str, Any]] = {}
        self.refresh_tokens: dict[str, str] = {}   # токен -> client_id
        self.access_tokens: dict[str, float] = {}  # токен -> истекает
        self.sessions: set[str] = set()
        self.token_requests: list[str] = []        # grant_type каждого запроса /token
        self.register_requests = 0
        self.revoked: list[str] = []
        self.mcp_log: list[tuple[str, str]] = []
        self.unauthorized = 0
        self.client_replies: list[dict[str, Any]] = []
        self.cancelled: list[Any] = []
        self.reply_event = threading.Event()
        self.tools = list(TOOLS)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # --- жизненный цикл ------------------------------------------------------------------
    def start(self) -> TestService:
        """Запускает сервер в потоке."""
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(self.cert), str(self.key))
        server = QuietServer(("127.0.0.1", 0), make_handler(self))
        server.daemon_threads = True
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        self._server, self.port = server, server.server_address[1]
        self._thread = threading.Thread(target=server.serve_forever,
                                        kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        """Останавливает сервер."""
        if self._server:
            self._server.shutdown()
            self._server.server_close()

    def __enter__(self) -> TestService:
        """Контекст: старт."""
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        """Контекст: стоп."""
        self.stop()

    # --- помощники для тестов ------------------------------------------------------------
    def transport(self, ca_cert: Path | None = None) -> direct_http.Transport:
        """Транспорт, который ведёт имя сервиса на 127.0.0.1:порт и доверяет нашему CA."""
        return make_transport(self.port, ca_cert or self.ca.cert)

    def entry(self, key: str = "testsvc") -> dict[str, Any]:
        """Запись каталога с блоком direct для этого сервиса."""
        return {"name": "Test Service", "address": self.address, "aliases": [],
                "direct": {"key": key, "issuer": self.issuer, "resource": self.resource,
                           "hosts": [self.host], "scopes": [], "needs_hostname": False}}

    def new_secret(self, prefix: str) -> str:
        """Случайное учебное значение; запоминается для поиска утечек."""
        value = f"{prefix}-{secrets.token_urlsafe(24)}"
        with self.lock:
            self.issued.append(value)
        return value

    def approve(self, authorize_url: str) -> str:
        """Имитирует «Разрешить» у человека: возвращает адрес возврата с кодом."""
        query = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url).query).items()}
        client = self.clients[query["client_id"]]
        assert query["redirect_uri"] in client["redirect_uris"]
        assert query["code_challenge_method"] == "S256"
        code = self.new_secret("code")
        self.codes[code] = {
            "challenge": query["code_challenge"], "client_id": client["client_id"],
            "redirect_uri": query["redirect_uri"], "resource": query.get("resource")}
        back = {"code": code, "state": query["state"]}
        if self.send_iss:
            back["iss"] = self.issuer
        return f"{query['redirect_uri']}?{urlencode(back)}"

    def expire_all_access_tokens(self) -> None:
        """Все выданные ключи доступа разом перестают действовать."""
        with self.lock:
            self.access_tokens.clear()

    def metadata(self) -> dict[str, Any]:
        """Метаданные сервера авторизации."""
        base = f"https://{self.host}"
        meta: dict[str, Any] = {
            "issuer": self.issuer, "authorization_endpoint": f"{base}/authorize?v=1",
            "token_endpoint": f"{base}/token", "registration_endpoint": f"{base}/register",
            "revocation_endpoint": f"{base}/revoke", "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
            "authorization_response_iss_parameter_supported": self.iss_supported}
        meta.update(self.meta_patch)
        return meta


def make_handler(svc: TestService) -> type[BaseHTTPRequestHandler]:
    """Класс обработчика, привязанный к ``svc``."""

    class Handler(BaseHTTPRequestHandler):
        """HTTP/1.0: ответ заканчивается закрытием соединения (удобно для SSE)."""

        def log_message(self, *_args: object) -> None:
            """Тишина: журнал не нужен."""

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def _send(self, status: int, obj: Any = None, headers: dict[str, str] | None = None,
                  raw: bytes | None = None) -> None:
            data = raw if raw is not None else (b"" if obj is None else json.dumps(obj).encode())
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            if data:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        # --- GET ---------------------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            svc.paths.append(self.path)
            if self.path == "/redirect":
                self._send(302, None, {"Location": "https://mcp.test/elsewhere"})
            elif self.path.startswith("/big"):
                self._send(200, raw=b"x" * (2 * 1024 * 1024))
            elif self.path.startswith("/drip"):
                self.send_response(200)
                self.end_headers()
                try:
                    for _ in range(50):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(0.2)
                except OSError:
                    pass
            elif self.path.startswith("/.well-known/oauth-authorization-server"):
                self._send(200, svc.metadata())
            else:
                self._send(404, {"error": "not_found"})

        def do_DELETE(self) -> None:  # noqa: N802
            self._send(200, {})

        # --- POST --------------------------------------------------------------------
        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            body = self._body()
            if path == "/register":
                self._register(body)
            elif path == "/token":
                self._token(body)
            elif path == "/revoke":
                form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
                hint = form.get("token_type_hint", "")
                svc.revoked.append(hint)
                self._send(svc.revoke_status.get(hint, 200), {})
            elif path == "/mcp":
                self._mcp(body)
            else:
                self._send(404, {"error": "not_found"})

        def _register(self, body: bytes) -> None:
            data = json.loads(body)
            svc.last_register_body = data
            svc.register_requests += 1
            client_id = svc.new_secret("client")
            reply: dict[str, Any] = {"client_id": client_id, "client_name": data["client_name"],
                                     "redirect_uris": [] if svc.drop_redirect
                                     else data["redirect_uris"]}
            if svc.secret_expires_at is not None:
                reply["client_secret_expires_at"] = svc.secret_expires_at
            record = dict(reply, method=svc.register_method)
            if svc.register_method != "none":
                record["client_secret"] = reply["client_secret"] = svc.new_secret("csec")
                reply["token_endpoint_auth_method"] = svc.register_method
            svc.clients[client_id] = record
            self._send(201, reply)

        def _client_ok(self, form: dict[str, str]) -> dict[str, Any] | None:
            client = svc.clients.get(form.get("client_id", ""))
            if client is None:
                return None
            if client["method"] == "client_secret_post":
                ok = form.get("client_secret") == client["client_secret"]
                return client if ok else None
            if client["method"] == "client_secret_basic":
                got = self.headers.get("Authorization", "")
                want = base64.b64encode(f"{quote(client['client_id'], safe='')}:"
                                        f"{quote(client['client_secret'], safe='')}".encode())
                return client if got == "Basic " + want.decode() else None
            return client

        def _token(self, body: bytes) -> None:
            form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            grant = form.get("grant_type", "")
            svc.token_requests.append(grant)
            client = self._client_ok(form)
            if client is None:
                self._send(401, {"error": "invalid_client", "error_description": "SECRET-BODY"})
                return
            if grant == "refresh_token":
                if svc.refresh_delay:
                    time.sleep(svc.refresh_delay)
                if svc.refresh_status:
                    self._send(svc.refresh_status, {"error": "temporarily_unavailable"})
                    return
                with svc.lock:
                    owner = svc.refresh_tokens.get(form.get("refresh_token", ""))
                    ok = owner == client["client_id"] and not svc.reject_refresh
                    if ok and svc.rotate:
                        del svc.refresh_tokens[form["refresh_token"]]
                if not ok:
                    self._send(400, {"error": "invalid_grant", "error_description": "SECRET-BODY"})
                    return
                self._issue(client, form.get("refresh_token"))
            elif grant == "authorization_code":
                info = svc.codes.pop(form.get("code", ""), None)
                good = (info is not None and info["client_id"] == client["client_id"]
                        and info["redirect_uri"] == form.get("redirect_uri")
                        and info["challenge"] == pkce_challenge(form.get("code_verifier", "x"))
                        and info["resource"] == form.get("resource"))
                if not good:
                    self._send(400, {"error": "invalid_grant"})
                    return
                self._issue(client, None)
            else:
                self._send(400, {"error": "unsupported_grant_type"})

        def _issue(self, client: dict[str, Any], old_refresh: str | None) -> None:
            access = svc.new_secret("at")
            reply: dict[str, Any] = {"access_token": access, "token_type": "Bearer"}
            if svc.token_lifetime is not None:
                reply["expires_in"] = svc.token_lifetime
            lifetime = svc.token_lifetime if svc.token_lifetime is not None else 10**9
            if old_refresh is None or svc.rotate:
                refresh = svc.new_secret("rt")
                with svc.lock:
                    svc.refresh_tokens[refresh] = client["client_id"]
                reply["refresh_token"] = refresh
            with svc.lock:
                svc.access_tokens[access] = time.time() + lifetime
            self._send(200, reply)

        # --- MCP ---------------------------------------------------------------------
        def _mcp(self, body: bytes) -> None:
            token = (self.headers.get("Authorization") or "")[len("Bearer "):]
            with svc.lock:
                valid = svc.access_tokens.get(token, 0) > time.time()
            if not valid:
                svc.unauthorized += 1
                self._send(401, {"error": "unauthorized"},
                           {"WWW-Authenticate": 'Bearer realm="test"'})
                return
            msg = json.loads(body)
            method, rid = msg.get("method"), msg.get("id")
            session = self.headers.get("Mcp-Session-Id")
            if method is None:  # ответ клиента на запрос сервера
                svc.client_replies.append(msg)
                svc.reply_event.set()
                self._send(202)
                return
            name = (msg.get("params") or {}).get("name", "")
            svc.mcp_log.append((method, name))
            if method == "initialize":
                sid = secrets.token_hex(8)
                svc.sessions.add(sid)
                result = {"protocolVersion": LATEST_PROTOCOL, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "testsvc", "version": "1"}}
                self._send(200, {"jsonrpc": "2.0", "id": rid, "result": result},
                           {"Mcp-Session-Id": sid})
                return
            if session not in svc.sessions:
                self._send(404, {"error": "no session"})
                return
            if rid is None:
                if method == "notifications/initialized" and svc.initialized_status:
                    self._send(svc.initialized_status, {"error": "session lost"})
                    return
                if method == "notifications/cancelled":
                    svc.cancelled.append((msg.get("params") or {}).get("requestId"))
                self._send(202)
                return
            if method == "tools/call" and name in svc.drop_calls:
                self.connection.close()  # обрыв без ответа
                return
            if method == "tools/call" and name in svc.silent_calls:
                self._silent(rid)
                return
            if method == "tools/call" and name == "slow":
                time.sleep(float((msg["params"].get("arguments") or {}).get("seconds", 0.3)))
            result = self._result(method, msg)
            if svc.sse or name == "ask_client":
                self._sse(rid, result, ask=name == "ask_client")
            else:
                self._send(200, {"jsonrpc": "2.0", "id": rid, "result": result})

        def _silent(self, rid: Any) -> None:
            """Заголовки и одно событие SSE, затем тишина (сервис завис)."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'event: message\ndata: {"jsonrpc":"2.0","method":'
                             b'"notifications/progress","params":{"progress":1}}\n\n')
            self.wfile.flush()
            time.sleep(svc.silent_seconds)

        def _result(self, method: str, msg: dict[str, Any]) -> dict[str, Any]:
            if method == "tools/list":
                return {"tools": svc.tools}
            if method == "tools/call":
                args = msg["params"].get("arguments") or {}
                return {"content": [{"type": "text", "text": f"ok:{msg['params']['name']}:"
                                     f"{args.get('text', '')}"}]}
            return {}

        def _sse(self, rid: Any, result: dict[str, Any], ask: bool) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def event(obj: dict[str, Any]) -> None:
                self.wfile.write(f"event: message\ndata: {json.dumps(obj)}\n\n".encode())
                self.wfile.flush()

            event({"jsonrpc": "2.0", "method": "notifications/progress",
                   "params": {"progressToken": "p", "progress": 1}})
            if ask:
                svc.reply_event.clear()
                event({"jsonrpc": "2.0", "id": "srv-1", "method": "roots/list"})
                svc.reply_event.wait(SESSION_WAIT_S)
                result = {"content": [{"type": "text", "text": f"replies:"
                                       f"{len(svc.client_replies)}"}]}
            event({"jsonrpc": "2.0", "id": rid, "result": result})

    return Handler


def make_connection(svc: TestService, store: Any, key: str = "testsvc",
                    redirect_uri: str = "https://203.0.113.7/connect/callback",
                    shared: bool = False) -> Any:
    """Полный вход через учебный сервер (метаданные, регистрация, код, обмен) и сохранение."""
    import direct_oauth as oauth
    from urllib.parse import parse_qsl
    transport = svc.transport()
    direct = oauth.load_direct(svc.entry(key))
    meta = oauth.discover(direct, transport)
    reg = oauth.register(direct, meta, redirect_uri, store, transport)
    flow = oauth.new_flow(direct, meta, redirect_uri)
    back = svc.approve(oauth.authorize_url(direct, meta, reg, flow))
    code = oauth.check_callback(parse_qsl(urlsplit(back).query), flow)
    conn = oauth.exchange(direct, meta, reg, flow, code, transport)
    store.save(conn, shared=shared)
    return conn


def main() -> int:
    """Запуск как программы."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", default="")
    args = parser.parse_args()
    directory = Path(args.dir or tempfile.mkdtemp(prefix="direct-testkit-"))
    service = TestService(directory).start()
    print(json.dumps({"port": service.port, "host": service.host, "ca": str(service.ca.cert),
                      "dir": str(directory), "entry": service.entry()}), flush=True)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    stop.wait()
    service.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
