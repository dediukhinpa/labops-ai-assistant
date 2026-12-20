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
* изменяющий вызов при сбое сети не повторяется; повторы только при 401 (один раз, с новым
  ключом) и при потерянной сессии (404, одна новая сессия) - в обоих случаях запрос не выполнялся;
* умершее подключение: агент получает ``isError`` с просьбой сообщить человеку ОДИН раз.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, TextIO

import direct_http
from direct_http import NetError, Transport
from direct_store import Expired, NotConnected, Store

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
            digest = hashlib.sha256(f"{raw}#{salt}".encode()).hexdigest()[:HASH_LEN]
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
        """Отмена: закрыть поток, прервав чтение."""
        with self._lock:
            self.cancelled.set()
            if self._stream is not None:
                self._stream.close()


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
              with_session: bool = True) -> dict[str, Any] | None:
        """Один POST; 401 и потерянная сессия повторяются по разу. Ответ-сообщение или None."""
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
                "POST", conn.resource, conn.hosts, self._headers(token, with_session), body,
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
                        and not retried_session):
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
        except (ValueError, UnicodeDecodeError) as error:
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
                        "POST", conn.resource, conn.hosts, self._headers(token, with_session),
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
                           INIT_TIMEOUT_S, LIST_MAX_BYTES, None, None)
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
                    "POST", conn.resource, conn.hosts, self._headers(token, False),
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
                 refresh_every_s: float = REFRESH_EVERY_S) -> None:
        self.store, self.transport = store, transport
        self.out = out or sys.stdout
        self.poll_s, self.refresh_every_s = poll_s, refresh_every_s
        self._out_lock = threading.Lock()
        self._upstreams: dict[str, Upstream] = {}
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

    # --- инструменты ---------------------------------------------------------------------
    def build_tools(self) -> list[dict[str, Any]]:
        """Список инструментов всех подключений из кэша на диске; обновляет карту имён."""
        used: set[str] = set()
        names: dict[str, tuple[str, dict[str, Any]]] = {}
        tools: list[dict[str, Any]] = []
        for conn in self.store.list():
            for tool in self.store.load_tools(conn.key) or []:
                if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                    continue
                name = public_name(conn.key, tool["name"], used)
                names[name] = (conn.key, tool)
                tools.append({**tool, "name": name})
        with self._names_lock:
            self._names = names
        return tools

    def _upstream(self, key: str) -> Upstream:
        with self._up_lock:
            if key not in self._upstreams:
                self._upstreams[key] = Upstream(self.store, key, self.transport)
            return self._upstreams[key]

    def refresh_tools(self, key: str) -> bool:
        """Спрашивает у сервиса список инструментов; True, если кэш изменился."""
        upstream = self._upstream(key)
        tools: list[Any] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            params = {"cursor": cursor} if cursor else {}
            reply = upstream.rpc("tools/list", params, LIST_TIMEOUT_S, LIST_MAX_BYTES)
            result = reply.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
                raise UpstreamError("service sent no tool list")
            tools.extend(t for t in result["tools"] if isinstance(t, dict))
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                break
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
                    self._notify_changed()
            except Exception as error:  # noqa: BLE001 - фон не должен падать
                LOG.warning("сбой фона: %s", type(error).__name__)
            self._wake.wait(self.poll_s)
            self._wake.clear()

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
        read_only = (tool.get("annotations") or {}).get("readOnlyHint") is True
        upstream = self._upstream(key)
        body = {**params, "name": tool["name"]}
        attempts = 2 if read_only else 1  # изменяющий вызов при сбое сети не повторяем
        for attempt in range(attempts):
            try:
                reply = upstream.rpc("tools/call", body, CALL_TIMEOUT_S, CALL_MAX_BYTES, state,
                                     self.send)
            except Expired:
                first = self.store.claim_expired_notice(key)
                return text_result((EXPIRED_FIRST if first else EXPIRED_AGAIN).format(key=key))
            except NotConnected:
                return text_result(REMOVED.format(key=key))
            except NetError:
                if attempt + 1 < attempts and not state.cancelled.is_set():
                    continue
                return text_result(UNREACHABLE.format(key=key))
            except UpstreamError:
                return text_result(UPSTREAM_FAILED.format(key=key))
            if "error" in reply and isinstance(reply["error"], dict):
                err = reply["error"]
                code = err.get("code") if isinstance(err.get("code"), int) else ERR_INTERNAL
                return {"__error__": error_obj(code, str(err.get("message", ""))[:MAX_ERROR_TEXT])}
            result = reply.get("result")
            return result if isinstance(result, dict) else {}
        return text_result(UNREACHABLE.format(key=key))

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
            threading.Thread(target=self._call, args=(rid, params), daemon=True).start()
        else:
            self._reply(rid, error=error_obj(ERR_METHOD, "Method not found"))

    def _call(self, rid: Any, params: dict[str, Any]) -> None:
        """Обёртка: ``__error__`` из результата превращается в ошибку JSON-RPC."""
        state = CallState()
        tag = repr(rid)
        with self._parallel:
            self._inflight[tag] = state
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
