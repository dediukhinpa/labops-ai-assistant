#!/usr/bin/env python3
"""Безопасный исходящий HTTPS для прямого подключения сервисов (R8).

Правила, которые нельзя обойти параметрами вызова:

* только ``https``, порт 443 (в адресе его нет либо он равен 443), без ``user:pass@``;
* домен обязан входить в список ``hosts`` (точное сравнение);
* ВСЕ адреса из DNS обязаны быть публичными (учтены IPv4-mapped, NAT64, 6to4, Teredo);
  соединение идёт на проверенный IP, SNI и проверка сертификата - по имени;
* прокси из окружения не используются, перенаправления (3xx) - ошибка;
* ограничены размер ответа и ОБЩИЙ срок (DNS, соединение, рукопожатие, чтение), а не
  только ожидание чтения;
* тексты ошибок не содержат тела ответа, заголовков и адресов.

Подмена для тестов - только явным объектом ``Transport`` (не окружением).
Модули ``ssl`` и ``http.client`` загружаются лениво: процессу без подключений они не нужны.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

LOG = logging.getLogger("direct_http")

HTTPS_PORT = 443
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_MAX_BYTES = 1024 * 1024
READ_CHUNK = 64 * 1024
MAX_LINE = 1024 * 1024
HTTP_REDIRECT_MIN, HTTP_REDIRECT_MAX = 300, 399
ALLOWED_METHODS = frozenset({"GET", "POST", "DELETE"})
USER_AGENT = "mcp-connect/1"
IPV4_BITS = 32
SIXTO4_SHIFT = 128 - 48
NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
SIXTO4_NET = ipaddress.ip_network("2002::/16")
TEREDO_NET = ipaddress.ip_network("2001::/32")
V4_COMPAT_NET = ipaddress.ip_network("::/96")
# Специальные сети, которые ipaddress (Python 3.12) ещё считает глобальными: запрещаем явно.
BLOCKED_NETS = tuple(ipaddress.ip_network(net) for net in (
    "fec0::/10",       # site-local IPv6 (устарел, но внутренний)
    "3fff::/20",       # документационный диапазон IPv6 (RFC 9637)
    "192.88.99.0/24",  # анонс 6to4-реле (устарел)
))


class NetError(Exception):
    """Сбой сети или нарушение правил R8. Текст безопасен: без тел ответов и адресов."""


@dataclass
class Response:
    """Полный ответ: статус, заголовки (имена в нижнем регистре) и тело."""

    status: int
    headers: dict[str, str]
    body: bytes


def is_public_address(address: str) -> bool:
    """Истина, если адрес глобально маршрутизируемый (с учётом вложенных IPv4)."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    return _public(ip)


def _public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Проверка одного разобранного адреса."""
    if any(ip in net for net in BLOCKED_NETS):
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _public(ip.ipv4_mapped)
        value = int(ip)
        if ip in NAT64_NET:
            return _public(ipaddress.IPv4Address(value & (2**IPV4_BITS - 1)))
        if ip in SIXTO4_NET:
            return _public(ipaddress.IPv4Address((value >> SIXTO4_SHIFT) & (2**IPV4_BITS - 1)))
        if ip in TEREDO_NET or ip in V4_COMPAT_NET:
            return False
    return bool(ip.is_global) and not ip.is_multicast and not ip.is_reserved


def default_resolver(host: str, port: int) -> list[str]:
    """DNS системы: список адресов (все, без повторов)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for info in infos:
        address = str(info[4][0])
        if address not in seen:
            seen.append(address)
    return seen


@dataclass
class Transport:
    """Подменяемые части сети. По умолчанию - боевое поведение R8.

    Attributes:
        resolver: ``(host, port) -> [адреса]``; None - системный DNS.
        ssl_context: контекст TLS; None - системные корневые сертификаты.
        port: куда реально соединяться (в адресе всё равно разрешён только 443).
        allow_private: разрешить непубличные адреса (только для тестов).
    """

    resolver: Callable[[str, int], list[str]] | None = None
    ssl_context: Any = None
    port: int = HTTPS_PORT
    allow_private: bool = False


DEFAULT_TRANSPORT = Transport()


class _Guard:
    """Общий срок: по истечении обрывает все зарегистрированные сокеты."""

    def __init__(self, seconds: float) -> None:
        self.deadline = time.monotonic() + seconds
        self.expired = False
        self._socks: list[socket.socket] = []
        self._lock = threading.Lock()
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True
        self._timer.start()

    def remaining(self) -> float:
        """Сколько секунд осталось (не меньше малого положительного числа)."""
        return max(self.deadline - time.monotonic(), 0.001)

    def attach(self, sock: socket.socket) -> None:
        """Берёт сокет под контроль срока."""
        with self._lock:
            self._socks.append(sock)
            if self.expired:
                self._kill(sock)

    def _fire(self) -> None:
        """Срок вышел: рвём сокеты, чтобы блокирующее чтение вернулось."""
        with self._lock:
            self.expired = True
            for sock in self._socks:
                self._kill(sock)

    @staticmethod
    def _kill(sock: socket.socket) -> None:
        """Обрыв без исключений."""
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def abort(self) -> None:
        """Рвёт сокеты, не закрывая объекты и не трогая замки буфера (можно из любого потока)."""
        with self._lock:
            for sock in self._socks:
                self._kill(sock)

    def cancel(self) -> None:
        """Снимает таймер (запрос закончен)."""
        self._timer.cancel()


def _check_url(url: str, hosts: Iterable[str]) -> tuple[str, str]:
    """Проверяет адрес; возвращает (домен, путь с запросом)."""
    if not isinstance(url, str) or any(c <= " " or c == "\x7f" for c in url):
        raise NetError("недопустимый адрес")
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise NetError("разрешён только https")
    if "@" in parts.netloc:
        raise NetError("адрес с данными для входа запрещён")
    try:
        port = parts.port
    except ValueError as error:
        raise NetError("недопустимый порт") from error
    if port not in (None, HTTPS_PORT):
        raise NetError("разрешён только порт 443")
    host = (parts.hostname or "").lower()
    allowed = {h.lower() for h in hosts}
    if not host or host not in allowed:
        raise NetError("домен не из списка закреплённых")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return host, path


def _resolve(transport: Transport, host: str, guard: _Guard) -> list[str]:
    """DNS в потоке (с общим сроком); все адреса обязаны быть публичными."""
    resolver = transport.resolver or default_resolver
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["ips"] = list(resolver(host, transport.port))
        except Exception as error:  # noqa: BLE001 - любой сбой DNS = NetError ниже
            box["error"] = type(error).__name__

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(guard.remaining())
    if thread.is_alive() or "ips" not in box:
        raise NetError("не удалось определить адрес сервера")
    ips: list[str] = box["ips"]
    if not ips:
        raise NetError("не удалось определить адрес сервера")
    if not transport.allow_private and not all(is_public_address(ip) for ip in ips):
        raise NetError("адрес сервера не публичный")
    return ips


class Stream:
    """Открытый ответ: читается по частям, общий срок и лимит размера действуют всё время."""

    def __init__(self, conn: Any, resp: Any, guard: _Guard, max_bytes: int) -> None:
        self._conn, self._resp, self._guard = conn, resp, guard
        self._left = max_bytes
        self.status: int = resp.status
        self.headers: dict[str, str] = {}
        for name, value in resp.getheaders():
            low = name.lower()
            self.headers[low] = f"{self.headers[low]}, {value}" if low in self.headers else value

    def _take(self, size: int) -> None:
        """Учитывает прочитанное, при превышении лимита - ошибка."""
        self._left -= size
        if self._left < 0:
            self.close()
            raise NetError("ответ слишком большой")

    def _fail(self) -> NetError:
        """Ошибка чтения: срок или обрыв."""
        self.close()
        return NetError("срок ожидания истёк" if self._guard.expired else "обрыв соединения")

    def read(self, size: int = -1) -> bytes:
        """Читает до ``size`` байт (-1 - до конца) с учётом лимита."""
        chunks: list[bytes] = []
        try:
            while size < 0 or size > 0:
                want = READ_CHUNK if size < 0 else min(size, READ_CHUNK)
                data = self._resp.read(want)
                if not data:
                    break
                self._take(len(data))
                chunks.append(data)
                if size > 0:
                    size -= len(data)
        except NetError:
            raise
        except Exception as error:  # noqa: BLE001 - OSError, ssl, http.client
            raise self._fail() from error
        if self._guard.expired:  # обрыв по сроку выглядит как обычный конец потока
            raise self._fail()
        return b"".join(chunks)

    def readline(self, limit: int = MAX_LINE) -> bytes:
        """Читает одну строку (для SSE); пустой результат - конец потока."""
        try:
            line = self._resp.readline(limit)
        except Exception as error:  # noqa: BLE001
            raise self._fail() from error
        if self._guard.expired and not line.endswith(b"\n"):
            raise self._fail()
        self._take(len(line))
        return bytes(line)

    def abort(self) -> None:
        """Обрывает чтение из ЧУЖОГО потока: только ``shutdown`` сокетов.

        ``close()`` ждёт замок буфера, который держит читающий поток, а он спит в чтении:
        закрывать должен сам читающий, когда чтение вернётся с обрывом.
        """
        self._guard.abort()

    def close(self) -> None:
        """Закрывает соединение и снимает таймер."""
        self._guard.cancel()
        for closer in (self._resp, self._conn):
            try:
                closer.close()
            except Exception:  # noqa: BLE001, S110
                pass

    def __enter__(self) -> Stream:
        """Вход в ``with``."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Выход из ``with``: закрыть."""
        self.close()


def _connect(transport: Transport, host: str, ips: list[str], guard: _Guard) -> Any:
    """HTTPSConnection, подключённое к проверенному IP; SNI и сертификат - по имени."""
    import http.client
    import ssl

    context = transport.ssl_context or ssl.create_default_context()

    class Pinned(http.client.HTTPSConnection):
        """Соединение с готовым IP: имя хоста остаётся для SNI, проверки и заголовка Host."""

        def connect(self) -> None:
            last: Exception | None = None
            for ip in ips:
                try:
                    raw = socket.create_connection((ip, transport.port), guard.remaining())
                except OSError as error:
                    last = error
                    continue
                guard.attach(raw)
                raw.settimeout(guard.remaining())
                try:
                    self.sock = context.wrap_socket(raw, server_hostname=host)
                except (OSError, ssl.SSLError) as error:
                    raw.close()
                    raise NetError("ошибка защищённого соединения") from error
                guard.attach(self.sock)
                return
            raise NetError("не удалось соединиться") from last

    conn = Pinned(host, port=transport.port, timeout=guard.remaining(), context=context)
    return conn


def open_stream(method: str, url: str, hosts: Iterable[str],
                headers: Mapping[str, str] | None = None, body: bytes | None = None,
                timeout: float = DEFAULT_TIMEOUT_S, max_bytes: int = DEFAULT_MAX_BYTES,
                transport: Transport | None = None) -> Stream:
    """Отправляет запрос и возвращает открытый ответ (``Stream``).

    Args:
        method: GET, POST или DELETE.
        url: адрес https без userinfo, порт 443, домен из ``hosts``.
        hosts: закреплённые домены.
        headers: заголовки запроса.
        body: тело запроса.
        timeout: ОБЩИЙ срок на всё, секунды.
        max_bytes: предел размера ответа.
        transport: подмена сети для тестов.

    Raises:
        NetError: при любом нарушении правил, сбое сети или статусе 3xx.
    """
    method = method.upper()
    if method not in ALLOWED_METHODS:
        raise NetError("метод не разрешён")
    host, path = _check_url(url, hosts)
    transport = transport or DEFAULT_TRANSPORT
    hdrs = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity", "Connection": "close"}
    for name, value in (headers or {}).items():
        if any(c in f"{name}{value}" for c in "\r\n"):
            raise NetError("недопустимый заголовок")
        hdrs[name] = value
    guard = _Guard(timeout)
    conn: Any = None
    try:
        ips = _resolve(transport, host, guard)
        conn = _connect(transport, host, ips, guard)
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
    except NetError:
        guard.cancel()
        if conn is not None:
            conn.close()
        raise
    except Exception as error:  # noqa: BLE001 - OSError, ssl, http.client
        guard.cancel()
        if conn is not None:
            conn.close()
        raise NetError("срок ожидания истёк" if guard.expired else "сбой запроса") from error
    stream = Stream(conn, resp, guard, max_bytes)
    if HTTP_REDIRECT_MIN <= stream.status <= HTTP_REDIRECT_MAX:
        stream.close()
        raise NetError("перенаправления запрещены")
    return stream


def request(method: str, url: str, hosts: Iterable[str],
            headers: Mapping[str, str] | None = None, body: bytes | None = None,
            timeout: float = DEFAULT_TIMEOUT_S, max_bytes: int = DEFAULT_MAX_BYTES,
            transport: Transport | None = None) -> Response:
    """Один запрос целиком: см. ``open_stream`` про правила и исключения."""
    with open_stream(method, url, hosts, headers, body, timeout, max_bytes, transport) as stream:
        length = stream.headers.get("content-length", "")
        if length.isdigit() and int(length) > max_bytes:
            raise NetError("ответ слишком большой")
        return Response(stream.status, dict(stream.headers), stream.read())
