#!/usr/bin/env python3
"""Тесты direct_oauth: метаданные, регистрация, PKCE, возврат, обмен, обновление, отзыв."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import logging
import unittest
from unittest import mock
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))
sys.path.insert(0, str(HERE))
import direct_http as dh  # noqa: E402
import direct_oauth as oa  # noqa: E402
import direct_store as ds  # noqa: E402
import direct_testkit as tk  # noqa: E402

logging.disable(logging.CRITICAL)
REDIRECT = "https://203.0.113.7/connect/callback"
REDIRECT_NAME = "https://host.example.test/connect/callback"


class Base(unittest.TestCase):
    """Сервер, хранилище и закреплённое описание сервиса."""

    issuer_path = ""
    scopes: list[str] = []

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.svc = tk.TestService(self.root / "srv", issuer_path=self.issuer_path).start()
        self.addCleanup(self.svc.stop)
        self.t = self.svc.transport()
        self.store = ds.Store(self.root / "ws", self.root / "lab", transport=self.t)
        entry = self.svc.entry()
        entry["direct"]["scopes"] = self.scopes
        self.direct = oa.load_direct(entry)

    def assert_clean(self, error: BaseException) -> None:
        """В тексте ошибки нет ни одного выданного сервером секрета и ни тела ответа."""
        text = str(error)
        self.assertNotIn("SECRET-BODY", text)
        for secret in self.svc.issued:
            self.assertNotIn(secret, text)
        for word in ("invalid_grant", "invalid_client", "access_denied"):
            self.assertNotIn(word, text)

    def login(self, redirect: str = REDIRECT) -> ds.Connection:
        meta = oa.discover(self.direct, self.t)
        reg = oa.register(self.direct, meta, redirect, self.store, self.t)
        flow = oa.new_flow(self.direct, meta, redirect)
        back = self.svc.approve(oa.authorize_url(self.direct, meta, reg, flow))
        code = oa.check_callback(parse_qs(urlsplit(back).query), flow)
        return oa.exchange(self.direct, meta, reg, flow, code, self.t)


class CatalogTests(unittest.TestCase):
    """load_direct и адреса well-known."""

    def entry(self, **block: object) -> dict[str, object]:
        base = {"key": "notion", "issuer": "https://mcp.notion.com",
                "resource": "https://mcp.notion.com/mcp", "hosts": ["mcp.notion.com"],
                "scopes": [], "needs_hostname": False}
        base.update(block)
        return {"name": "Notion", "address": "https://mcp.notion.com/mcp", "direct": base}

    def test_load_from_entry_and_file(self) -> None:
        svc = oa.load_direct(self.entry())
        self.assertEqual((svc.key, svc.hosts, svc.needs_hostname), ("notion", ("mcp.notion.com",),
                                                                    False))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            path.write_text(json.dumps([{"name": "X", "address": "a"}, self.entry()]))
            self.assertEqual(oa.load_direct(path, "notion").resource, svc.resource)
            with self.assertRaises(oa.OAuthError):
                oa.load_direct(path, "nothing")

    def test_bad_blocks(self) -> None:
        with self.assertRaises(oa.OAuthError):
            oa.load_direct({"name": "X"})
        for patch in ({"hosts": []}, {"hosts": ["evil.test"]}, {"issuer": "http://mcp.notion.com"},
                      {"key": "Bad Key"}, {"resource": "https://u@mcp.notion.com/mcp"},
                      {"issuer": "https://mcp.notion.com:8443"}):
            with self.assertRaises((oa.OAuthError, ds.StoreError), msg=str(patch)):
                oa.load_direct(self.entry(**patch))
        entry = self.entry()
        del entry["direct"]["resource"]  # type: ignore[attr-defined]
        with self.assertRaises(oa.OAuthError):
            oa.load_direct(entry)

    def test_well_known_urls_per_rfc8414(self) -> None:
        self.assertEqual(oa.metadata_urls("https://access.stripe.com/mcp")[0],
                         "https://access.stripe.com/.well-known/oauth-authorization-server/mcp")
        self.assertEqual(oa.metadata_urls("https://airtable.com/oauth2/v1")[0],
                         "https://airtable.com/.well-known/oauth-authorization-server/oauth2/v1")
        self.assertEqual(oa.metadata_urls("https://mcp.notion.com")[0],
                         "https://mcp.notion.com/.well-known/oauth-authorization-server")
        self.assertEqual(oa.metadata_urls("https://mcp.miro.com/")[0],
                         "https://mcp.miro.com/.well-known/oauth-authorization-server")


class DiscoverTests(Base):
    """Метаданные: только закреплённый издатель и домены."""

    def test_ok(self) -> None:
        meta = oa.discover(self.direct, self.t)
        self.assertEqual(meta.issuer, "https://mcp.test")
        self.assertTrue(meta.iss_supported)
        self.assertTrue(meta.token_endpoint.startswith("https://mcp.test/"))

    def test_foreign_issuer_refused(self) -> None:
        for issuer in ("https://evil.test", "https://mcp.test/", "http://mcp.test", ""):
            self.svc.meta_patch = {"issuer": issuer}
            with self.assertRaises(oa.OAuthError, msg=issuer):
                oa.discover(self.direct, self.t)

    def test_foreign_or_insecure_endpoints_refused(self) -> None:
        for name in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
            for bad in ("https://evil.test/x", "http://mcp.test/x", "https://u:p@mcp.test/x",
                        "https://mcp.test:8443/x", "/relative", None):
                self.svc.meta_patch = {name: bad}
                with self.assertRaises(oa.OAuthError, msg=f"{name} {bad}"):
                    oa.discover(self.direct, self.t)

    def test_foreign_revocation_dropped_not_used(self) -> None:
        self.svc.meta_patch = {"revocation_endpoint": "https://evil.test/revoke"}
        self.assertIsNone(oa.discover(self.direct, self.t).revocation_endpoint)

    def test_s256_required(self) -> None:
        for value in (["plain"], [], None):
            self.svc.meta_patch = {"code_challenge_methods_supported": value}
            with self.assertRaises(oa.OAuthError):
                oa.discover(self.direct, self.t)

    def test_code_flow_required(self) -> None:
        self.svc.meta_patch = {"response_types_supported": ["token"]}
        with self.assertRaises(oa.OAuthError):
            oa.discover(self.direct, self.t)

    def test_unreachable_metadata(self) -> None:
        self.svc.stop()
        with self.assertRaises(dh.NetError):
            oa.discover(self.direct, self.t)


class PathIssuerTests(Base):
    """Издатель с путём: well-known вставляется перед путём."""

    issuer_path = "/mcp"

    def test_path_form(self) -> None:
        meta = oa.discover(self.direct, self.t)
        self.assertEqual(meta.issuer, "https://mcp.test/mcp")
        self.assertEqual(self.svc.paths[0], "/.well-known/oauth-authorization-server/mcp")


class RegisterTests(Base):
    """Регистрация клиента (RFC 7591)."""

    def test_asks_none_when_declared(self) -> None:
        meta = oa.discover(self.direct, self.t)
        reg = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        body = self.svc.last_register_body
        self.assertEqual(body["client_name"], "Personal assistant")
        self.assertEqual(body["token_endpoint_auth_method"], "none")
        self.assertEqual(body["redirect_uris"], [REDIRECT])
        self.assertEqual((reg.auth_method, reg.client_secret), ("none", None))

    def test_accepts_what_server_returned(self) -> None:
        # Как monday: просили none, сервер вернул client_secret_post и секрет.
        self.svc.register_method = "client_secret_post"
        conn = self.login()
        self.assertEqual(conn.auth_method, "client_secret_post")
        self.assertTrue(conn.client_secret)
        self.assertEqual(self.svc.token_requests, ["authorization_code"])

    def test_basic_auth_method(self) -> None:
        self.svc.register_method = "client_secret_basic"
        conn = self.login()
        self.assertEqual(conn.auth_method, "client_secret_basic")
        fresh = oa.refresh(conn, self.t)
        self.assertNotEqual(fresh.access_token, conn.access_token)

    def test_secret_method_when_none_not_declared(self) -> None:
        self.svc.meta_patch = {"token_endpoint_auth_methods_supported": ["client_secret_post"]}
        self.svc.register_method = "client_secret_post"
        meta = oa.discover(self.direct, self.t)
        oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertEqual(self.svc.last_register_body["token_endpoint_auth_method"],
                         "client_secret_post")

    def test_no_usable_method(self) -> None:
        self.svc.meta_patch = {"token_endpoint_auth_methods_supported": ["private_key_jwt"]}
        meta = oa.discover(self.direct, self.t)
        with self.assertRaises(oa.OAuthError):
            oa.register(self.direct, meta, REDIRECT, self.store, self.t)

    def test_redirect_must_be_echoed(self) -> None:
        self.svc.drop_redirect = True
        meta = oa.discover(self.direct, self.t)
        with self.assertRaises(oa.OAuthError):
            oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertIsNone(self.store.load_client("testsvc", REDIRECT))

    def test_saved_per_redirect_uri_with_600(self) -> None:
        meta = oa.discover(self.direct, self.t)
        first = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        again = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertEqual(self.svc.register_requests, 1)
        self.assertEqual(first.client_id, again.client_id)
        other = oa.register(self.direct, meta, REDIRECT_NAME, self.store, self.t)
        self.assertEqual(self.svc.register_requests, 2)
        self.assertNotEqual(first.client_id, other.client_id)
        path = self.root / "lab/shared/secrets/connect-direct/clients/testsvc.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(json.loads(path.read_text())["registrations"]), 2)


    def test_saved_registration_of_other_issuer_is_not_used(self) -> None:
        """Т7: регистрация, сохранённая для другого издателя, не годится."""
        meta = oa.discover(self.direct, self.t)
        first = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        saved = self.store.load_client("testsvc", REDIRECT)
        saved["issuer"] = "https://other.test"
        self.store.save_client("testsvc", REDIRECT, saved)
        second = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertEqual(self.svc.register_requests, 2)
        self.assertNotEqual(first.client_id, second.client_id)

    def test_secret_expiring_within_a_day_is_registered_again(self) -> None:
        """И3: client_secret_expires_at учитывается с запасом в сутки."""
        self.svc.register_method = "client_secret_post"
        meta = oa.discover(self.direct, self.t)
        self.svc.secret_expires_at = int(time.time()) + 3600
        oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertEqual(self.svc.register_requests, 2)
        self.svc.secret_expires_at = int(time.time()) + 10 * 86400
        oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertEqual(self.svc.register_requests, 3)
        oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertEqual(self.svc.register_requests, 3)  # запас большой: используем

    def test_secret_that_never_expires_is_kept(self) -> None:
        self.svc.register_method = "client_secret_post"
        self.svc.secret_expires_at = 0  # RFC 7591: 0 - не истекает
        meta = oa.discover(self.direct, self.t)
        oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertEqual(self.svc.register_requests, 1)

    def test_invalid_client_on_exchange_drops_registration(self) -> None:
        meta = oa.discover(self.direct, self.t)
        reg = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        flow = oa.new_flow(self.direct, meta, REDIRECT)
        back = self.svc.approve(oa.authorize_url(self.direct, meta, reg, flow))
        code = oa.check_callback(parse_qs(urlsplit(back).query), flow)
        self.svc.clients.clear()  # сервис удалил нашего клиента
        with self.assertRaises(oa.TokenRejected):
            oa.exchange(self.direct, meta, reg, flow, code, self.t)
        self.assertIsNone(self.store.load_client("testsvc", REDIRECT))
        oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertEqual(self.svc.register_requests, 2)

    def test_invalid_grant_on_exchange_keeps_registration(self) -> None:
        meta = oa.discover(self.direct, self.t)
        reg = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        flow = oa.new_flow(self.direct, meta, REDIRECT)
        with self.assertRaises(oa.TokenRejected):
            oa.exchange(self.direct, meta, reg, flow, "wrong-code", self.t)
        self.assertIsNotNone(self.store.load_client("testsvc", REDIRECT))

    def test_forget_registration(self) -> None:
        meta = oa.discover(self.direct, self.t)
        oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        oa.register(self.direct, meta, REDIRECT_NAME, self.store, self.t)
        self.assertIsNone(oa.forget_registration(self.direct, meta, REDIRECT, self.store))
        self.assertIsNone(self.store.load_client("testsvc", REDIRECT))
        self.assertIsNotNone(self.store.load_client("testsvc", REDIRECT_NAME))
        oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertEqual(self.svc.register_requests, 3)

    def test_repr_hides_secret(self) -> None:
        self.svc.register_method = "client_secret_post"
        meta = oa.discover(self.direct, self.t)
        reg = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        self.assertNotIn(reg.client_secret, repr(reg))


class ScopeTests(Base):
    """Адрес входа."""

    scopes = ["read", "write"]

    def test_authorize_url_parts(self) -> None:
        meta = oa.discover(self.direct, self.t)
        reg = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        flow = oa.new_flow(self.direct, meta, REDIRECT)
        url = oa.authorize_url(self.direct, meta, reg, flow)
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        self.assertEqual(query["v"], ["1"])  # имевшийся query сохранён
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["client_id"], [reg.client_id])
        self.assertEqual(query["redirect_uri"], [REDIRECT])
        self.assertEqual(query["code_challenge"], [flow.challenge])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["state"], [flow.state])
        self.assertEqual(query["resource"], ["https://mcp.test"])
        self.assertEqual(query["scope"], ["read write"])
        self.assertGreaterEqual(len(flow.state), 22)  # 128 бит в base64url - 22 символа
        self.assertNotIn(flow.verifier, url)
        self.assertNotIn(flow.state, repr(flow))
        self.assertEqual(self.svc.last_register_body["scope"], "read write")
        other = oa.new_flow(self.direct, meta, REDIRECT)
        self.assertNotEqual(flow.state, other.state)
        self.assertNotEqual(flow.verifier, other.verifier)

    def test_no_scope_when_empty(self) -> None:
        self.direct = oa.load_direct(self.svc.entry())
        meta = oa.discover(self.direct, self.t)
        reg = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        flow = oa.new_flow(self.direct, meta, REDIRECT)
        self.assertNotIn("scope=", oa.authorize_url(self.direct, meta, reg, flow))


class CallbackTests(Base):
    """Проверка возврата человека."""

    def flow(self, iss_supported: bool = True) -> oa.Flow:
        self.svc.iss_supported = iss_supported
        meta = oa.discover(self.direct, self.t)
        return oa.new_flow(self.direct, meta, REDIRECT)

    def test_good(self) -> None:
        flow = self.flow()
        got = oa.check_callback({"code": "c1", "state": flow.state, "iss": "https://mcp.test"},
                                flow)
        self.assertEqual(got, "c1")

    def test_accepts_pairs_and_list_values(self) -> None:
        flow = self.flow(False)
        self.assertEqual(oa.check_callback([("code", "c"), ("state", flow.state)], flow), "c")
        flow = self.flow(False)
        self.assertEqual(oa.check_callback({"code": ["c"], "state": [flow.state]}, flow), "c")

    def test_duplicates_refused(self) -> None:
        flow = self.flow()
        base = [("code", "c"), ("state", flow.state), ("iss", "https://mcp.test")]
        for extra in (("code", "d"), ("state", flow.state), ("iss", "https://mcp.test"),
                      ("state", "other")):
            with self.assertRaises(oa.CallbackRejected, msg=str(extra)):
                oa.check_callback(base + [extra], flow)
        with self.assertRaises(oa.CallbackRejected):
            oa.check_callback({"code": ["c", "d"], "state": flow.state,
                               "iss": "https://mcp.test"}, flow)

    def test_wrong_or_missing_state(self) -> None:
        flow = self.flow()
        for params in ({"code": "c", "iss": "https://mcp.test"},
                       {"code": "c", "state": "x" * len(flow.state), "iss": "https://mcp.test"},
                       {"code": "c", "state": flow.state[:-1], "iss": "https://mcp.test"},
                       {"code": "c", "state": "", "iss": "https://mcp.test"}):
            with self.assertRaises(oa.CallbackRejected):
                oa.check_callback(params, flow)
        self.assertFalse(flow.used)  # чужие запросы вход не сбивают
        self.assertEqual(oa.check_callback(
            {"code": "c", "state": flow.state, "iss": "https://mcp.test"}, flow), "c")

    def test_non_ascii_state_does_not_crash(self) -> None:
        flow = self.flow()
        with self.assertRaises(oa.CallbackRejected):
            oa.check_callback({"code": "c", "state": "é" * 5}, flow)

    def test_iss_required_when_declared(self) -> None:
        flow = self.flow(True)
        with self.assertRaises(oa.CallbackRejected):
            oa.check_callback({"code": "c", "state": flow.state}, flow)

    def test_iss_checked_whenever_present(self) -> None:
        for supported in (True, False):
            flow = self.flow(supported)
            with self.assertRaises(oa.CallbackRejected):
                oa.check_callback({"code": "c", "state": flow.state, "iss": "https://evil.test"},
                                  flow)
        flow = self.flow(False)
        self.assertEqual(oa.check_callback({"code": "c", "state": flow.state}, flow), "c")

    def test_declined_is_separate_outcome(self) -> None:
        flow = self.flow(False)
        with self.assertRaises(oa.Declined) as ctx:
            oa.check_callback({"error": "access_denied", "state": flow.state,
                               "error_description": "x"}, flow)
        self.assert_clean(ctx.exception)

    def test_other_error_and_missing_code(self) -> None:
        flow = self.flow(False)
        with self.assertRaises(oa.CallbackRejected) as ctx:
            oa.check_callback({"error": "server_error", "state": flow.state}, flow)
        self.assertNotIn("server_error", str(ctx.exception))
        flow = self.flow(False)
        with self.assertRaises(oa.CallbackRejected):
            oa.check_callback({"state": flow.state}, flow)

    def test_one_time(self) -> None:
        flow = self.flow(False)
        oa.check_callback({"code": "c", "state": flow.state}, flow)
        with self.assertRaises(oa.CallbackRejected):
            oa.check_callback({"code": "c", "state": flow.state}, flow)


class TokenTests(Base):
    """Обмен, обновление, отзыв."""

    def test_exchange_ok(self) -> None:
        conn = self.login()
        self.assertEqual((conn.key, conn.resource, conn.auth_method), ("testsvc",
                         "https://mcp.test", "none"))
        self.assertTrue(conn.refresh_token)
        self.assertGreater(conn.expires_at, time.time() + 3000)
        self.assertEqual(conn.redirect_uri, REDIRECT)
        self.assertEqual(conn.token_endpoint, "https://mcp.test/token")

    def test_exchange_wrong_code_and_verifier(self) -> None:
        meta = oa.discover(self.direct, self.t)
        reg = oa.register(self.direct, meta, REDIRECT, self.store, self.t)
        flow = oa.new_flow(self.direct, meta, REDIRECT)
        with self.assertRaises(oa.OAuthError) as ctx:
            oa.exchange(self.direct, meta, reg, flow, "wrong-code", self.t)
        self.assert_clean(ctx.exception)
        back = self.svc.approve(oa.authorize_url(self.direct, meta, reg, flow))
        code = parse_qs(urlsplit(back).query)["code"][0]
        flow.verifier = "z" * 60  # PKCE: чужой verifier
        with self.assertRaises(oa.OAuthError):
            oa.exchange(self.direct, meta, reg, flow, code, self.t)

    def test_no_expires_in(self) -> None:
        self.svc.token_lifetime = None
        self.assertIsNone(self.login().expires_at)

    def test_token_type_must_be_bearer(self) -> None:
        conn = self.login()
        with self.assertRaises(oa.OAuthError):
            oa._tokens({"access_token": "x", "token_type": "mac"}, conn)
        self.assertEqual(oa._tokens({"access_token": "x", "token_type": "BEARER"}, conn)
                         ["access_token"], "x")
        for bad in ({"token_type": "Bearer"}, {"access_token": "", "token_type": "Bearer"},
                    {"access_token": "x", "token_type": "Bearer", "expires_in": "soon"},
                    {"access_token": "x", "token_type": "Bearer", "expires_in": -1},
                    {"access_token": "x", "token_type": "Bearer", "refresh_token": 5}):
            with self.assertRaises(oa.OAuthError, msg=str(bad)):
                oa._tokens(bad, conn)

    def test_refresh_rotation_and_keep(self) -> None:
        conn = self.login()
        same = oa.refresh(conn, self.t)  # без ротации refresh token остаётся прежним
        self.assertEqual(same.refresh_token, conn.refresh_token)
        self.svc.rotate = True
        fresh = oa.refresh(same, self.t)
        self.assertNotEqual(fresh.refresh_token, conn.refresh_token)
        with self.assertRaises(oa.TokenRejected):
            oa.refresh(same, self.t)  # старый уже погашен

    def test_refresh_rejected_and_temporary(self) -> None:
        conn = self.login()
        self.svc.reject_refresh = True
        with self.assertRaises(oa.TokenRejected) as ctx:
            oa.refresh(conn, self.t)
        self.assert_clean(ctx.exception)
        self.svc.reject_refresh = False
        for status in (500, 503, 429):
            self.svc.refresh_status = status
            with self.assertRaises(dh.NetError) as ctx2:
                oa.refresh(conn, self.t)
            self.assert_clean(ctx2.exception)
        self.svc.refresh_status = 403
        with self.assertRaises(oa.OAuthError) as ctx3:
            oa.refresh(conn, self.t)
        self.assertNotIsInstance(ctx3.exception, oa.TokenRejected)

    def test_unknown_refusal_kills_but_temporary_does_not(self) -> None:
        """Незнакомый код отказа при обновлении = отказ; временный код и чужой 400 - нет."""
        conn = ds.Connection(key="t", issuer="https://mcp.test", resource="https://mcp.test/mcp",
                          hosts=["mcp.test"], token_endpoint="https://mcp.test/token",
                          client_id="c", access_token="a", refresh_token="r")
        cases = (
            (400, b'{"error":"invalid_token"}', oa.TokenRejected),
            (401, b'{"error":"access_denied"}', oa.TokenRejected),
            (400, b'{"error":"temporarily_unavailable"}', oa.OAuthError),
            (400, b"<html>proxy</html>", oa.OAuthError),
            (503, b'{"error":"invalid_token"}', dh.NetError),
        )
        for status, body, expected in cases:
            answer = dh.Response(status, {}, body)
            with self.subTest(status=status, body=body), \
                    mock.patch.object(dh, "request", return_value=answer):
                with self.assertRaises(expected) as caught:
                    oa.refresh(conn)
                self.assertIs(type(caught.exception), expected)

    def test_refresh_refuses_foreign_token_endpoint(self) -> None:
        conn = self.login()
        conn.token_endpoint = "https://evil.test/token"
        with self.assertRaises(oa.OAuthError):
            oa.refresh(conn, self.t)

    def test_revoke_refresh_first(self) -> None:
        conn = self.login()
        self.assertTrue(oa.revoke(conn, self.t))
        self.assertEqual(self.svc.revoked, ["refresh_token", "access_token"])

    def test_partial_revoke_is_not_success(self) -> None:
        """Б3: refresh token не отозван, access отозван - это НЕ успех (R9)."""
        conn = self.login()
        self.svc.revoke_status = {"refresh_token": 503}
        self.assertFalse(oa.revoke(conn, self.t))
        self.svc.revoke_status = {"refresh_token": 400}
        self.assertFalse(oa.revoke(conn, self.t))
        self.assertEqual(self.svc.revoked.count("access_token"), 2)  # access всё равно пробуем

    def test_refresh_decides_over_access(self) -> None:
        conn = self.login()
        self.svc.revoke_status = {"access_token": 503}
        self.assertTrue(oa.revoke(conn, self.t))  # долгоживущий ключ отозван
        self.svc.revoke_status = {}
        conn.refresh_token = None
        self.assertTrue(oa.revoke(conn, self.t))  # refresh нет: решает access
        self.svc.revoke_status = {"access_token": 500}
        self.assertFalse(oa.revoke(conn, self.t))

    def test_revoke_refresh_network_failure_is_false(self) -> None:
        conn = self.login()
        with mock.patch.object(dh, "request", side_effect=dh.NetError("down")):
            self.assertFalse(oa.revoke(conn, self.t))

    def test_revoke_failures_are_false(self) -> None:
        conn = self.login()
        conn.revocation_endpoint = None
        self.assertFalse(oa.revoke(conn, self.t))
        conn.revocation_endpoint = "https://evil.test/revoke"
        self.assertFalse(oa.revoke(conn, self.t))
        self.assertEqual(self.svc.revoked, [])
        conn.revocation_endpoint = "https://mcp.test/revoke"
        self.svc.stop()
        self.assertFalse(oa.revoke(conn, self.t))


if __name__ == "__main__":
    unittest.main()
