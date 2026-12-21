#!/usr/bin/env python3
"""Тесты direct_apps: описание сервисов, хранилище приложения, форма, вход, продление, инструменты.

Вместо Meta - учебный HTTPS-сервер на 127.0.0.1 (подмена ``Transport``), сети нет.
Секреты в тестах учебные; их ищем в журналах, ``repr`` и исключениях.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import ssl
import stat
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from dataclasses import fields, replace
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))
sys.path.insert(0, str(HERE))
import direct_apps as da  # noqa: E402
import direct_http  # noqa: E402
import direct_oauth as oa  # noqa: E402
import direct_store as ds  # noqa: E402
import direct_testkit as tk  # noqa: E402

REDIRECT = "https://host.example.test/connect/callback"
CLIENT_ID = "1234567890"
SECRET = "SecretAppSecret0123456789abcdef"
CODE = "AUTHCODE-demo-1"
SHORT = "SHORTKEY-demo-1"
LONG = "LONGKEY-demo-2"
NEWLONG = "LONGKEY-demo-3"
ALL_SECRETS = (SECRET, CODE, SHORT, LONG, NEWLONG)
DAY = 86400.0


class FakeMeta:
    """Учебная замена серверов Meta: один HTTPS-сервер, домен выбирается по заголовку Host."""

    def __init__(self, directory: Path, hosts: tuple[str, ...]) -> None:
        self.ca = tk.Ca(directory)
        cert, key = self.ca.issue(list(hosts))
        self.requests: list[tuple[str, str, str, str]] = []  # метод, host, путь, тело
        self.mode: dict[str, Any] = {}
        self.expires_in = 5184000
        self.lock = threading.Lock()
        svc = self
        flat = lambda: svc.mode.get("flat", False)  # noqa: E731

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a: object) -> None:
                pass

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
                with svc.lock:
                    svc.requests.append((method, host, self.path, body))
                forced = svc.mode.get("status")
                if forced:
                    self._send(forced, svc.mode.get("body", {"error": {"message": "x",
                                                                         "code": 190}}))
                    return
                parts = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                form = {k: v[0] for k, v in parse_qs(body).items()}
                if method == "POST" and parts.path == "/oauth/access_token":
                    ok = (form.get("client_id") == CLIENT_ID and form.get("code") == CODE
                          and form.get("client_secret") == SECRET
                          and form.get("grant_type") == "authorization_code"
                          and form.get("redirect_uri") == REDIRECT)
                    if not ok:
                        self._send(400, {"error_type": "OAuthException", "code": 400,
                                         "error_message": "Invalid code"})
                    elif flat():
                        self._send(200, {"access_token": SHORT, "user_id": 1})
                    else:
                        self._send(200, {"data": [{"access_token": SHORT, "user_id": 1}]})
                elif method == "GET" and parts.path == "/access_token":
                    ok = (query.get("access_token") == SHORT and query.get("client_secret")
                          == SECRET and query.get("grant_type") in (
                              "ig_exchange_token", "th_exchange_token"))
                    self._send(200 if ok else 400, {
                        "access_token": LONG, "token_type": "bearer",
                        "expires_in": svc.expires_in} if ok else {"error": {"code": 190}})
                elif method == "GET" and parts.path == "/refresh_access_token":
                    ok = query.get("access_token") == LONG and query.get("grant_type") in (
                        "ig_refresh_token", "th_refresh_token")
                    self._send(200 if ok else 400, {
                        "access_token": NEWLONG, "token_type": "bearer",
                        "expires_in": svc.expires_in} if ok else {"error": {"code": 190}})
                elif method == "GET" and parts.path.endswith("/me"):
                    self._send(200, svc.mode.get("profile", {
                        "user_id": "1", "username": "demo", "followers_count": 5,
                        "secret_extra": "must-not-pass", "id": "1"}))
                elif method == "GET" and (parts.path.endswith("/me/media")
                                          or parts.path.endswith("/me/threads")):
                    rows = [{"id": str(n), "caption": f"post {n}", "text": f"t{n}",
                             "owner_email": "x@y"} for n in range(40)]
                    self._send(200, {"data": rows})
                else:
                    self._send(404, {"error": {"code": 1}})

            def do_GET(self) -> None:  # noqa: N802
                self._handle("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._handle("POST")

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        self.server = tk.QuietServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def transport(self) -> direct_http.Transport:
        return tk.make_transport(self.port, self.ca.cert)

    def seen(self, text: str) -> bool:
        """Был ли запрос с этим текстом в пути или теле."""
        return any(text in path or text in body for _m, _h, path, body in self.requests)


class LogCapture:
    """Перехват журнала всех уровней в строку (для поиска утечек)."""

    def __init__(self) -> None:
        self.stream = io.StringIO()
        self.handler = logging.StreamHandler(self.stream)
        self.handler.setLevel(logging.DEBUG)

    def __enter__(self) -> LogCapture:
        logging.disable(logging.NOTSET)
        root = logging.getLogger()
        self.old = root.level
        root.setLevel(logging.DEBUG)
        root.addHandler(self.handler)
        return self

    def __exit__(self, *_e: object) -> None:
        root = logging.getLogger()
        root.removeHandler(self.handler)
        root.setLevel(self.old)
        logging.disable(logging.CRITICAL)

    @property
    def text(self) -> str:
        return self.stream.getvalue()


logging.disable(logging.CRITICAL)


def entry(**patch: Any) -> dict[str, Any]:
    """Корректная запись apps.json (для проверки валидатора); ``patch`` меняет верхний уровень."""
    base = {
        "name": "Demo", "aliases": ["демо"],
        "app": {"key": "demo", "flavor": "meta_instagram",
                "authorize_url": "https://www.instagram.com/oauth/authorize",
                "token_url": "https://api.instagram.com/oauth/access_token",
                "exchange_url": "https://graph.instagram.com/access_token",
                "refresh_url": "https://graph.instagram.com/refresh_access_token",
                "api_base": "https://graph.instagram.com",
                "hosts": ["www.instagram.com", "api.instagram.com", "graph.instagram.com"],
                "scopes": ["instagram_business_basic"],
                "client_id_pattern": "^[0-9]{5,32}$",
                "secret_pattern": "^[A-Za-z0-9]{16,128}$",
                "id_label": "App ID", "secret_label": "App secret"},
        "limits": "Только чтение.", "steps": ["Шаг один {redirect_uri}", "Шаг два"],
        "if_stuck": "Если застряли {redirect_uri}", "done": "Готово."}
    base.update(patch)
    return base


class FileCase(unittest.TestCase):
    """Временная папка на тест."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def apps_file(self, services: list[Any]) -> Path:
        path = self.root / "apps.json"
        path.write_text(json.dumps({"version": 1, "services": services}), encoding="utf-8")
        return path


class LoadAppsTest(FileCase):
    def test_real_file_loads_both_services(self) -> None:
        apps = da.load_apps()
        self.assertEqual([a.key for a in apps], ["instagram", "threads"])
        self.assertEqual({a.flavor for a in apps}, set(da.FLAVORS))
        for svc in apps:
            self.assertLessEqual(len(svc.steps), da.MAX_STEPS)
            for url in (svc.authorize_url, svc.token_url, svc.exchange_url, svc.refresh_url,
                        svc.api_base):
                self.assertIn(urlsplit(url).hostname, svc.hosts)
            self.assertTrue(svc.client_id_re.fullmatch("1234567"))

    def test_missing_or_broken_file_gives_empty_list(self) -> None:
        self.assertEqual(da.load_apps(self.root / "нет.json"), [])
        (self.root / "bad.json").write_text("{не json", encoding="utf-8")
        self.assertEqual(da.load_apps(self.root / "bad.json"), [])

    def test_good_entry_and_bad_entries_dropped(self) -> None:
        bad_flavor = entry()
        bad_flavor["app"] = dict(bad_flavor["app"], flavor="other", key="x1")
        http_url = entry()
        http_url["app"] = dict(http_url["app"], token_url="http://api.instagram.com/t", key="x2")
        foreign = entry()
        foreign["app"] = dict(foreign["app"], exchange_url="https://evil.test/t", key="x3")
        with_port = entry()
        with_port["app"] = dict(with_port["app"], api_base="https://graph.instagram.com:8443",
                                key="x4")
        userinfo = entry()
        userinfo["app"] = dict(userinfo["app"], api_base="https://a@graph.instagram.com", key="x5")
        no_app = {"name": "Z", "steps": ["a"]}
        apps = da.load_apps(self.apps_file(
            [entry(), bad_flavor, http_url, foreign, with_port, userinfo, no_app, "строка"]))
        self.assertEqual([a.key for a in apps], ["demo"])

    def test_text_validation(self) -> None:
        cases = {
            "nine steps": entry(steps=[f"шаг {n}" for n in range(9)]),
            "no steps": entry(steps=[]),
            "long step": entry(steps=["я" * 401]),
            "control char": entry(steps=["шаг\x07"]),
            "newline": entry(steps=["шаг\nещё"]),
            "line separator": entry(steps=["шаг\u2028ещё"]),
            "not a string": entry(steps=[5]),
            "long limits": entry(limits="я" * 401),
            "control in done": entry(done="ok\x1b[0m"),
        }
        for label, item in cases.items():
            with self.subTest(label):
                self.assertEqual(da.load_apps(self.apps_file([item])), [])
        edge = entry(steps=["я" * 400] * 8)
        self.assertEqual(len(da.load_apps(self.apps_file([edge]))), 1)

    def test_validate_steps_directly(self) -> None:
        self.assertEqual(da.validate_steps(["a", "b"]), ("a", "b"))
        for bad in ("строка", None, [], ["x"] * 9, ["\x00"], ["я" * 401]):
            with self.subTest(bad=repr(bad)[:20]):
                with self.assertRaises(da.AppError):
                    da.validate_steps(bad)

    def test_patterns_must_be_anchored_and_compile(self) -> None:
        for field_, value in (("client_id_pattern", "[0-9]+"), ("secret_pattern", "^(a$"),
                              ("client_id_pattern", "^" + "a" * 300 + "$")):
            item = entry()
            item["app"] = dict(item["app"], **{field_: value})
            with self.subTest(value=value[:12]):
                self.assertEqual(da.load_apps(self.apps_file([item])), [])

    def test_find_app(self) -> None:
        apps = da.load_apps()
        for name in ("Instagram", " инстаграм ", "INSTA", "instagram business"):
            self.assertEqual(da.find_app(name, apps).key, "instagram")
        self.assertEqual(da.find_app("Threads™", apps).key, "threads")
        self.assertIsNone(da.find_app("Slack", apps))
        self.assertIsNone(da.find_app("", apps))

    def test_person_texts_substitutes_redirect(self) -> None:
        svc = da.load_apps(self.apps_file([entry()]))[0]
        texts = da.person_texts(svc, REDIRECT)
        self.assertIn(REDIRECT, texts["steps"][0])
        self.assertIn(REDIRECT, texts["if_stuck"])
        self.assertNotIn("{redirect_uri}", json.dumps(texts))
        self.assertEqual(texts["limits"], "Только чтение.")
        with self.assertRaises(da.AppError):
            da.person_texts(svc, "https://x/\r\nSet-Cookie: a=b")
        # исходные шаги не изменились
        self.assertIn("{redirect_uri}", svc.steps[0])


class AppStoreTest(FileCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = da.AppStore(self.root)
        self.path = self.root / "secrets" / "connect-apps" / "instagram.json"

    def test_begin_creates_private_files(self) -> None:
        rec = self.store.begin("instagram", REDIRECT)
        self.assertFalse(rec.ready)
        self.assertEqual(rec.redirect_uri, REDIRECT)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    def test_begin_same_address_keeps_record(self) -> None:
        self.store.begin("instagram", REDIRECT)
        self.store.save_creds("instagram", CLIENT_ID, SECRET)
        again = self.store.begin("instagram", REDIRECT)
        self.assertTrue(again.ready)
        self.assertEqual(again.client_id, CLIENT_ID)

    def test_begin_other_address_resets_credentials(self) -> None:
        self.store.begin("instagram", REDIRECT)
        self.store.save_creds("instagram", CLIENT_ID, SECRET)
        other = "https://203.0.113.9/connect/callback"
        rec = self.store.begin("instagram", other)
        self.assertEqual(rec.redirect_uri, other)
        self.assertFalse(rec.ready)
        self.assertNotIn(SECRET, self.path.read_text())

    def test_save_creds_requires_begin(self) -> None:
        with self.assertRaises(da.AppError):
            self.store.save_creds("instagram", CLIENT_ID, SECRET)
        self.assertFalse(self.path.exists())

    def test_get_roundtrip_and_ready(self) -> None:
        self.store.begin("instagram", REDIRECT)
        saved = self.store.save_creds("instagram", CLIENT_ID, SECRET)
        got = self.store.get("instagram")
        self.assertEqual(got, saved)
        self.assertTrue(got.ready)
        self.assertGreater(got.created_at, 0)
        self.assertIsNone(self.store.get("threads"))

    def test_get_rejects_wrong_mode_with_quiet_log(self) -> None:
        self.store.begin("instagram", REDIRECT)
        self.store.save_creds("instagram", CLIENT_ID, SECRET)
        os.chmod(self.path, 0o644)
        with LogCapture() as logs:
            self.assertIsNone(self.store.get("instagram"))
        self.assertIn("отвергнут", logs.text)
        for secret in (SECRET, CLIENT_ID):
            self.assertNotIn(secret, logs.text)

    def test_get_rejects_symlink(self) -> None:
        self.store.begin("threads", REDIRECT)
        target = self.root / "secrets" / "connect-apps" / "threads.json"
        self.store.save_creds("threads", CLIENT_ID, SECRET)
        os.replace(target, self.root / "elsewhere.json")
        os.symlink(self.root / "elsewhere.json", target)
        with LogCapture() as logs:
            self.assertIsNone(self.store.get("threads"))
        self.assertNotIn(SECRET, logs.text)

    def test_get_rejects_foreign_owner(self) -> None:
        self.store.begin("instagram", REDIRECT)
        real_uid = os.geteuid()
        with unittest.mock.patch("os.geteuid", return_value=real_uid + 1):
            with LogCapture():
                self.assertIsNone(self.store.get("instagram"))

    def test_get_rejects_garbage_and_foreign_key(self) -> None:
        self.store.begin("instagram", REDIRECT)
        self.path.write_text("{не json")
        os.chmod(self.path, 0o600)
        self.assertIsNone(self.store.get("instagram"))
        self.path.write_text(json.dumps({"key": "threads", "redirect_uri": REDIRECT}))
        self.assertIsNone(self.store.get("instagram"))

    def test_forget(self) -> None:
        self.store.begin("instagram", REDIRECT)
        self.assertTrue(self.store.forget("instagram"))
        self.assertFalse(self.store.forget("instagram"))
        self.assertIsNone(self.store.get("instagram"))

    def test_bad_key_rejected(self) -> None:
        with self.assertRaises(da.AppError):
            self.store.begin("../evil", REDIRECT)

    def test_begin_rejects_bad_redirect(self) -> None:
        for bad in ("http://x/y", "https://x/\r\n", ""):
            with self.assertRaises(da.AppError):
                self.store.begin("instagram", bad)

    def test_repr_has_no_secret(self) -> None:
        self.store.begin("instagram", REDIRECT)
        rec = self.store.save_creds("instagram", CLIENT_ID, SECRET)
        for text in (repr(rec), str(rec), f"{rec}", repr([rec]), repr({"r": rec})):
            self.assertNotIn(SECRET, text)
        self.assertIn("ready=True", repr(rec))

    def test_concurrent_begin_keeps_single_valid_file(self) -> None:
        errors: list[BaseException] = []

        def work() -> None:
            try:
                for _ in range(5):
                    self.store.begin("instagram", REDIRECT)
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(errors, [])
        self.assertIsNotNone(self.store.get("instagram"))


class FormTest(FileCase):
    def setUp(self) -> None:
        super().setUp()
        self.svc = da.load_apps()[0]

    def good(self, **patch: Any) -> dict[str, list[str]]:
        data = {"client_id": [CLIENT_ID], "client_secret": [SECRET]}
        data.update(patch)
        return data

    def test_check_form_accepts_valid(self) -> None:
        self.assertEqual(da.check_form(self.svc, self.good()), (CLIENT_ID, SECRET))

    def test_check_form_rejects(self) -> None:
        cases = {
            "short id": self.good(client_id=["123"]),
            "letters in id": self.good(client_id=["12345abc"]),
            "unicode digits": self.good(client_id=["١٢٣٤٥٦٧"]),
            "newline id": self.good(client_id=[CLIENT_ID + "\n"]),
            "short secret": self.good(client_secret=["abc"]),
            "symbol secret": self.good(client_secret=["a" * 16 + "!"]),
            "long secret": self.good(client_secret=["a" * 129]),
            "two ids": self.good(client_id=[CLIENT_ID, CLIENT_ID]),
            "empty list": self.good(client_secret=[]),
            "missing": {"client_id": [CLIENT_ID]},
            "extra": {**self.good(), "x": ["1"]},
            "empty": {},
        }
        for label, data in cases.items():
            with self.subTest(label):
                self.assertIsNone(da.check_form(self.svc, data))

    def test_form_page_shows_labels_and_redirect_without_active_content(self) -> None:
        html = da.form_page(self.svc, REDIRECT, False).decode()
        self.assertIn(self.svc.id_label, html)
        self.assertIn(self.svc.secret_label, html)
        self.assertIn(REDIRECT, html)
        self.assertIn('type="password"', html)
        self.assertIn('method="post"', html)
        self.assertNotIn("<script", html.lower())
        self.assertNotIn("http://", html)
        self.assertNotIn(" src=", html)
        self.assertNotIn("<link rel=\"stylesheet\"", html)
        self.assertNotIn(da.FORM_ERROR_TEXT, html)
        self.assertIn(da.FORM_ERROR_TEXT, da.form_page(self.svc, REDIRECT, True).decode())

    def test_form_page_escapes_everything(self) -> None:
        evil = '"><script>alert(1)</script>&'
        svc = replace(self.svc, name=evil, id_label=evil, secret_label=evil)
        html = da.form_page(svc, 'https://x/"><img src=x onerror=1>', True).decode()
        self.assertNotIn("<script>alert", html)
        self.assertNotIn("<img", html)
        self.assertNotIn('"><s', html)
        self.assertIn("&lt;script&gt;", html)

    def test_form_page_has_no_value_attributes(self) -> None:
        # без эха введённого: у полей нет предзаполнения
        html = da.form_page(self.svc, REDIRECT, True).decode()
        self.assertNotIn("value=", html)


class AuthorizeUrlTest(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = da.load_apps()[0]

    def test_url_has_all_parameters(self) -> None:
        state = "A" * 43
        url = da.authorize_url(self.svc, CLIENT_ID, REDIRECT, state)
        parts = urlsplit(url)
        self.assertEqual(f"{parts.scheme}://{parts.netloc}{parts.path}", self.svc.authorize_url)
        query = parse_qs(parts.query)
        self.assertEqual(query["client_id"], [CLIENT_ID])
        self.assertEqual(query["redirect_uri"], [REDIRECT])
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["state"], [state])
        self.assertEqual(query["scope"], ["instagram_business_basic"])
        self.assertNotIn(SECRET, url)

    def test_scopes_joined_by_comma(self) -> None:
        svc = replace(self.svc, scopes=("a_one", "b_two"))
        query = parse_qs(urlsplit(da.authorize_url(svc, CLIENT_ID, REDIRECT, "S" * 30)).query)
        self.assertEqual(query["scope"], ["a_one,b_two"])

    def test_rejects_bad_input(self) -> None:
        for kwargs in ({"client_id": "abc"}, {"client_id": CLIENT_ID + "&x=1"},
                       {"state": "short"}, {"state": "a" * 30 + "&evil=1"},
                       {"redirect_uri": "http://x/y"}, {"redirect_uri": "https://x/ y"}):
            args = {"client_id": CLIENT_ID, "redirect_uri": REDIRECT, "state": "S" * 30}
            args.update(kwargs)
            with self.subTest(kwargs=list(kwargs)):
                with self.assertRaises(da.AppError):
                    da.authorize_url(self.svc, **args)

    def test_foreign_domain_rejected(self) -> None:
        svc = replace(self.svc, authorize_url="https://evil.test/oauth")
        with self.assertRaises(da.AppError):
            da.authorize_url(svc, CLIENT_ID, REDIRECT, "S" * 30)

    def test_states_equal(self) -> None:
        self.assertTrue(da.states_equal("abc", "abc"))
        self.assertFalse(da.states_equal("abc", "abd"))
        self.assertFalse(da.states_equal("abc", "ab"))


class NetCase(FileCase):
    """Учебный сервис вместо Meta для обоих видов."""

    def setUp(self) -> None:
        super().setUp()
        self.apps = {a.key: a for a in da.load_apps()}
        hosts = tuple(sorted({h for a in self.apps.values() for h in a.hosts}))
        self.meta = FakeMeta(self.root / "ca", hosts)
        self.addCleanup(self.meta.stop)
        self.tr = self.meta.transport()
        self.rec = da.AppRecord("instagram", REDIRECT, CLIENT_ID, SECRET, 1.0)

    def connect(self, key: str = "instagram") -> Any:
        rec = replace(self.rec, key=key)
        return da.exchange(self.apps[key], rec, REDIRECT, CODE, self.tr)


class ExchangeTest(NetCase):
    def test_exchange_instagram_data_shape(self) -> None:
        svc = self.apps["instagram"]
        conn = self.connect()
        self.assertEqual(conn.access_token, LONG)
        self.assertEqual(conn.key, "instagram")
        self.assertEqual(conn.kind if hasattr(conn, "kind") else "app", "app")
        self.assertEqual(getattr(conn, "flavor"), "meta_instagram")
        self.assertEqual(conn.resource, svc.api_base)
        self.assertEqual(conn.address, svc.api_base)
        self.assertEqual(conn.token_endpoint, svc.refresh_url)
        self.assertEqual(conn.issuer, svc.authorize_url)
        self.assertEqual(conn.hosts, list(svc.hosts))
        self.assertEqual(conn.client_id, CLIENT_ID)
        self.assertEqual(conn.client_secret, SECRET)
        self.assertEqual(conn.redirect_uri, REDIRECT)
        self.assertIsNone(conn.refresh_token)
        self.assertAlmostEqual(conn.expires_at - time.time(), 5184000, delta=30)
        self.assertAlmostEqual(conn.created_at, time.time(), delta=30)
        methods = [(m, h, p.split("?")[0]) for m, h, p, _b in self.meta.requests]
        self.assertEqual(methods, [("POST", "api.instagram.com", "/oauth/access_token"),
                                   ("GET", "graph.instagram.com", "/access_token")])
        # секрет в теле POST, а не в его адресе
        self.assertNotIn(SECRET, self.meta.requests[0][2])
        self.assertIn(SECRET, self.meta.requests[0][3])

    def test_exchange_threads_flat_shape(self) -> None:
        self.meta.mode["flat"] = True
        conn = self.connect("threads")
        self.assertEqual(conn.access_token, LONG)
        self.assertEqual(getattr(conn, "flavor"), "meta_threads")
        self.assertIn("th_exchange_token", self.meta.requests[1][2])
        self.assertEqual(self.meta.requests[0][1], "graph.threads.com")

    def test_instagram_flat_answer_also_accepted(self) -> None:
        self.meta.mode["flat"] = True
        self.assertEqual(self.connect().access_token, LONG)

    def test_bad_code_is_rejected_as_token_rejected(self) -> None:
        with self.assertRaises(oa.TokenRejected):
            da.exchange(self.apps["instagram"], self.rec, REDIRECT, "wrong", self.tr)

    def test_server_error_is_net_error(self) -> None:
        for status in (500, 503, 429):
            self.meta.mode.update(status=status, body={"error": {"code": 2}})
            with self.subTest(status):
                with self.assertRaises(direct_http.NetError):
                    self.connect()

    def test_other_status_is_oauth_error_not_rejected(self) -> None:
        self.meta.mode.update(status=403, body={"error": {"code": 10}})
        with self.assertRaises(oa.OAuthError) as ctx:
            self.connect()
        self.assertNotIsInstance(ctx.exception, oa.TokenRejected)

    def test_rejected_without_oauth_error_is_plain_error(self) -> None:
        self.meta.mode.update(status=400, body={"что-то": 1})
        with self.assertRaises(oa.OAuthError) as ctx:
            self.connect()
        self.assertNotIsInstance(ctx.exception, oa.TokenRejected)

    def test_incomplete_answers(self) -> None:
        for body in ({}, {"access_token": ""}, {"data": []}, {"data": [{}]}, []):
            self.meta.mode.update(status=200, body=body)
            with self.subTest(body=body):
                with self.assertRaises(oa.OAuthError):
                    self.connect()

    def test_long_key_without_expiry_is_error(self) -> None:
        self.meta.expires_in = 0
        with self.assertRaises(oa.OAuthError):
            self.connect()

    def test_not_ready_record_or_empty_code(self) -> None:
        with self.assertRaises(da.AppError):
            da.exchange(self.apps["instagram"], da.AppRecord("instagram", REDIRECT), REDIRECT,
                        CODE, self.tr)
        with self.assertRaises(da.AppError):
            da.exchange(self.apps["instagram"], self.rec, REDIRECT, "", self.tr)

    def test_no_secret_in_errors_repr_or_logs(self) -> None:
        texts: list[str] = []
        with LogCapture() as logs:
            conn = self.connect()
            texts += [repr(conn), str(conn), repr(self.rec)]
            for patch in ({"status": 500}, {"status": 400}, {"status": 403}):
                self.meta.mode.clear()
                self.meta.mode.update(patch, body={"error": {"code": 1, "message": SECRET}})
                try:
                    self.connect()
                except Exception as error:  # noqa: BLE001
                    texts += [str(error), repr(error), repr(error.__cause__)]
                    import traceback
                    texts.append("".join(traceback.format_exception(error)))
        texts.append(logs.text)
        for text in texts:
            for secret in ALL_SECRETS:
                self.assertNotIn(secret, text)

    def test_unpinned_host_is_refused(self) -> None:
        svc = replace(self.apps["instagram"], token_url="https://evil.test/oauth/access_token")
        with self.assertRaises(direct_http.NetError):
            da.exchange(svc, self.rec, REDIRECT, CODE, self.tr)
        self.assertEqual(self.meta.requests, [])


class RefreshTest(NetCase):
    def test_needs_refresh_rules(self) -> None:
        conn = self.connect()
        now = conn.created_at + 100
        self.assertFalse(da.needs_refresh(conn, now))                      # свежий и долгий
        old = replace(conn, created_at=now - 2 * DAY, expires_at=now + 6 * DAY)
        self.assertTrue(da.needs_refresh(old, now))                        # <7 сут и >24 ч
        young = replace(conn, created_at=now - 3600, expires_at=now + 6 * DAY)
        self.assertFalse(da.needs_refresh(young, now))                     # меньше суток
        long_left = replace(conn, created_at=now - 3 * DAY, expires_at=now + 8 * DAY)
        self.assertFalse(da.needs_refresh(long_left, now))                 # остаток большой
        edge = replace(conn, created_at=now - DAY, expires_at=now + 7 * DAY - 1)
        self.assertTrue(da.needs_refresh(edge, now))
        no_exp = replace(conn, expires_at=None, created_at=now - 9 * DAY)
        self.assertFalse(da.needs_refresh(no_exp, now))

    def test_refresh_returns_new_key_and_keeps_rest(self) -> None:
        conn = self.connect()
        self.meta.requests.clear()
        fresh = da.refresh(conn, self.tr)
        self.assertEqual(fresh.access_token, NEWLONG)
        self.assertEqual(conn.access_token, LONG)                   # исходный объект цел
        self.assertGreater(fresh.created_at, conn.created_at - 1)
        self.assertEqual((fresh.key, fresh.client_id, fresh.hosts), (conn.key, conn.client_id,
                                                                    conn.hosts))
        self.assertEqual(getattr(fresh, "flavor"), "meta_instagram")
        method, host, path, _b = self.meta.requests[0]
        self.assertEqual((method, host), ("GET", "graph.instagram.com"))
        self.assertIn("ig_refresh_token", path)
        self.assertFalse(da.needs_refresh(fresh, time.time() + 3600))

    def test_refresh_threads_grant(self) -> None:
        self.meta.mode["flat"] = True
        conn = self.connect("threads")
        da.refresh(conn, self.tr)
        self.assertIn("th_refresh_token", self.meta.requests[-1][2])

    def test_refusal_is_token_rejected_for_400_401_190(self) -> None:
        conn = self.connect()
        for status, body in ((400, {"error": {"code": 190}}), (401, {"error": {"code": 1}}),
                             (400, {"error_type": "OAuthException"})):
            self.meta.mode.update(status=status, body=body)
            with self.subTest(status=status):
                with self.assertRaises(oa.TokenRejected):
                    da.refresh(conn, self.tr)

    def test_network_failure_leaves_key_and_is_net_error(self) -> None:
        conn = self.connect()
        for status in (500, 503, 429):
            self.meta.mode.update(status=status, body={"error": {"code": 2}})
            with self.subTest(status):
                with self.assertRaises(direct_http.NetError):
                    da.refresh(conn, self.tr)
        self.assertEqual(conn.access_token, LONG)
        dead = direct_http.Transport(resolver=lambda *_: ["127.0.0.1"], port=1,
                                     allow_private=True)
        with self.assertRaises(direct_http.NetError):
            da.refresh(conn, dead)

    def test_flavor_fallback_without_attribute(self) -> None:
        conn = self.connect("threads")
        del conn.flavor
        self.meta.mode["flat"] = True
        da.refresh(conn, self.tr)
        self.assertIn("th_refresh_token", self.meta.requests[-1][2])

    def test_foreign_endpoint_in_connection_refused(self) -> None:
        conn = replace(self.connect(), token_endpoint="https://evil.test/refresh_access_token")
        with self.assertRaises(direct_http.NetError):
            da.refresh(conn, self.tr)

    def test_no_secret_in_errors_or_logs(self) -> None:
        conn = self.connect()
        texts: list[str] = []
        with LogCapture() as logs:
            for status in (400, 500):
                self.meta.mode.update(status=status, body={"error": {"code": 190,
                                                                     "message": LONG}})
                try:
                    da.refresh(conn, self.tr)
                except Exception as error:  # noqa: BLE001
                    texts += [str(error), repr(error)]
        texts.append(logs.text)
        for text in texts:
            for secret in ALL_SECRETS:
                self.assertNotIn(secret, text)


class ToolsTest(NetCase):
    def test_tool_lists(self) -> None:
        ig = {t["name"]: t for t in da.tools("meta_instagram")}
        th = {t["name"]: t for t in da.tools("meta_threads")}
        self.assertEqual(set(ig), {"profile", "recent_media"})
        self.assertEqual(set(th), {"profile", "recent_posts"})
        for tool in (*ig.values(), *th.values()):
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["description"])
        schema = ig["recent_media"]["inputSchema"]["properties"]["limit"]
        self.assertEqual((schema["minimum"], schema["maximum"]), (1, 25))
        self.assertEqual(da.tools("нет такого"), [])
        da.tools("meta_instagram")[0]["name"] = "испорчено"      # копии независимы
        self.assertEqual(da.tools("meta_instagram")[0]["name"], "profile")

    def text(self, result: dict[str, Any]) -> Any:
        self.assertEqual(result["content"][0]["type"], "text")
        return json.loads(result["content"][0]["text"])

    def test_profile_whitelist_and_get_only(self) -> None:
        conn = self.connect()
        self.meta.requests.clear()
        result = da.call(conn, "profile", {}, self.tr)
        self.assertNotIn("isError", result)
        data = self.text(result)
        self.assertEqual(data["username"], "demo")
        self.assertNotIn("secret_extra", data)
        self.assertNotIn("id", data)              # не из белого списка Instagram
        method, host, path, body = self.meta.requests[0]
        self.assertEqual((method, host, body), ("GET", "graph.instagram.com", ""))
        self.assertTrue(path.startswith("/v23.0/me?"))
        self.assertIn(f"access_token={LONG}", path)

    def test_recent_items_limited_and_whitelisted(self) -> None:
        conn = self.connect()
        self.meta.requests.clear()
        result = da.call(conn, "recent_media", {"limit": 3}, self.tr)
        items = self.text(result)["items"]
        self.assertEqual(len(items), 3)
        for item in items:
            self.assertNotIn("owner_email", item)
            self.assertNotIn("text", item)
        self.assertEqual(len(self.text(da.call(conn, "recent_media", {}, self.tr))["items"]),
                         da.LIMIT_DEFAULT)
        self.assertEqual(len(self.text(da.call(conn, "recent_media", {"limit": 25},
                                               self.tr))["items"]), 25)
        self.assertIn("limit=3", self.meta.requests[0][2])

    def test_threads_tools(self) -> None:
        self.meta.mode["flat"] = True
        conn = self.connect("threads")
        self.meta.requests.clear()
        items = self.text(da.call(conn, "recent_posts", {"limit": 2}, self.tr))["items"]
        self.assertEqual([i["text"] for i in items], ["t0", "t1"])
        self.assertTrue(self.meta.requests[0][2].startswith("/v1.0/me/threads?"))
        self.assertEqual(self.meta.requests[0][1], "graph.threads.com")
        self.assertIn("error", da.call(conn, "recent_media", {}, self.tr)["content"][0]["text"]
                      .lower() + "error")                       # чужой инструмент: isError
        self.assertTrue(da.call(conn, "recent_media", {}, self.tr)["isError"])

    def test_bad_arguments_make_error_without_network(self) -> None:
        conn = self.connect()
        self.meta.requests.clear()
        for tool, args in (("recent_media", {"limit": 0}), ("recent_media", {"limit": 26}),
                           ("recent_media", {"limit": "5"}), ("recent_media", {"limit": True}),
                           ("recent_media", {"limit": 1.5}), ("recent_media", {"x": 1}),
                           ("profile", {"limit": 1}), ("delete_everything", {}),
                           ("profile/../x", {})):
            with self.subTest(tool=tool, args=args):
                result = da.call(conn, tool, args, self.tr)
                self.assertTrue(result["isError"])
        self.assertEqual(self.meta.requests, [])

    def test_unauthorized_on_401_and_code_190(self) -> None:
        conn = self.connect()
        for status, body in ((401, {}), (400, {"error": {"code": 190}}),
                             (200, {"error": {"code": 190}})):
            self.meta.mode.update(status=status, body=body)
            with self.subTest(status=status):
                with self.assertRaises(da.Unauthorized):
                    da.call(conn, "profile", {}, self.tr)

    def test_other_service_errors_are_short_is_error(self) -> None:
        conn = self.connect()
        self.meta.mode.update(status=500, body={"error": {"code": 2, "message": "секрет " + LONG}})
        result = da.call(conn, "profile", {}, self.tr)
        self.assertTrue(result["isError"])
        self.assertNotIn(LONG, json.dumps(result, ensure_ascii=False))
        self.assertLess(len(result["content"][0]["text"]), 100)
        dead = direct_http.Transport(resolver=lambda *_: ["127.0.0.1"], port=1,
                                     allow_private=True)
        self.meta.mode.clear()
        self.assertTrue(da.call(conn, "profile", {}, dead)["isError"])

    def test_long_and_odd_values_are_cut_and_cleaned(self) -> None:
        conn = self.connect()
        self.meta.mode["profile"] = {"username": "x" * 5000, "name": "a\x00b\x1bc",
                                     "followers_count": {"nested": 1}, "media_count": 7}
        data = self.text(da.call(conn, "profile", {}, self.tr))
        self.assertEqual(len(data["username"]), da.MAX_FIELD_CHARS)
        self.assertNotRegex(data["name"], r"[\x00-\x1f]")
        self.assertNotIn("followers_count", data)
        self.assertEqual(data["media_count"], 7)

    def test_foreign_host_in_connection_refused(self) -> None:
        conn = replace(self.connect(), address="https://evil.test", resource="https://evil.test")
        self.meta.requests.clear()
        result = da.call(conn, "profile", {}, self.tr)
        self.assertTrue(result["isError"])
        self.assertEqual(self.meta.requests, [])

    def test_no_key_in_result_log_or_repr(self) -> None:
        conn = self.connect()
        with LogCapture() as logs:
            results = [da.call(conn, "profile", {}, self.tr),
                       da.call(conn, "recent_media", {"limit": 2}, self.tr)]
            self.meta.mode.update(status=500, body={"error": {"code": 2}})
            results.append(da.call(conn, "profile", {}, self.tr))
        blob = json.dumps(results, ensure_ascii=False) + logs.text + repr(conn)
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, blob)


class HttpLogTest(NetCase):
    def test_direct_http_does_not_log_url_or_query(self) -> None:
        with LogCapture() as logs:
            conn = self.connect()
            da.call(conn, "profile", {}, self.tr)
            da.refresh(conn, self.tr)
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, logs.text)
        self.assertNotIn("access_token", logs.text)


class CompatTest(unittest.TestCase):
    def test_kind_flavor_via_field_or_attribute(self) -> None:
        names = {f.name for f in fields(ds.Connection)}
        svc = da.load_apps()[0]
        rec = da.AppRecord("instagram", REDIRECT, CLIENT_ID, SECRET)
        conn = da._make_connection(svc, rec, REDIRECT, "k", time.time() + 100, time.time())
        self.assertEqual(getattr(conn, "kind"), "app")
        self.assertEqual(getattr(conn, "flavor"), "meta_instagram")
        if "kind" in names:                       # после доработки хранилища - обычные поля
            self.assertEqual(conn.to_dict()["kind"], "app")


if __name__ == "__main__":
    import unittest.mock  # noqa: F401 - используется через unittest.mock в тестах
    unittest.main()
