#!/usr/bin/env python3
"""Мост MCP: один stdio-сервер ``connect`` на агента, ходит к сервисам напрямую (R6, R7, R8).

    python3 direct_bridge.py --workspace <рабочая папка агента> --lab <корень роя>

Вниз (к харнесу claude/codex) - MCP по строкам JSON-RPC. Вверх (к сервисам) - streamable HTTP
MCP через ``direct_http``. Ключи читаются из файлов хранилища при каждом запросе и обновляются
там же; ни в настройках харнеса, ни в окружении, ни в argv, ни в журнале их нет.

* ``initialize`` отвечает мгновенно, без сети; ``tools/list`` - из кэша на диске, а обновление
  идёт в фоне (при отличии - ``notifications/tools/list_changed``);
* инструменты всех подключений (свои и общие) называются ``<key>__<tool>``: символы вне
  ``[A-Za-z0-9_-]`` заменены, длина <= 50, при замене или обрезке добавляется хэш;
* раз в 2 с мост смотрит на папки подключений и сообщает ``list_changed``;
* ``tools/call`` при сбое сети не повторяется НИКОГДА (пометка ``readOnlyHint`` приходит от
  сервиса и не повод); повторы только при 401 (один раз, с новым ключом) и при потерянной
  сессии (404, одна новая сессия) - в обоих случаях сервис явно отказал до выполнения;
* описания инструментов сервиса - недоверенные данные: белый список полей, пределы размера,
  удаление управляющих и невидимых символов (``sanitize_tool``); ответы вызовов не меняются;
* подключения через своё приложение человека (``kind == "app"``): у Meta нет MCP-сервера, поэтому
  инструменты берутся из ``direct_apps.tools`` (без сети), а ``tools/call`` - это один GET через
  ``direct_apps.call``; при 401 (``Unauthorized``) ровно один повтор с новым ключом;
* умершее подключение: агент получает ``isError`` с просьбой сообщить человеку ОДИН раз.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import logging
import math
import os
import re
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any, TextIO

import direct_http
from direct_http import NetError, Transport
from direct_store import KIND_APP, Expired, NotConnected, Store

LOG = logging.getLogger("direct_bridge")

SERVER_NAME, SERVER_VERSION = "connect", "1"
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
LATEST_PROTOCOL = "2025-06-18"
MAX_NAME_LEN = 50
HASH_LEN = 8
NAME_BAD_RE = re.compile(r"[^A-Za-z0-9_-]")
NAME_SEP = "__"
POLL_S = 2.0
REFRESH_EVERY_S = 600.0
RETRY_AFTER_FAIL_S = 30.0
MAX_PARALLEL = 16
MAX_PAGES = 20
QUEUE_POLL_S = 0.2           # как часто ждущий места вызов проверяет отмену
MAX_TOOLS_PER_SERVICE = 300
MAX_DESCRIPTION = 16_000     # символов; длиннее - обрезаем
MAX_TOOL_BYTES = 64 * 1024   # весь инструмент; больше - пропускаем
MAX_SERVICE_BYTES = 1024 * 1024  # все инструменты одного сервиса; дальше - пропускаем
MAX_SCHEMA_DEPTH = 40
TOOL_FIELDS = ("title", "description", "outputSchema", "annotations")
BOOL_HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
KEEP_CONTROL = "\n\t"
STRIP_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co"})
# Значения под этими ключами - идентификаторы: чистить их нельзя (разойдутся с именами
# свойств), поэтому инструмент с невидимыми символами там пропускается целиком.
IDENTIFIER_KEYS = frozenset({"enum", "const", "required"})
INIT_TIMEOUT_S, LIST_TIMEOUT_S, CALL_TIMEOUT_S = 20.0, 30.0, 300.0
REPLY_TIMEOUT_S = 10.0
LIST_MAX_BYTES, CALL_MAX_BYTES = 8 * 1024 * 1024, 32 * 1024 * 1024
MAX_ERROR_TEXT = 500
HTTP_OK_MIN, HTTP_OK_MAX = 200, 299
HTTP_ACCEPTED, HTTP_NO_CONTENT = 202, 204
HTTP_UNAUTHORIZED, HTTP_NOT_FOUND = 401, 404
ERR_PARSE, ERR_INVALID_PARAMS, ERR_METHOD, ERR_INTERNAL = -32700, -32602, -32601, -32603
ACCEPT = "application/json, text/event-stream"

EXPIRED_FIRST = (
    "The connection to {key} is no longer valid: the service rejected the saved access (the "
    "person may have revoked it, or it expired). Tell the person about this ONCE, in plain "
    "words, and offer to send a new connection link using the connect-service skill. Do not "
    "retry this tool and do not repeat this notice in later turns.")
EXPIRED_AGAIN = (
    "The connection to {key} is still expired and the person has already been told. Do not "
    "repeat the notice; wait until they ask for a new connection link.")
UNREACHABLE = ("The service {key} could not be reached or did not answer in time. The call was "
               "not repeated, so it may or may not have been executed; check before retrying.")
REMOVED = "The connection to {key} no longer exists."
UPSTREAM_FAILED = "The service {key} refused the request or answered with an error."


class UpstreamError(Exception):
    """Сервис ответил не так, как ожидалось; текст безопасен для агента."""


class Cancelled(Exception):
    """Вызов отменён клиентом."""


class BadTool(Exception):
    """Инструмент сервиса негоден или опасен: в список для агента не попадает."""


def has_hidden(text: str) -> bool:
    """Есть управляющие (кроме перевода строки и табуляции) или невидимые символы."""
    return any(ch not in KEEP_CONTROL and unicodedata.category(ch) in STRIP_CATEGORIES
               for ch in text)


def clean_text(text: str) -> str:
    """Убирает управляющие и невидимые символы (категории Cc кроме \\n и \\t, Cf, Cs, Co)."""
    return "".join(ch for ch in text
                   if ch in KEEP_CONTROL or unicodedata.category(ch) not in STRIP_CATEGORIES)


def clean_schema(node: Any, depth: int = 0, identifier: bool = False) -> Any:
    """Копия схемы без невидимых символов в строках.

    Ключи словарей и значения под ``enum``/``const``/``required`` не правятся: невидимый
    символ там - повод пропустить инструмент (``BadTool``).
    """
    if depth > MAX_SCHEMA_DEPTH:
        raise BadTool("schema too deep")
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for name, value in node.items():
            if not isinstance(name, str) or has_hidden(name):
                raise BadTool("hidden characters in a key")
            out[name] = clean_schema(value, depth + 1, identifier or name in IDENTIFIER_KEYS)
        return out
    if isinstance(node, list):
        return [clean_schema(item, depth + 1, identifier) for item in node]
    if isinstance(node, str):
        if identifier:
            if has_hidden(node):
                raise BadTool("hidden characters in an identifier")
            return node
        return clean_text(node)
    if isinstance(node, float) and not math.isfinite(node):
        raise BadTool("number is not finite")  # в JSON такого нет: испортило бы весь ответ
    if node is None or isinstance(node, (bool, int, float)):
        return node
    raise BadTool("unexpected value in schema")


def json_size(value: Any) -> int:
    """Размер JSON в байтах UTF-8 (одиночный суррогат в имени не роняет подсчёт)."""
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8", "surrogatepass"))


def object_schema(schema: Any) -> dict[str, Any]:
    """Проверенная схема объекта: такая, какую клиенты MCP не отвергнут.

    Клиент отвергает ВЕСЬ список из-за одной неверной схемы, поэтому проверяем и вложенное:
    ``properties`` - объект объектов, ``required`` - список строк. ``true`` как схема свойства
    («любое значение») допустимо в JSON Schema и заменяется на равнозначное ``{}``.
    """
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise BadTool("schema is not an object")
    if json_size(schema) > MAX_TOOL_BYTES:  # до очистки: она дороже
        raise BadTool("schema too large")
    out: dict[str, Any] = clean_schema(schema)
    if "properties" in out:
        if not isinstance(out["properties"], dict):
            raise BadTool("properties is not an object")
        props = {name: {} if value is True else value
                 for name, value in out["properties"].items()}
        if not all(isinstance(value, dict) for value in props.values()):
            raise BadTool("property schema is not an object")
        out["properties"] = props
    if "required" in out and not (isinstance(out["required"], list)
                                  and all(isinstance(n, str) for n in out["required"])):
        raise BadTool("required is not a list of names")
    return out


def short_text(text: str) -> str:
    """Очищенный текст не длиннее предела; лишнее отрезается ДО очистки (она дороже)."""
    return clean_text(text[:2 * MAX_DESCRIPTION])[:MAX_DESCRIPTION]


def sanitize_tools(raw: list[Any], key: str) -> list[dict[str, Any]]:
    """Список сервиса -> безопасный список для кэша: негодное и лишнее пропускается."""
    kept: list[dict[str, Any]] = []
    total = 0
    for tool in raw:
        if len(kept) >= MAX_TOOLS_PER_SERVICE:
            break
        try:
            clean = sanitize_tool(tool)
        except (BadTool, RecursionError):
            continue
        size = json_size(clean)
        if total + size > MAX_SERVICE_BYTES:
            continue
        total += size
        kept.append(clean)
    if len(kept) < len(raw):
        LOG.warning("инструменты %s: пропущено %d из %d", key, len(raw) - len(kept), len(raw))
    return kept


def sanitize_tool(tool: Any) -> dict[str, Any]:
    """Инструмент сервиса -> безопасный словарь для агента (белый список полей).

    Raises:
        BadTool: нет имени или ``inputSchema``-объекта, невидимые символы в идентификаторах,
            слишком глубокая схема или инструмент больше ``MAX_TOOL_BYTES``.
    """
    if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]:
        raise BadTool("no name")
    out: dict[str, Any] = {"name": tool["name"],
                           "inputSchema": object_schema(tool.get("inputSchema"))}
    for field_name in ("title", "description"):
        value = tool.get(field_name)
        if isinstance(value, str):
            out[field_name] = short_text(value)
    if "outputSchema" in tool:
        try:
            out["outputSchema"] = object_schema(tool["outputSchema"])
        except BadTool:
            pass  # описание ответа необязательно: без него инструмент работает
    notes = tool.get("annotations")
    if isinstance(notes, dict):
        kept: dict[str, Any] = {h: notes[h] for h in BOOL_HINTS if isinstance(notes.get(h), bool)}
        if isinstance(notes.get("title"), str):
            kept["title"] = short_text(notes["title"])
        if kept:
            out["annotations"] = kept
    if json_size(out) > MAX_TOOL_BYTES:
        raise BadTool("tool too large")
    return out


def public_name(key: str, tool: str, used: set[str]) -> str:
    """Имя инструмента для агента: ``<key>__<tool>``, только [A-Za-z0-9_-], не длиннее 50.

    Если имя пришлось менять или обрезать, в конец добавляется хэш исходного имени; имена не
    повторяются (при столкновении хэш пересчитывается).
    """
    raw = f"{key}{NAME_SEP}{tool}"
    clean = NAME_BAD_RE.sub("_", raw)
    name = clean
    salt = 0
    while True:
        if clean != raw or len(clean) > MAX_NAME_LEN or salt:
            seed = f"{raw}#{salt}".encode("utf-8", "surrogatepass")
            digest = hashlib.sha256(seed).hexdigest()[:HASH_LEN]
            name = f"{clean[:MAX_NAME_LEN - HASH_LEN - 1]}_{digest}"
        if name not in used:
            used.add(name)
            return name
        salt += 1


def error_obj(code: int, message: str) -> dict[str, Any]:
    """Объект ошибки JSON-RPC."""
    return {"code": code, "message": message}


def text_result(text: str, is_error: bool = True) -> dict[str, Any]:
    """Результат вызова инструмента с одним текстом."""
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


class CallState:
    """Состояние одного исходящего вызова: отмена и открытый поток."""

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.upstream_id: int | None = None
        self.key = ""
        self._stream: direct_http.Stream | None = None
        self._lock = threading.Lock()

    def attach(self, stream: direct_http.Stream) -> None:
        """Запоминает открытый поток; если уже отменено - закрывает."""
        with self._lock:
            self._stream = stream
            if self.cancelled.is_set():
                stream.close()

    def cancel(self) -> None:
        """Отмена: оборвать сокеты потока. Закрывает его сам читающий поток (иначе - замок)."""
        with self._lock:
            self.cancelled.set()
            if self._stream is not None:
                self._stream.abort()


class Upstream:
    """Сессия streamable HTTP MCP с одним подключением."""

    def __init__(self, store: Store, key: str, transport: Transport | None) -> None:
        self.store, self.key, self.transport = store, key, transport
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self.session_id: str | None = None
        self.protocol = LATEST_PROTOCOL
        self.ready = False

    # --- низкий уровень ------------------------------------------------------------------
    def _headers(self, token: str, with_session: bool) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "Accept": ACCEPT}
        if with_session:
            headers["MCP-Protocol-Version"] = self.protocol
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
        return headers

    def _post(self, payload: dict[str, Any], rid: int | None, timeout: float, max_bytes: int,
              state: CallState | None, on_notice: Callable[[dict[str, Any]], None] | None,
              with_session: bool = True, retry_session: bool = True
              ) -> dict[str, Any] | None:
        """Один POST; 401 и потерянная сессия повторяются по разу. Ответ-сообщение или None.

        ``retry_session=False`` нужен для ``notifications/initialized``: его шлёт
        ``ensure_session`` под замком сессии, а восстановление сессии берёт тот же замок.
        """
        token = self.store.access_token(self.key)
        retried_auth = retried_session = False
        body = json.dumps(payload).encode()
        while True:
            if state is not None and state.cancelled.is_set():
                raise Cancelled
            conn = self.store.get(self.key)
            if conn is None:
                raise NotConnected("подключение не найдено")
            used_session = self.session_id
            stream = direct_http.open_stream(
                "POST", conn.endpoint, conn.hosts, self._headers(token, with_session), body,
                timeout, max_bytes, self.transport)
            if state is not None:
                state.attach(stream)
            try:
                status = stream.status
                if status == HTTP_UNAUTHORIZED and not retried_auth:
                    retried_auth = True
                    stream.close()
                    token = self.store.access_token(self.key, rejected=token)
                    continue
                if (status == HTTP_NOT_FOUND and used_session and with_session
                        and retry_session and not retried_session):
                    retried_session = True
                    stream.close()
                    self._drop_session(used_session)
                    self.ensure_session()
                    continue
                if status in (HTTP_ACCEPTED, HTTP_NO_CONTENT):
                    return None
                if not HTTP_OK_MIN <= status <= HTTP_OK_MAX:
                    raise UpstreamError("service returned an error status")
                if rid is None:
                    return None
                return self._read(stream, rid, token, state, on_notice, with_session)
            except NetError:
                if state is not None and state.cancelled.is_set():
                    raise Cancelled from None
                raise
            finally:
                stream.close()

    def _read(self, stream: direct_http.Stream, rid: int, token: str, state: CallState | None,
              on_notice: Callable[[dict[str, Any]], None] | None,
              with_session: bool) -> dict[str, Any]:
        """Читает ответ (JSON или SSE) до сообщения с нашим id."""
        ctype = stream.headers.get("content-type", "").lower()
        if "text/event-stream" in ctype:
            messages = self._sse_messages(stream)
        else:
            messages = iter(self._json_messages(stream.read()))
        for msg in messages:
            if "method" in msg:
                self._server_message(msg, token, on_notice, with_session)
            elif msg.get("id") == rid and ("result" in msg or "error" in msg):
                return msg
        raise UpstreamError("service ended the response without an answer")

    @staticmethod
    def _json_messages(body: bytes) -> list[dict[str, Any]]:
        """Тело JSON: одно сообщение или пакет."""
        try:
            data = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError) as error:
            raise UpstreamError("service sent an unreadable answer") from error
        items = data if isinstance(data, list) else [data]
        return [m for m in items if isinstance(m, dict)]

    def _sse_messages(self, stream: direct_http.Stream) -> Iterable[dict[str, Any]]:
        """Сообщения из SSE: события собираются из строк ``data:``."""
        data: list[str] = []
        while True:
            raw = stream.readline()
            if not raw:
                line = ""
                eof = True
            else:
                line, eof = raw.decode("utf-8", "replace").rstrip("\r\n"), False
            if line.startswith("data:"):
                data.append(line[5:].removeprefix(" "))
            elif not line and data:
                payload, data = "\n".join(data), []
                yield from self._json_messages(payload.encode("utf-8"))
            if eof:
                return

    def _server_message(self, msg: dict[str, Any], token: str,
                        on_notice: Callable[[dict[str, Any]], None] | None,
                        with_session: bool) -> None:
        """Запрос сервера - ответ -32601 отдельным POST; уведомление - наверх."""
        if "id" in msg:
            reply = {"jsonrpc": "2.0", "id": msg["id"],
                     "error": error_obj(ERR_METHOD, "Method not found")}
            conn = self.store.get(self.key)
            if conn is None:
                return
            try:
                with direct_http.open_stream(
                        "POST", conn.endpoint, conn.hosts, self._headers(token, with_session),
                        json.dumps(reply).encode(), REPLY_TIMEOUT_S, LIST_MAX_BYTES,
                        self.transport) as answer:
                    answer.read()
            except NetError:
                LOG.warning("не удалось ответить на запрос сервиса: %s", self.key)
        elif on_notice is not None and msg.get("method") == "notifications/progress":
            on_notice(msg)

    # --- сессия --------------------------------------------------------------------------
    def _drop_session(self, used: str | None) -> None:
        with self._lock:
            if self.session_id == used:
                self.session_id, self.ready = None, False

    def ensure_session(self) -> None:
        """Инициализация сессии, если её нет (одна на подключение, под замком)."""
        with self._lock:
            if self.ready:
                return
            rid = next(self._ids)
            init = {"jsonrpc": "2.0", "id": rid, "method": "initialize", "params": {
                "protocolVersion": LATEST_PROTOCOL, "capabilities": {},
                "clientInfo": {"name": "mcp-connect", "version": SERVER_VERSION}}}
            self.session_id, self.protocol = None, LATEST_PROTOCOL
            sid_box: list[str | None] = [None]
            reply = self._post_init(init, rid, sid_box)
            result = reply.get("result")
            if not isinstance(result, dict):
                raise UpstreamError("service refused to start a session")
            version = result.get("protocolVersion")
            self.protocol = version if isinstance(version, str) else LATEST_PROTOCOL
            self.session_id = sid_box[0]
            self.ready = True
            try:
                self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, None,
                           INIT_TIMEOUT_S, LIST_MAX_BYTES, None, None, retry_session=False)
            except (NetError, UpstreamError):
                LOG.warning("initialized не доставлено: %s", self.key)

    def _post_init(self, payload: dict[str, Any], rid: int, sid_box: list[str | None]
                   ) -> dict[str, Any]:
        """POST initialize; захватывает Mcp-Session-Id из заголовков."""
        token = self.store.access_token(self.key)
        for attempt in range(2):
            conn = self.store.get(self.key)
            if conn is None:
                raise NotConnected("подключение не найдено")
            with direct_http.open_stream(
                    "POST", conn.endpoint, conn.hosts, self._headers(token, False),
                    json.dumps(payload).encode(), INIT_TIMEOUT_S, LIST_MAX_BYTES,
                    self.transport) as stream:
                if stream.status == HTTP_UNAUTHORIZED and attempt == 0:
                    token = self.store.access_token(self.key, rejected=token)
                    continue
                if not HTTP_OK_MIN <= stream.status <= HTTP_OK_MAX:
                    raise UpstreamError("service refused to start a session")
                sid_box[0] = stream.headers.get("mcp-session-id")
                return self._read(stream, rid, token, None, None, False)
        raise UpstreamError("service refused the saved access")

    # --- публичное -----------------------------------------------------------------------
    def rpc(self, method: str, params: dict[str, Any], timeout: float, max_bytes: int,
            state: CallState | None = None,
            on_notice: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """Запрос к сервису; возвращает сообщение-ответ (``result`` или ``error``)."""
        self.ensure_session()
        rid = next(self._ids)
        if state is not None:
            state.upstream_id = rid
        payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        reply = self._post(payload, rid, timeout, max_bytes, state, on_notice)
        if reply is None:
            raise UpstreamError("service sent no answer")
        return reply

    def notify(self, method: str, params: dict[str, Any]) -> None:
        """Уведомление сервису (best effort)."""
        try:
            self.ensure_session()
            self._post({"jsonrpc": "2.0", "method": method, "params": params}, None,
                       REPLY_TIMEOUT_S, LIST_MAX_BYTES, None, None)
        except (NetError, UpstreamError, Expired, NotConnected):
            LOG.warning("уведомление не доставлено: %s", self.key)


class Bridge:
    """Мост: читает запросы клиента из ``inp``, пишет ответы в ``out``."""

    def __init__(self, store: Store, transport: Transport | None = None,
                 out: TextIO | None = None, poll_s: float = POLL_S,
                 refresh_every_s: float = REFRESH_EVERY_S, apps: Any = None) -> None:
        self.store, self.transport = store, transport
        self._apps_mod = apps
        self.out = out or sys.stdout
        self.poll_s, self.refresh_every_s = poll_s, refresh_every_s
        self._out_lock = threading.Lock()
        self._upstreams: dict[str, tuple[float, Upstream]] = {}
        self._up_lock = threading.Lock()
        self._names: dict[str, tuple[str, dict[str, Any]]] = {}
        self._names_lock = threading.Lock()
        self._inflight: dict[str, CallState] = {}
        self._parallel = threading.Semaphore(MAX_PARALLEL)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._ready = False
        self._pending_changed = False
        self._signature: tuple[Any, ...] | None = None
        self._next_try: dict[str, float] = {}
        self._worker: threading.Thread | None = None

    # --- вывод ---------------------------------------------------------------------------
    def send(self, obj: dict[str, Any]) -> None:
        """Одна строка JSON в stdout под замком (параллельные потоки не перемешиваются)."""
        try:
            line = json.dumps(obj, separators=(",", ":"), allow_nan=False)
        except ValueError:  # бесконечность в ответе сервиса: такая строка - не JSON
            obj = {"jsonrpc": "2.0", "id": obj.get("id"),
                   "error": error_obj(ERR_INTERNAL, "the service sent an invalid number")}
            line = json.dumps(obj, separators=(",", ":"))
        with self._out_lock:
            try:
                self.out.write(line + "\n")
                self.out.flush()
            except (OSError, ValueError):
                self._stop.set()

    def _reply(self, rid: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result if result is not None else {}
        self.send(msg)

    def _notify_changed(self) -> None:
        """tools/list_changed - только после initialized, иначе запомнить."""
        if self._ready:
            self.send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        else:
            self._pending_changed = True

    # --- приложения человека ---------------------------------------------------------------
    def _apps(self) -> Any:
        """Модуль direct_apps или None (его сбой не должен ломать остальные подключения)."""
        if self._apps_mod is not None:
            return self._apps_mod
        try:
            import direct_apps
        except Exception as error:  # noqa: BLE001
            LOG.warning("модуль приложений недоступен: %s", type(error).__name__)
            return None
        return direct_apps

    def _app_tools(self, flavor: str, key: str) -> list[dict[str, Any]]:
        """Инструменты приложения из кода (без сети), очищенные как любые чужие."""
        apps = self._apps()
        if apps is None:
            return []
        try:
            return sanitize_tools(list(apps.tools(flavor)), key)
        except Exception as error:  # noqa: BLE001
            LOG.warning("инструменты приложения не получены: %s", type(error).__name__)
            return []

    def _call_app(self, conn_key: str, tool: str, params: dict[str, Any]) -> dict[str, Any]:
        """tools/call для приложения: GET через direct_apps, 401 - один повтор с новым ключом."""
        apps = self._apps()
        if apps is None:
            return text_result(UPSTREAM_FAILED.format(key=conn_key))
        args = params.get("arguments")
        args = args if isinstance(args, dict) else {}
        rejected: str | None = None
        unauthorized = getattr(apps, "Unauthorized", None)
        for attempt in range(2):
            token = ""
            try:
                token = self.store.access_token(conn_key, rejected)
                conn = self.store.get(conn_key)
                if conn is None:
                    return text_result(REMOVED.format(key=conn_key))
                result = apps.call(replace(conn, access_token=token), tool, args,
                                   self.transport)
            except Expired:
                first = self.store.claim_expired_notice(conn_key)
                return text_result((EXPIRED_FIRST if first else EXPIRED_AGAIN)
                                   .format(key=conn_key))
            except NotConnected:
                return text_result(REMOVED.format(key=conn_key))
            except NetError:
                return text_result(UNREACHABLE.format(key=conn_key))
            except Exception as error:  # noqa: BLE001
                is_401 = (isinstance(error, unauthorized) if isinstance(unauthorized, type)
                          else type(error).__name__ == "Unauthorized")
                if is_401 and attempt == 0 and token:
                    rejected = token
                    continue
                LOG.warning("вызов приложения не удался: %s", type(error).__name__)
                return text_result(UPSTREAM_FAILED.format(key=conn_key))
            return result if isinstance(result, dict) else {}
        return text_result(UPSTREAM_FAILED.format(key=conn_key))

    # --- инструменты ---------------------------------------------------------------------
    def build_tools(self) -> list[dict[str, Any]]:
        """Список инструментов всех подключений из кэша на диске; обновляет карту имён.

        В кэше уже очищенный список (``refresh_tools``): очистка идёт в фоне, а не здесь, в
        главном цикле, где она задержала бы отмену и ответы других сервисов.
        """
        used: set[str] = set()
        names: dict[str, tuple[str, dict[str, Any]]] = {}
        tools: list[dict[str, Any]] = []
        for conn in self.store.list():
            cached = (self._app_tools(conn.flavor, conn.key) if conn.kind == KIND_APP
                      else self.store.load_tools(conn.key))
            for tool in cached or []:
                name = public_name(conn.key, tool["name"], used)
                names[name] = (conn.key, {"name": tool["name"]})
                tools.append({**tool, "name": name})
        with self._names_lock:
            self._names = names
        return tools

    def _upstream(self, key: str) -> Upstream:
        """Сессия подключения; при новом входе (другой ``created_at``) - новая сессия.

        Старый ``Mcp-Session-Id`` не должен уходить вместе с новым ключом (возможно, от
        другого аккаунта). Подключения нет - запись забывается.
        """
        conn = self.store.get(key)
        with self._up_lock:
            if conn is None:
                self._upstreams.pop(key, None)
                return Upstream(self.store, key, self.transport)
            held = self._upstreams.get(key)
            if held is None or held[0] != conn.created_at:
                held = (conn.created_at, Upstream(self.store, key, self.transport))
                self._upstreams[key] = held
            return held[1]

    def refresh_tools(self, key: str) -> bool:
        """Спрашивает у сервиса список инструментов; True, если кэш изменился."""
        conn = self.store.get(key)
        if conn is not None and conn.kind == KIND_APP:
            tools = self._app_tools(conn.flavor, key)  # без сети: список из кода
            changed = self.store.load_tools(key) != tools
            self.store.save_tools(key, tools)
            return changed
        upstream = self._upstream(key)
        raw: list[Any] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            params = {"cursor": cursor} if cursor else {}
            reply = upstream.rpc("tools/list", params, LIST_TIMEOUT_S, LIST_MAX_BYTES)
            result = reply.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
                raise UpstreamError("service sent no tool list")
            raw.extend(result["tools"])
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                break
        tools = sanitize_tools(raw, key)
        if self.store.load_tools(key) == tools:
            self.store.save_tools(key, tools)  # обновить метку времени
            return False
        self.store.save_tools(key, tools)
        return True

    def _due(self, now: float) -> list[str]:
        """Ключи, чей кэш нужно обновить."""
        due = []
        for conn in self.store.list():
            if conn.state != "active" or self._next_try.get(conn.key, 0) > now:
                continue
            age = self.store.tools_age(conn.key)
            if age is None or age > self.refresh_every_s:
                due.append(conn.key)
        return due

    def _maintenance(self) -> None:
        """Фон: слежение за папками (раз в 2 с) и обновление кэша инструментов."""
        while not self._stop.is_set():
            try:
                sig = self.store.signature()
                if self._signature is not None and sig != self._signature:
                    self._notify_changed()
                self._signature = sig
                changed = False
                for key in self._due(time.monotonic()):
                    try:
                        changed = self.refresh_tools(key) or changed
                    except (NetError, UpstreamError, Expired, NotConnected, Cancelled) as error:
                        LOG.warning("список инструментов не обновлён: %s (%s)", key,
                                    type(error).__name__)
                        self._next_try[key] = time.monotonic() + RETRY_AFTER_FAIL_S
                if changed:
                    # Свои правки кэша уже сообщены: слежение за папкой не должно повторять.
                    self._signature = self.store.signature()
                    self._notify_changed()
                self._forget_gone_upstreams()
            except Exception as error:  # noqa: BLE001 - фон не должен падать
                LOG.warning("сбой фона: %s", type(error).__name__)
            self._wake.wait(self.poll_s)
            self._wake.clear()

    def _forget_gone_upstreams(self) -> None:
        """Забывает сессии удалённых подключений."""
        alive = {conn.key for conn in self.store.list()}
        with self._up_lock:
            for key in [k for k in self._upstreams if k not in alive]:
                del self._upstreams[key]

    def start_background(self) -> None:
        """Запуск фонового потока (один раз)."""
        if self._worker is None:
            self._signature = self.store.signature()
            self._worker = threading.Thread(target=self._maintenance, daemon=True)
            self._worker.start()

    # --- вызовы --------------------------------------------------------------------------
    def _lookup(self, name: str) -> tuple[str, dict[str, Any]] | None:
        with self._names_lock:
            found = self._names.get(name)
        if found is None:
            self.build_tools()
            with self._names_lock:
                found = self._names.get(name)
        return found

    def _run_call(self, params: dict[str, Any], state: CallState) -> dict[str, Any]:
        """Результат tools/call; ошибки сервиса и сети становятся текстом для агента."""
        found = self._lookup(str(params.get("name", "")))
        if found is None:
            return {"__error__": error_obj(ERR_INVALID_PARAMS, "unknown tool")}
        key, tool = found
        state.key = key
        conn = self.store.get(key)
        if conn is not None and conn.kind == KIND_APP:
            return self._call_app(key, tool["name"], params)
        upstream = self._upstream(key)
        body = {**params, "name": tool["name"]}
        # tools/call не повторяется никогда: сервис мог выполнить запрос до обрыва.
        try:
            reply = upstream.rpc("tools/call", body, CALL_TIMEOUT_S, CALL_MAX_BYTES, state,
                                 self.send)
        except Expired:
            first = self.store.claim_expired_notice(key)
            return text_result((EXPIRED_FIRST if first else EXPIRED_AGAIN).format(key=key))
        except NotConnected:
            return text_result(REMOVED.format(key=key))
        except NetError:
            return text_result(UNREACHABLE.format(key=key))
        except UpstreamError:
            return text_result(UPSTREAM_FAILED.format(key=key))
        if "error" in reply and isinstance(reply["error"], dict):
            err = reply["error"]
            code = err.get("code") if isinstance(err.get("code"), int) else ERR_INTERNAL
            return {"__error__": error_obj(code, str(err.get("message", ""))[:MAX_ERROR_TEXT])}
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def _cancel(self, params: dict[str, Any]) -> None:
        """notifications/cancelled от клиента: прервать поток и сказать сервису."""
        state = self._inflight.get(repr(params.get("requestId")))
        if state is None:
            return
        state.cancel()
        if state.key and state.upstream_id is not None:
            note = {"requestId": state.upstream_id, "reason": "cancelled by client"}
            threading.Thread(target=self._upstream(state.key).notify,
                             args=("notifications/cancelled", note), daemon=True).start()

    # --- разбор входа --------------------------------------------------------------------
    def handle(self, msg: dict[str, Any]) -> None:
        """Одно сообщение клиента."""
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if not isinstance(method, str):
            return  # ответы клиента нам не нужны: своих запросов вниз мы не шлём
        if "id" not in msg:
            if method == "notifications/initialized":
                self._ready = True
                self.start_background()
                if self._pending_changed:
                    self._pending_changed = False
                    self._notify_changed()
            elif method == "notifications/cancelled":
                self._cancel(params)
            return
        rid = msg["id"]
        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in SUPPORTED_PROTOCOLS else LATEST_PROTOCOL
            self._reply(rid, {"protocolVersion": version,
                              "capabilities": {"tools": {"listChanged": True}},
                              "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}})
            self.start_background()
        elif method == "ping":
            self._reply(rid, {})
        elif method == "tools/list":
            self._reply(rid, {"tools": self.build_tools()})
            self._wake.set()
        elif method == "tools/call":
            state = CallState()
            self._inflight[repr(rid)] = state  # до старта потока: отмена может прийти сразу
            threading.Thread(target=self._call, args=(rid, params, state), daemon=True).start()
        else:
            self._reply(rid, error=error_obj(ERR_METHOD, "Method not found"))

    def _wait_place(self, state: CallState) -> bool:
        """Ждёт место среди параллельных вызовов; отмена или стоп снимают ожидание."""
        while not self._parallel.acquire(timeout=QUEUE_POLL_S):
            if state.cancelled.is_set() or self._stop.is_set():
                return False
        if state.cancelled.is_set() or self._stop.is_set():
            self._parallel.release()
            return False
        return True

    def _call(self, rid: Any, params: dict[str, Any], state: CallState) -> None:
        """Обёртка: ``__error__`` из результата превращается в ошибку JSON-RPC."""
        tag = repr(rid)
        try:
            if not self._wait_place(state):
                return
            try:
                result = self._run_call(params, state)
                if state.cancelled.is_set():
                    return
                if "__error__" in result:
                    self._reply(rid, error=result["__error__"])
                else:
                    self._reply(rid, result)
            except Cancelled:
                pass
            except Exception as error:  # noqa: BLE001 - мост не падает
                LOG.warning("вызов завершился сбоем: %s", type(error).__name__)
                self._reply(rid, error=error_obj(ERR_INTERNAL, "internal error"))
            finally:
                self._parallel.release()
        finally:
            self._inflight.pop(tag, None)

    def serve(self, inp: Iterable[str]) -> None:
        """Главный цикл: строки из ``inp`` до конца потока."""
        for line in inp:
            if self._stop.is_set():
                break
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except ValueError:
                self._reply(None, error=error_obj(ERR_PARSE, "parse error"))
                continue
            for msg in data if isinstance(data, list) else [data]:
                if not isinstance(msg, dict):
                    continue
                try:
                    self.handle(msg)
                except Exception as error:  # noqa: BLE001 - один сбой не роняет мост
                    LOG.warning("сбой обработки: %s", type(error).__name__)
                    if "id" in msg:
                        self._reply(msg["id"], error=error_obj(ERR_INTERNAL, "internal error"))
        self.close()

    def close(self) -> None:
        """Конец работы: прервать вызовы в полёте и фон."""
        self._stop.set()
        self._wake.set()
        for state in list(self._inflight.values()):
            state.cancel()


def main(argv: list[str] | None = None, transport: Transport | None = None,
         stdin: Iterable[str] | None = None, stdout: TextIO | None = None) -> int:
    """Точка входа. ``transport``, ``stdin`` и ``stdout`` нужны только тестам."""
    parser = argparse.ArgumentParser(description="Мост MCP к прямым подключениям")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--lab", required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="direct_bridge %(levelname)s %(message)s")
    store = Store(Path(args.workspace), Path(args.lab), transport=transport)
    Bridge(store, transport, stdout).serve(stdin if stdin is not None else sys.stdin)
    return 0


def run_process(argv: list[str] | None = None, transport: Transport | None = None) -> None:
    """Запуск как процесса: после конца stdin выходим сразу.

    Фоновые потоки могут быть посреди сетевого вызова; обычное завершение интерпретатора с
    ними иногда падает (SIGABRT), поэтому выходим через os._exit после сброса буферов.
    """
    code = 1
    try:
        code = main(argv, transport)
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os._exit(code)


if __name__ == "__main__":
    run_process()
