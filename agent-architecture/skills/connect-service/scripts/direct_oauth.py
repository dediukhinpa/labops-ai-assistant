#!/usr/bin/env python3
"""OAuth 2.1 для прямого подключения MCP-сервиса: метаданные, регистрация, PKCE, обмен (R2, R8).

Доверие строится только на закреплённых в каталоге значениях (``DirectService``): издатель,
ресурс и список доменов. Метаданные берутся по закреплённому издателю, поле ``issuer`` в них
обязано совпасть ТОЧНО, все адреса (authorization, token, registration, revocation) - https и
домен из ``hosts``. Тексты ошибок не содержат тел ответов, кодов ошибок сервера и ключей.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import direct_http
from direct_http import NetError, Transport
from direct_store import Connection, Store

LOG = logging.getLogger("direct_oauth")

CLIENT_NAME = "Personal assistant"
S256 = "S256"
STATE_BYTES = 32            # 256 бит (требование: не меньше 128)
VERIFIER_BYTES = 64         # 86 символов, в пределах 43..128 из RFC 7636
MAX_CODE_LEN = 4096
HTTP_OK_MIN, HTTP_OK_MAX = 200, 299
HTTP_SERVER_ERROR_MIN = 500
HTTP_TOO_MANY = 429
JSON_HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}
FORM_HEADERS = {"Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json"}
METHOD_NONE, METHOD_POST, METHOD_BASIC = "none", "client_secret_post", "client_secret_basic"
KNOWN_METHODS = (METHOD_NONE, METHOD_POST, METHOD_BASIC)
REJECT_CODES = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})
# Отказ обновления с другим кодом - тоже отказ, кроме явно временных.
TEMPORARY_CODES = frozenset({"temporarily_unavailable", "server_error", "slow_down"})
HTTP_REJECT_STATUSES = frozenset({400, 401})
DECLINE_CODE = "access_denied"
CLIENT_REJECT_CODE = "invalid_client"
# Секрет клиента, истекающий раньше, чем через сутки, не используем (И3).
SECRET_EXPIRY_MARGIN_S = 86400.0


class OAuthError(Exception):
    """Ошибка входа; текст безопасен для показа."""


class Declined(OAuthError):
    """Человек отказал в доступе на странице сервиса."""


class CallbackRejected(OAuthError):
    """Возврат не принят (чужой state, нет iss, дубли параметров и т. п.)."""


class TokenRejected(OAuthError):
    """Сервис отверг refresh token или клиента: подключение мертво, нужна новая ссылка."""


class ClientRejected(TokenRejected):
    """Сервис не признаёт нашего клиента (``invalid_client``): регистрация мертва."""


@dataclass(frozen=True)
class DirectService:
    """Закреплённое описание сервиса из блока ``direct`` каталога."""

    key: str
    issuer: str
    resource: str
    hosts: tuple[str, ...]
    scopes: tuple[str, ...] = ()
    needs_hostname: bool = False
    name: str = ""
    address: str = ""


@dataclass
class Meta:
    """Проверенные метаданные сервера авторизации."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str
    revocation_endpoint: str | None
    auth_methods: list[str]
    iss_supported: bool


@dataclass
class Registration:
    """Регистрация клиента на данный адрес возврата."""

    client_id: str
    client_secret: str | None
    auth_method: str
    redirect_uri: str
    store: Store | None = field(default=None, repr=False, compare=False)

    def __repr__(self) -> str:
        """Без секрета."""
        return f"Registration(method={self.auth_method!r})"


@dataclass
class Flow:
    """Один вход человека: одноразовые state и verifier."""

    key: str
    issuer: str
    redirect_uri: str
    state: str
    verifier: str
    iss_required: bool
    used: bool = field(default=False)

    @property
    def challenge(self) -> str:
        """code_challenge по S256."""
        digest = hashlib.sha256(self.verifier.encode("ascii")).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    def __repr__(self) -> str:
        """Без state и verifier."""
        return f"Flow(key={self.key!r}, used={self.used})"


def load_direct(source: Mapping[str, Any] | Path | str, key: str | None = None) -> DirectService:
    """Описание прямого пути из записи каталога или из файла каталога.

    Args:
        source: запись каталога (словарь с блоком ``direct``) либо путь к claude_services.json.
        key: для файла - ``direct.key`` нужной записи.

    Raises:
        OAuthError: блока нет, он неполон или небезопасен.
    """
    entry: Any = source
    if isinstance(source, (str, Path)):
        try:
            data = json.loads(Path(source).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise OAuthError("не читается каталог сервисов") from error
        found = [e for e in data if isinstance(e, dict)
                 and isinstance(e.get("direct"), dict) and e["direct"].get("key") == key]
        if not found:
            raise OAuthError("сервис не поддерживает прямое подключение")
        entry = found[0]
    block = entry.get("direct") if isinstance(entry, Mapping) else None
    if not isinstance(block, Mapping):
        raise OAuthError("сервис не поддерживает прямое подключение")
    hosts = block.get("hosts")
    scopes = block.get("scopes") or []
    try:
        svc = DirectService(
            key=str(block["key"]), issuer=str(block["issuer"]),
            resource=str(block["resource"]),
            hosts=tuple(str(h).lower() for h in hosts),  # type: ignore[union-attr]
            scopes=tuple(str(s) for s in scopes), needs_hostname=bool(block.get("needs_hostname")),
            name=str(entry.get("name", "")),
            address=str(entry.get("address") or block["resource"]))
    except (KeyError, TypeError) as error:
        raise OAuthError("неполное описание прямого подключения") from error
    from direct_store import check_key
    check_key(svc.key)
    if not svc.hosts:
        raise OAuthError("не заданы домены сервиса")
    for url in (svc.issuer, svc.resource, svc.address):
        _check_endpoint(url, svc.hosts)
    return svc


def _check_endpoint(url: Any, hosts: Iterable[str]) -> str:
    """https, домен из списка, без userinfo и чужого порта."""
    if not isinstance(url, str):
        raise OAuthError("недопустимый адрес сервиса")
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError as error:
        raise OAuthError("недопустимый адрес сервиса") from error
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or "@" in parts.netloc or port not in (None, 443)
            or host not in {h.lower() for h in hosts} or parts.fragment):
        raise OAuthError("адрес сервиса не прошёл проверку")
    return url


def _get_json(url: str, hosts: Iterable[str], transport: Transport | None) -> tuple[int, Any]:
    """GET JSON: (статус, объект или None)."""
    resp = direct_http.request("GET", url, hosts, {"Accept": "application/json"},
                               transport=transport)
    return resp.status, _parse(resp.body)


def _parse(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def metadata_urls(issuer: str) -> list[str]:
    """Адреса well-known по RFC 8414 (путь вставляется после well-known), затем OIDC."""
    parts = urlsplit(issuer)
    base = f"https://{parts.netloc}"
    path = parts.path.rstrip("/")
    urls = [f"{base}/.well-known/oauth-authorization-server{path}",
            f"{base}/.well-known/openid-configuration{path}"]
    if path:
        urls.append(f"{base}{path}/.well-known/openid-configuration")
    return urls


def discover(svc: DirectService, transport: Transport | None = None) -> Meta:
    """Метаданные сервера авторизации по закреплённому издателю (R2, R8).

    Raises:
        OAuthError: издатель не совпал, нет S256, чужой домен у endpoint и т. п.
        NetError: сбой сети.
    """
    data: Any = None
    for url in metadata_urls(svc.issuer):
        status, data = _get_json(url, svc.hosts, transport)
        if HTTP_OK_MIN <= status <= HTTP_OK_MAX and isinstance(data, dict):
            break
        data = None
    if not isinstance(data, dict):
        raise OAuthError("метаданные сервиса недоступны")
    if data.get("issuer") != svc.issuer:  # точное сравнение, без нормализации слэша
        raise OAuthError("издатель в метаданных не совпал с закреплённым")
    ends = {}
    for name in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        ends[name] = _check_endpoint(data.get(name), svc.hosts)
    revocation = data.get("revocation_endpoint")
    try:
        revocation = _check_endpoint(revocation, svc.hosts) if revocation else None
    except OAuthError:
        revocation = None  # отзыв необязателен; чужой адрес просто не используем
    methods = data.get("code_challenge_methods_supported")
    if not isinstance(methods, list) or S256 not in methods:
        raise OAuthError("сервис не поддерживает PKCE S256")
    for name, need in (("response_types_supported", "code"),
                       ("grant_types_supported", "authorization_code")):
        listed = data.get(name)
        if listed is not None and (not isinstance(listed, list) or need not in listed):
            raise OAuthError("сервис не поддерживает нужный способ входа")
    declared = data.get("token_endpoint_auth_methods_supported")
    auth_methods = [m for m in declared if isinstance(m, str)] if isinstance(declared, list) \
        else []
    return Meta(issuer=svc.issuer, revocation_endpoint=revocation, auth_methods=auth_methods,
                iss_supported=data.get("authorization_response_iss_parameter_supported") is True,
                **ends)


def _request_method(meta: Meta) -> str:
    """Способ клиента, который просим: none, если объявлен (или ничего не объявлено)."""
    if not meta.auth_methods or METHOD_NONE in meta.auth_methods:
        return METHOD_NONE
    for method in (METHOD_POST, METHOD_BASIC):
        if method in meta.auth_methods:
            return method
    raise OAuthError("сервис не поддерживает подходящий способ входа клиента")


def register(svc: DirectService, meta: Meta, redirect_uri: str, store: Store,
             transport: Transport | None = None) -> Registration:
    """Регистрация клиента (RFC 7591) один раз на сервис и адрес возврата.

    Принимается то, что реально вернул сервер (например, секрет вместо ``none``).
    """
    saved = store.load_client(svc.key, redirect_uri)
    if saved and saved.get("issuer") == svc.issuer and not _secret_expiring(saved):
        try:
            return Registration(saved["client_id"], saved.get("client_secret"),
                                saved["auth_method"], redirect_uri, store)
        except KeyError:
            pass
    asked = _request_method(meta)
    payload: dict[str, Any] = {
        "client_name": CLIENT_NAME, "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": asked}
    if svc.scopes:
        payload["scope"] = " ".join(svc.scopes)
    resp = direct_http.request("POST", meta.registration_endpoint, svc.hosts, JSON_HEADERS,
                               json.dumps(payload).encode(), transport=transport)
    data = _parse(resp.body)
    if not (HTTP_OK_MIN <= resp.status <= HTTP_OK_MAX) or not isinstance(data, dict):
        raise OAuthError("сервис отклонил регистрацию")
    client_id, secret = data.get("client_id"), data.get("client_secret") or None
    uris = data.get("redirect_uris")
    if not isinstance(client_id, str) or not client_id:
        raise OAuthError("сервис не выдал идентификатор клиента")
    if not isinstance(uris, list) or redirect_uri not in uris:
        raise OAuthError("сервис не принял наш адрес возврата")
    if secret is not None and not isinstance(secret, str):
        raise OAuthError("некорректный ответ регистрации")
    method = data.get("token_endpoint_auth_method")
    if method is None:
        # Сервер не назвал способ: при секрете берём то, что просили, иначе basic (RFC 7591).
        method = METHOD_NONE if secret is None else (
            asked if asked != METHOD_NONE else METHOD_BASIC)
    if method not in KNOWN_METHODS or (method != METHOD_NONE and not secret):
        raise OAuthError("сервис выбрал неподдерживаемый способ входа клиента")
    reg = Registration(client_id, secret, method, redirect_uri, store)
    record: dict[str, Any] = {
        "issuer": svc.issuer, "client_id": client_id, "client_secret": secret,
        "auth_method": method, "created_at": time.time()}
    expires = data.get("client_secret_expires_at")
    if isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires > 0:
        record["secret_expires_at"] = float(expires)
    store.save_client(svc.key, redirect_uri, record)
    return reg


def _secret_expiring(saved: dict[str, Any]) -> bool:
    """Секрет сохранённой регистрации истёк или истекает в ближайшие сутки (0 - бессрочный)."""
    expires = saved.get("secret_expires_at")
    return isinstance(expires, (int, float)) and expires - time.time() < SECRET_EXPIRY_MARGIN_S


def forget_registration(svc: DirectService, meta: Meta, redirect_uri: str, store: Store) -> None:
    """Забывает регистрацию клиента на этот адрес возврата: следующий вход зарегистрирует заново.

    Нужна, когда вход не состоялся по неизвестной причине (например, 30 минут тишины) и
    регистрация могла оказаться негодной. ``meta`` оставлен для единообразия вызова.
    """
    del meta
    store.drop_client(svc.key, redirect_uri)


def new_flow(svc: DirectService, meta: Meta, redirect_uri: str) -> Flow:
    """Новый вход: случайные state (256 бит) и verifier."""
    return Flow(key=svc.key, issuer=svc.issuer, redirect_uri=redirect_uri,
                state=secrets.token_urlsafe(STATE_BYTES),
                verifier=secrets.token_urlsafe(VERIFIER_BYTES), iss_required=meta.iss_supported)


def authorize_url(svc: DirectService, meta: Meta, reg: Registration, flow: Flow) -> str:
    """Ссылка для человека; уже имеющийся query у endpoint сохраняется."""
    parts = urlsplit(meta.authorization_endpoint)
    ours = [("response_type", "code"), ("client_id", reg.client_id),
            ("redirect_uri", flow.redirect_uri), ("code_challenge", flow.challenge),
            ("code_challenge_method", S256), ("state", flow.state), ("resource", svc.resource)]
    if svc.scopes:
        ours.append(("scope", " ".join(svc.scopes)))
    names = {n for n, _ in ours}
    kept = [(n, v) for n, v in parse_qsl(parts.query, keep_blank_values=True) if n not in names]
    query = urlencode(kept + ours, quote_via=quote)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _normalize(params: Mapping[str, Any] | Iterable[tuple[str, str]]) -> dict[str, str]:
    """Параметры в словарь; повтор любого имени - отказ."""
    pairs: list[tuple[str, str]] = []
    if isinstance(params, Mapping):
        for name, value in params.items():
            values = list(value) if isinstance(value, (list, tuple)) else [value]
            pairs.extend((str(name), str(v)) for v in values)
    else:
        pairs = [(str(n), str(v)) for n, v in params]
    out: dict[str, str] = {}
    for name, value in pairs:
        if name in out:
            raise CallbackRejected("повторяющиеся параметры")
        out[name] = value
    return out


def check_callback(params: Mapping[str, Any] | Iterable[tuple[str, str]], flow: Flow) -> str:
    """Проверяет возврат человека и отдаёт код авторизации.

    Args:
        params: параметры запроса: словарь (значение - строка или список) или пары.
        flow: ожидаемый вход; становится использованным после совпавшего ``state``.

    Raises:
        Declined: человек отказал (``error=access_denied``).
        CallbackRejected: любой другой дефект возврата.
    """
    got = _normalize(params)
    state = got.get("state", "")
    if not hmac.compare_digest(state.encode("utf-8"), flow.state.encode("utf-8")):
        raise CallbackRejected("неверный state")
    if flow.used:
        raise CallbackRejected("возврат уже использован")
    flow.used = True
    iss = got.get("iss")
    if iss is None and flow.iss_required:
        raise CallbackRejected("нет iss при объявленной поддержке")
    if iss is not None and iss != flow.issuer:
        raise CallbackRejected("iss не совпал с издателем")
    if "error" in got:
        if got["error"] == DECLINE_CODE:
            raise Declined("человек отказал в доступе")
        raise CallbackRejected("сервис вернул ошибку")
    code = got.get("code", "")
    if not code or len(code) > MAX_CODE_LEN:
        raise CallbackRejected("нет кода авторизации")
    return code


def _client_auth(method: str, client_id: str, secret: str | None,
                 form: dict[str, str]) -> dict[str, str]:
    """Добавляет аутентификацию клиента: в форму или в заголовок."""
    headers = dict(FORM_HEADERS)
    form["client_id"] = client_id
    if method == METHOD_POST and secret:
        form["client_secret"] = secret
    elif method == METHOD_BASIC and secret:
        raw = f"{quote(client_id, safe='')}:{quote(secret, safe='')}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
    return headers


def _token_call(url: str, hosts: Iterable[str], form: dict[str, str], method: str,
                client_id: str, secret: str | None, transport: Transport | None) -> Any:
    """POST на token endpoint: объект ответа или исключение (без тел и кодов в тексте)."""
    headers = _client_auth(method, client_id, secret, form)
    resp = direct_http.request("POST", url, hosts, headers, urlencode(form).encode(),
                               transport=transport)
    data = _parse(resp.body)
    if HTTP_OK_MIN <= resp.status <= HTTP_OK_MAX:
        if not isinstance(data, dict):
            raise OAuthError("некорректный ответ сервиса")
        return data
    code = data.get("error") if isinstance(data, dict) else None
    refused = (form.get("grant_type") == "refresh_token" and isinstance(code, str)
               and resp.status in HTTP_REJECT_STATUSES and code not in TEMPORARY_CODES)
    if code == CLIENT_REJECT_CODE:
        raise ClientRejected("сервис не признаёт клиента")
    if code in REJECT_CODES or refused:
        raise TokenRejected("сервис отверг подключение")
    if resp.status >= HTTP_SERVER_ERROR_MIN or resp.status == HTTP_TOO_MANY:
        raise NetError("сервис временно недоступен")
    raise OAuthError("сервис отклонил запрос")


def _tokens(data: dict[str, Any], old: Connection | None) -> dict[str, Any]:
    """Проверенные поля из ответа токена: access, refresh, срок, scope."""
    access = data.get("access_token")
    if not isinstance(access, str) or not access:
        raise OAuthError("в ответе нет ключа доступа")
    if str(data.get("token_type", "")).lower() != "bearer":
        raise OAuthError("неподдерживаемый тип ключа")
    refresh = data.get("refresh_token")
    if refresh is not None and (not isinstance(refresh, str) or not refresh):
        raise OAuthError("некорректный ответ сервиса")
    expires_in = data.get("expires_in")
    expires_at: float | None = None
    if expires_in is not None:
        if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) \
                or expires_in <= 0:
            raise OAuthError("некорректный срок ключа")
        expires_at = time.time() + float(expires_in)
    scope = data.get("scope")
    return {"access_token": access,
            "refresh_token": refresh if refresh else (old.refresh_token if old else None),
            "expires_at": expires_at,
            "scope": scope if isinstance(scope, str) else (old.scope if old else "")}


def exchange(svc: DirectService, meta: Meta, reg: Registration, flow: Flow, code: str,
             transport: Transport | None = None) -> Connection:
    """Обмен кода на ключи (PKCE verifier и resource передаются); готовое подключение."""
    form = {"grant_type": "authorization_code", "code": code,
            "redirect_uri": flow.redirect_uri, "code_verifier": flow.verifier,
            "resource": svc.resource}
    try:
        data = _token_call(meta.token_endpoint, svc.hosts, form, reg.auth_method,
                           reg.client_id, reg.client_secret, transport)
    except ClientRejected:
        if reg.store is not None:  # сервис забыл клиента: в следующий раз регистрируемся заново
            reg.store.drop_client(svc.key, reg.redirect_uri)
        raise
    return Connection(
        key=svc.key, issuer=svc.issuer, resource=svc.resource, address=svc.address,
        hosts=list(svc.hosts),
        token_endpoint=meta.token_endpoint, revocation_endpoint=meta.revocation_endpoint,
        client_id=reg.client_id, client_secret=reg.client_secret, auth_method=reg.auth_method,
        redirect_uri=flow.redirect_uri, **_tokens(data, None))


def refresh(conn: Connection, transport: Transport | None = None) -> Connection:
    """Обновление ключа; возвращает новый объект (не сохраняет).

    Raises:
        TokenRejected: invalid_grant / invalid_client / unauthorized_client.
        NetError: сбой сети или временная ошибка сервиса.
    """
    if not conn.refresh_token:
        raise TokenRejected("нет refresh token")
    _check_endpoint(conn.token_endpoint, conn.hosts)
    form = {"grant_type": "refresh_token", "refresh_token": conn.refresh_token,
            "resource": conn.resource}
    data = _token_call(conn.token_endpoint, conn.hosts, form, conn.auth_method, conn.client_id,
                       conn.client_secret, transport)
    return replace(conn, **_tokens(data, conn))


def revoke(conn: Connection, transport: Transport | None = None) -> bool:
    """Отзыв ключей по RFC 7009: сначала refresh token, потом access. Истина - отозвано.

    Любой сбой даёт False (вызывающий удаляет файл и говорит об этом прямо).
    """
    if not conn.revocation_endpoint:
        return False
    tokens = [(conn.refresh_token, "refresh_token"), (conn.access_token, "access_token")]
    # Успех определяет долгоживущий ключ: пока refresh token жив у сервиса, отозванный
    # access token ничего не значит (R9). Access учитываем только если refresh token нет.
    refresh_done: bool | None = None
    access_done = False
    try:
        _check_endpoint(conn.revocation_endpoint, conn.hosts)
        for token, hint in tokens:
            if not token:
                continue
            form = {"token": token, "token_type_hint": hint}
            headers = _client_auth(conn.auth_method, conn.client_id, conn.client_secret, form)
            resp = direct_http.request("POST", conn.revocation_endpoint, conn.hosts, headers,
                                       urlencode(form).encode(), transport=transport)
            accepted = HTTP_OK_MIN <= resp.status <= HTTP_OK_MAX
            if hint == "refresh_token":
                refresh_done = accepted
            else:
                access_done = accepted
    except (OAuthError, NetError):
        LOG.warning("отзыв ключа не удался: %s", conn.key)
        if conn.refresh_token and refresh_done is None:
            refresh_done = False
    if conn.refresh_token:
        return bool(refresh_done)
    return access_done
