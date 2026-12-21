#!/usr/bin/env python3
"""Страница возврата прямого подключения: порт 443 от помощника root и одноразовый HTTPS-сервер.

Порядок работы процесса ожидания:
  1. open_port() — просит помощника root открыть 443 и получает готовый слушающий сокет.
  2. direct_acme.ensure_certificate(listener, ...) — сертификат (тот же сокет отвечает на проверку).
  3. serve_once(listener, cert, path, handler, deadline) — ждёт ровно один верный возврат.

Порт не закрывается до итога и закрывается во всех выходах: итог, таймаут, исключение. При
SIGKILL его закрывает ядро (дескриптор был только у этого процесса; у помощника root он
закрыт сразу после передачи). Аварийный предел на случай зависания — arm_deadline/disarm.

В журнал не попадают пути, параметры запроса, коды и ключи; только счётчики и типы ошибок.
Из запроса на страницу ничего не выводится.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import signal
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

log = logging.getLogger("direct_page")

# Помощник root и способ его вызова: sudo без пароля (-n), только порт 443.
HELPER_PATH = "/usr/local/sbin/labops-connect-port"
SUDO_COMMAND: tuple[str, ...] = ("sudo", "-n")
HELPER_PORT_ARG = "443"
HELPER_TIMEOUT = 15.0
# Коды помощника (см. labops-connect-port). Код 1 помощник не возвращает — это отказ sudo.
HELPER_EXIT_BUSY = 3
SUDO_EXIT_REFUSED = 1
# Сколько байт читаем из сообщения с дескриптором и сколько дескрипторов ждём.
RECV_BYTES = 16
RECV_MAX_FDS = 1

# Ограничения сервера (R4).
MAX_CONNECTIONS = 16
# Не больше стольких одновременных соединений с одного адреса (IPv4 целиком, IPv6 по /64):
# поток пустых соединений одного адреса не вытесняет медленного человека с другого.
MAX_PER_ADDRESS = 4
IPV6_PREFIX_BITS = 64
CONNECTION_TIMEOUT = 10.0
MAX_REQUEST_LINE = 8 * 1024
MAX_HEAD = 16 * 1024
MAX_QUERY_FIELDS = 50
# При полном лимите вытесняется самое старое соединение, если оно висит дольше этого:
# так «висящие» соединения не удерживают все 16 мест и верный возврат проходит.
EVICT_AGE = 1.0
ACCEPT_TICK = 0.2
SWEEP_TICK = 0.2
# Сколько ждём обработчик, уже работающий с верным возвратом, когда срок вышел или порт
# закрывается (обмен кода и tools/list укладываются в минуту).
HANDLER_WAIT = 60.0
# Сколько после итога дожидаемся уже принятых соединений (повтор той же ссылки).
RESULT_GRACE = 3.0
# Аварийный предел SIGALRM: код выхода процесса по его истечении.
DEADLINE_EXIT_CODE = 124

RESULT_DONE = "done"
RESULT_TIMEOUT = "timeout"

SECURITY_HEADERS = (
    ("Cache-Control", "no-store"),
    ("Referrer-Policy", "no-referrer"),
    ("Content-Security-Policy",
     "default-src 'none'; img-src data:; base-uri 'none'; form-action 'none'; "
     "frame-ancestors 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Connection", "close"),
)

PAGE_TEMPLATE = (
    "<!doctype html>\n<html lang=\"ru\"><head><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
    "<link rel=\"icon\" href=\"data:,\"><title>{title}</title></head>"
    "<body><h1>{title}</h1><p>{english}</p></body></html>\n"
)
PAGE_OK = PAGE_TEMPLATE.format(
    title="Готово, вернитесь в Telegram",
    english="Done. You can return to Telegram.",
).encode("utf-8")
PAGE_FAIL = PAGE_TEMPLATE.format(
    title="Не получилось, вернитесь в Telegram",
    english="It did not work. Return to Telegram.",
).encode("utf-8")
PAGE_NOT_FOUND = b"Not found\n"

Handler = Callable[[dict[str, list[str]]], tuple[bool, bool]]

# Форма ввода данных приложения (часть 2): только точный путь, тело до 4 КБ, один успешный POST.
MAX_FORM_BODY = 4096
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"
# form-action Chrome применяет и к переходу 303 после отправки формы: домены страницы
# «Разрешить» сервиса должны быть в нём, иначе браузер оборвёт переход (см. FormRoute).
FORM_CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'{extra}"
HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
FORM_SECURITY_HEADERS = (
    ("Cache-Control", "no-store"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Frame-Options", "DENY"),
    ("X-Content-Type-Options", "nosniff"),
    ("Connection", "close"),
)
STATUS_SEE_OTHER = "303 See Other"
RECV_STEP = 4096


@dataclass
class FormRoute:
    """Форма на одноразовом пути (рядом с обычным возвратом).

    Attributes:
        path: точный путь, например ``/connect/app/<токен>``; после успешного POST сгорает.
        page: ``page(error) -> HTML`` страницы формы.
        submit: ``submit(поля) -> адрес для 303`` либо None, если значения неверного вида.
            Адрес обязан быть https; проверку домена делает вызывающий.
        redirect_hosts: домены, куда ведёт 303 (попадают в ``form-action``); негодные
            имена отбрасываются.
    """

    path: str
    page: Callable[[bool], bytes]
    submit: Callable[[dict[str, list[str]]], str | None]
    redirect_hosts: tuple[str, ...] = ()


class PortError(Exception):
    """Порт 443 получить не удалось (прочий сбой помощника)."""


class NoRight(PortError):
    """Нет права на помощника (sudo отказал) или помощника нет."""


class PortBusy(PortError):
    """Порт 443 занят: на нём уже слушает другой процесс."""


def open_port(helper: str = HELPER_PATH,
              sudo: Sequence[str] = SUDO_COMMAND) -> socket.socket:
    """Просит помощника root открыть порт 443 и принимает слушающий сокет.

    Args:
        helper: путь к помощнику; менять нужно только в тестах.
        sudo: префикс запуска (в тестах пустой, чтобы вызвать подставного помощника).

    Returns:
        Слушающий сокет; закрывать его должен вызывающий (или serve_once).

    Raises:
        PortBusy: 443 занят.
        NoRight: нет sudo или права, помощник не установлен.
        PortError: любой другой сбой.
    """
    ours, theirs = socket.socketpair()
    try:
        try:
            proc = subprocess.run(
                [*sudo, helper, HELPER_PORT_ARG], stdin=theirs, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=HELPER_TIMEOUT, check=False,
                env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
        except FileNotFoundError as exc:
            raise NoRight("нет sudo или помощника") from exc
        except subprocess.TimeoutExpired as exc:
            raise PortError("помощник не ответил вовремя") from exc
        except OSError as exc:
            raise PortError("не удалось запустить помощника") from exc
        finally:
            theirs.close()
        if proc.returncode == HELPER_EXIT_BUSY:
            raise PortBusy("порт 443 занят")
        if proc.returncode == SUDO_EXIT_REFUSED:
            raise NoRight("sudo не разрешил запуск помощника")
        if proc.returncode != 0:
            raise PortError(f"помощник завершился с кодом {proc.returncode}")
        ours.settimeout(HELPER_TIMEOUT)
        try:
            _data, fds, _flags, _addr = socket.recv_fds(ours, RECV_BYTES, RECV_MAX_FDS)
        except OSError as exc:
            raise PortError("сокет от помощника не получен") from exc
        if len(fds) != 1:
            for extra in fds:
                os.close(extra)
            raise PortError("помощник не передал сокет")
        try:
            listener = socket.socket(fileno=fds[0])
        except OSError as exc:
            os.close(fds[0])
            raise PortError("полученный дескриптор не сокет") from exc
        if listener.type != socket.SOCK_STREAM:
            listener.close()
            raise PortError("полученный сокет не потоковый")
        return listener
    finally:
        ours.close()


def address_key(host: str) -> str:
    """Ключ адреса для предела соединений: IPv4 как есть, IPv6 по сети /64.

    IPv4-mapped (``::ffff:a.b.c.d``) приводится к обычному IPv4, чтобы двойной стек не
    давал одному адресу двойной предел. Непонятный адрес считается ключом сам по себе.
    """
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return host
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/{IPV6_PREFIX_BITS}", strict=False))
    return str(ip)


class _Server:
    """Состояние одного прогона serve_once: счётчики, реестр соединений, итог."""

    def __init__(self, ctx: ssl.SSLContext, path: str, handler: Handler,
                 form: FormRoute | None = None) -> None:
        self.ctx = ctx
        self.path = path
        self.handler = handler
        self.form = form
        self.form_lock = threading.Lock()     # submit не вызывается параллельно
        self.form_burned = False              # успешный POST был: путь формы сгорел
        self.lock = threading.Lock()          # реестр соединений и счётчик
        self.handler_lock = threading.Lock()  # handler не вызывается параллельно
        self.active: dict[int, _Conn] = {}
        self.next_id = 0
        self.finished = False
        self.closed = False                   # срок вышел: новых вызовов handler нет
        self.handler_idle = threading.Event()  # handler сейчас не работает
        self.handler_idle.set()
        self.done = threading.Event()
        self.failure: BaseException | None = None
        # Итог для повторов: состояние (state) верного возврата и страница, что ему дали.
        self.running_state = ""              # state возврата, который сейчас у handler
        self.final_state = ""
        self.final_page: bytes | None = None

    def register(self, sock: socket.socket, addr: str = "") -> int | None:
        """Заносит соединение в реестр; None — лимит исчерпан и вытеснить некого.

        Сверх предела адреса новое соединение отвергается, принятые раньше не трогаются.
        При полном реестре вытесняется самое старое из не занятых соединений того адреса,
        у которого их больше всего.
        """
        victim: socket.socket | None = None
        now = time.monotonic()
        with self.lock:
            counts: dict[str, int] = {}
            for conn in self.active.values():
                counts[conn.addr] = counts.get(conn.addr, 0) + 1
            if counts.get(addr, 0) >= MAX_PER_ADDRESS:
                return None
            if len(self.active) >= MAX_CONNECTIONS:
                # Не занятые обработчиком или отправкой; первым идёт самый «толстый» адрес.
                idle = [key for key, conn in self.active.items() if not conn.busy]
                if not idle:
                    return None
                oldest = min(idle, key=lambda key: (-counts[self.active[key].addr],
                                                    self.active[key].started))
                if now - self.active[oldest].started <= EVICT_AGE:
                    return None
                victim = self.active.pop(oldest).sock
            self.next_id += 1
            self.active[self.next_id] = _Conn(sock, now, addr)
            conn_id = self.next_id
        if victim is not None:
            _kill(victim)
        return conn_id

    def unregister(self, conn_id: int) -> None:
        with self.lock:
            self.active.pop(conn_id, None)

    def set_sock(self, conn_id: int, sock: socket.socket) -> None:
        with self.lock:
            if conn_id in self.active:
                self.active[conn_id].sock = sock

    def set_busy_locked(self, conn_id: int, busy: bool) -> None:
        """set_busy для вызова под self.lock (замок не повторный)."""
        conn = self.active.get(conn_id)
        if conn is not None:
            conn.busy = busy

    def set_busy(self, conn_id: int, busy: bool, *, sending: bool = False) -> None:
        """Отмечает соединение занятым (handler/отправка): sweep и вытеснение его не трогают.

        Отправка ответа ограничена отдельно: свои CONNECTION_TIMEOUT от начала отправки.
        """
        with self.lock:
            conn = self.active.get(conn_id)
            if conn is not None:
                conn.busy = busy
                conn.sending_since = time.monotonic() if sending else None

    def sweep(self, *, force_all: bool = False) -> None:
        """Рвёт зависшие соединения (или все): защита от медленного чтения и записи."""
        now = time.monotonic()
        with self.lock:
            victims = []
            for conn in self.active.values():
                if force_all:
                    victims.append(conn.sock)
                elif conn.sending_since is not None:
                    if now - conn.sending_since > CONNECTION_TIMEOUT:
                        victims.append(conn.sock)
                elif not conn.busy and now - conn.started > CONNECTION_TIMEOUT:
                    victims.append(conn.sock)
        for sock in victims:
            _kill(sock)


class _Conn:
    """Запись реестра: сокет, адрес, начало, занятость обработчиком/отправкой."""

    def __init__(self, sock: socket.socket, started: float, addr: str = "") -> None:
        self.sock = sock
        self.started = started
        self.addr = addr
        self.busy = False
        self.sending_since: float | None = None


def _kill(sock: socket.socket) -> None:
    """Обрывает сокет из другого потока; ошибки не важны."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _response(status: str, body: bytes, content_type: str) -> bytes:
    """Собирает ответ HTTP/1.1 с заголовками безопасности."""
    head = [f"HTTP/1.1 {status}", f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}"]
    head += [f"{name}: {value}" for name, value in SECURITY_HEADERS]
    return ("\r\n".join(head) + "\r\n\r\n").encode("ascii") + body


def _read_head(tls: ssl.SSLSocket, started: float) -> bytes | None:
    """Читает начало запроса до пустой строки; None — слишком длинно, мусор или время."""
    data = b""
    while b"\r\n\r\n" not in data and b"\n\n" not in data:
        remaining = CONNECTION_TIMEOUT - (time.monotonic() - started)
        if remaining <= 0:
            return None
        tls.settimeout(remaining)
        chunk = tls.recv(4096)
        if not chunk:
            return None
        data += chunk
        first_end = data.find(b"\n")
        if (first_end if first_end >= 0 else len(data)) > MAX_REQUEST_LINE:
            return None
        if len(data) > MAX_HEAD:
            return None
    return data


def _parse(head: bytes) -> tuple[str, dict[str, list[str]]] | None:
    """Разбирает строку запроса. Возвращает (путь, параметры) только для GET."""
    line = head.split(b"\n", 1)[0].rstrip(b"\r")
    try:
        text = line.decode("ascii")
    except UnicodeDecodeError:
        return None
    parts = text.split(" ")
    if len(parts) != 3 or parts[0] != "GET" or not parts[2].startswith("HTTP/1."):
        return None
    target = parts[1]
    path, _, query = target.partition("?")
    try:
        params = parse_qs(query, keep_blank_values=True, max_num_fields=MAX_QUERY_FIELDS)
    except ValueError:
        return None
    return path, params


def _state_of(params: dict[str, list[str]]) -> str:
    """Значение state из параметров возврата (пусто, если его нет или он не один)."""
    values = params.get("state", [])
    return values[0] if len(values) == 1 else ""


def _decide(srv: _Server, conn_id: int, params: dict[str, list[str]]) -> bytes | None:
    """Зовёт handler под замком. Возвращает страницу итога или None (обычный 404).

    Пока handler работает, соединение помечено занятым: его не рвёт ни sweep, ни вытеснение.
    Так же ждёт итога повтор с ТЕМ ЖЕ state; чужой запрос ждёт недолго и места не держит.
    После срока (srv.closed) новых вызовов handler нет.
    Повтор с тем же state после итога (человек обновил страницу) получает ту же страницу,
    второго обмена кода нет; повтор во время обмена ждёт его итога.
    """
    state = _state_of(params)
    with srv.lock:
        same_running = bool(state) and state == srv.running_state
        srv.set_busy_locked(conn_id, same_running)
    if not srv.handler_lock.acquire(
            timeout=HANDLER_WAIT if same_running else CONNECTION_TIMEOUT):
        srv.set_busy(conn_id, False)
        return None
    try:
        srv.set_busy(conn_id, True)
        with srv.lock:
            if srv.finished:
                same = bool(state) and state == srv.final_state
                srv.set_busy_locked(conn_id, False)
                return srv.final_page if same else None
            if srv.closed:
                srv.set_busy_locked(conn_id, False)
                return None
            srv.handler_idle.clear()
            srv.running_state = state
        try:
            try:
                outcome = srv.handler(params)
                finish, success = bool(outcome[0]), bool(outcome[1])
            except Exception as exc:  # ошибка обработчика не должна вешать ожидание
                log.error("обработчик возврата упал: %s", type(exc).__name__)
                srv.failure = exc
                finish, success = True, False
            page = (PAGE_OK if success else PAGE_FAIL) if finish else None
            with srv.lock:
                srv.running_state = ""
                if finish:
                    srv.finished = True
                    srv.final_state = state
                    srv.final_page = page
        finally:
            srv.handler_idle.set()
        if not finish:
            srv.set_busy(conn_id, False)
        return page
    finally:
        srv.handler_lock.release()


def form_csp(hosts: tuple[str, ...] = ()) -> str:
    """Content-Security-Policy формы: ``form-action`` - своя страница и https-домены сервиса."""
    good = [h for h in hosts if isinstance(h, str) and HOST_RE.fullmatch(h)]
    return FORM_CSP.format(extra="".join(f" https://{h}" for h in good))


def _form_response(status: str, body: bytes, content_type: str = "text/html; charset=utf-8",
                   location: str = "", hosts: tuple[str, ...] = ()) -> bytes:
    """Ответ формы: заголовки из контракта (и ``Location`` для 303)."""
    head = [f"HTTP/1.1 {status}", f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}"]
    if location:
        head.append(f"Location: {location}")
    head.append(f"Content-Security-Policy: {form_csp(hosts)}")
    head += [f"{name}: {value}" for name, value in FORM_SECURITY_HEADERS]
    return ("\r\n".join(head) + "\r\n\r\n").encode("ascii") + body


def _form_status(status: str) -> bytes:
    """Короткий текстовый ответ формы (ошибка запроса)."""
    return _form_response(status, f"{status}\n".encode("ascii"), "text/plain; charset=utf-8")


def _split_head(data: bytes) -> tuple[bytes, bytes]:
    """Делит прочитанное на заголовки и уже пришедшее начало тела."""
    for sep in (b"\r\n\r\n", b"\n\n"):
        idx = data.find(sep)
        if idx >= 0:
            return data[:idx], data[idx + len(sep):]
    return data, b""


def _request_line(head: bytes) -> tuple[str, str] | None:
    """(метод, цель) из первой строки запроса; None - строка негодна."""
    line = head.split(b"\n", 1)[0].rstrip(b"\r")
    try:
        parts = line.decode("ascii").split(" ")
    except UnicodeDecodeError:
        return None
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        return None
    return parts[0], parts[1]


def _headers_of(head: bytes) -> dict[str, str] | None:
    """Заголовки запроса (имена в нижнем регистре); повтор имени или мусор - None."""
    out: dict[str, str] = {}
    try:
        lines = head.decode("ascii").replace("\r\n", "\n").split("\n")[1:]
    except UnicodeDecodeError:
        return None
    for line in lines:
        name, sep, value = line.partition(":")
        name = name.strip().lower()
        if not sep or not name:
            return None
        if name in out:
            return None
        out[name] = value.strip()
    return out


def _read_body(tls: ssl.SSLSocket, first: bytes, length: int, started: float) -> bytes | None:
    """Дочитывает тело до ``length`` байт в пределах срока соединения; None - не вышло."""
    body = first[:length]
    while len(body) < length:
        remaining = CONNECTION_TIMEOUT - (time.monotonic() - started)
        if remaining <= 0:
            return None
        tls.settimeout(remaining)
        chunk = tls.recv(min(RECV_STEP, length - len(body)))
        if not chunk:
            return None
        body += chunk
    return body


def _safe_location(value: object) -> str | None:
    """Адрес для 303: https, без пробелов, управляющих и не-ASCII символов; иначе None."""
    if not isinstance(value, str) or not value.startswith("https://") or len(value) > MAX_HEAD:
        return None
    if any(c <= " " or c >= "\x7f" for c in value):
        return None
    return value


def _form_reply(srv: _Server, tls: ssl.SSLSocket, head_data: bytes, started: float,
                conn_id: int) -> bytes | None:
    """Ответ на запрос к форме либо None, если запрос не к форме (идёт обычным путём).

    К форме относится только запрос с целью, ТОЧНО равной ``form.path`` (без запроса и
    фрагмента). GET отдаёт форму, POST - проверка и сохранение; сгоревший путь - 404.
    """
    form = srv.form
    assert form is not None
    head, rest = _split_head(head_data)
    line = _request_line(head)
    if line is None or line[1] != form.path:
        return None
    method = line[0]
    if method not in ("GET", "POST") or srv.form_burned or srv.closed:
        return _response("404 Not Found", PAGE_NOT_FOUND, "text/plain; charset=utf-8")
    try:
        if method == "GET":
            return _form_response("200 OK", form.page(False), hosts=form.redirect_hosts)
        return _form_post(srv, form, tls, head, rest, started, conn_id)
    except (OSError, ssl.SSLError):
        raise
    except Exception as exc:  # ошибка вызывающего не должна вешать ожидание
        log.error("обработчик формы упал: %s", type(exc).__name__)
        return _form_status("500 Internal Server Error")


def _form_post(srv: _Server, form: FormRoute, tls: ssl.SSLSocket, head: bytes, rest: bytes,
               started: float, conn_id: int) -> bytes:
    """POST формы: проверка заголовков и размера, чтение тела, submit, 303 или форма с ошибкой."""
    headers = _headers_of(head)
    if headers is None or "transfer-encoding" in headers:
        return _form_status("400 Bad Request")
    if headers.get("content-type", "").split(";")[0].strip().lower() != FORM_CONTENT_TYPE:
        return _form_status("415 Unsupported Media Type")
    length_text = headers.get("content-length", "")
    if not length_text.isascii() or not length_text.isdigit():
        return _form_status("411 Length Required")
    length = int(length_text)
    if length > MAX_FORM_BODY:
        return _form_status("413 Payload Too Large")
    body = _read_body(tls, rest, length, started)
    if body is None:
        return _form_status("400 Bad Request")
    try:
        fields = parse_qs(body.decode("ascii"), keep_blank_values=True,
                          max_num_fields=MAX_QUERY_FIELDS)
    except (UnicodeDecodeError, ValueError):
        return _form_response("200 OK", form.page(True), hosts=form.redirect_hosts)
    srv.set_busy(conn_id, True)  # запись секрета не обрывается sweep
    with srv.form_lock:
        if srv.form_burned or srv.closed:
            return _response("404 Not Found", PAGE_NOT_FOUND, "text/plain; charset=utf-8")
        target = form.submit(fields)
        if target is None:
            return _form_response("200 OK", form.page(True), hosts=form.redirect_hosts)
        location = _safe_location(target)
        if location is None:
            log.error("адрес перехода формы отвергнут")
            return _form_status("500 Internal Server Error")
        srv.form_burned = True
    return _form_response(STATUS_SEE_OTHER, b"", location=location,
                          hosts=form.redirect_hosts)


def _serve_connection(srv: _Server, conn: socket.socket, conn_id: int) -> None:
    """Обслуживает одно соединение в своём потоке; любые ошибки гасятся здесь."""
    started = time.monotonic()
    page: bytes | None = None
    tls: ssl.SSLSocket | None = None
    try:
        conn.settimeout(CONNECTION_TIMEOUT)
        tls = srv.ctx.wrap_socket(conn, server_side=True, do_handshake_on_connect=False)
        srv.set_sock(conn_id, tls)  # реестр хранит обёрнутый сокет: его и рвёт sweep
        tls.do_handshake()
        head = _read_head(tls, started)
        if head is None:
            return
        if srv.form is not None:
            reply = _form_reply(srv, tls, head, started, conn_id)
            if reply is not None:  # запрос к форме: итог ожидания она не завершает
                srv.set_busy(conn_id, True, sending=True)
                tls.sendall(reply)
                return
        parsed = _parse(head)
        if parsed is not None and parsed[0] == srv.path:
            page = _decide(srv, conn_id, parsed[1])
        srv.set_busy(conn_id, True, sending=True)  # отправка — со своим пределом
        if page is not None:
            tls.sendall(_response("200 OK", page, "text/html; charset=utf-8"))
        else:
            tls.sendall(_response("404 Not Found", PAGE_NOT_FOUND, "text/plain; charset=utf-8"))
    except (OSError, ssl.SSLError, ValueError):
        pass  # мусор вместо TLS, обрыв, таймаут — ожидание не сбивается
    finally:
        srv.unregister(conn_id)
        # wrap_socket забирает дескриптор у conn: закрывать нужно обёрнутый сокет.
        for sock in (tls, conn):
            try:
                if sock is not None:
                    sock.close()
            except OSError:
                pass
        if page is not None:
            srv.done.set()  # итог: главный поток закроет порт уже после ответа


def serve_once(listener: socket.socket, cert: Any, path: str, handler: Handler,
               deadline: float, form: FormRoute | None = None) -> str:
    """Ждёт один верный возврат на уже открытом порту и закрывает порт.

    Принимает только GET точного `path`; всё остальное получает обычный 404 и ожидание
    продолжается. handler вызывается не параллельно и после завершения больше никогда.

    Args:
        listener: слушающий сокет (от open_port); закрывается при любом выходе.
        cert: объект с атрибутами cert и key — пути к цепочке и ключу (direct_acme.Certificate).
        path: путь возврата, например "/connect/callback".
        handler: handler(params) -> (завершить, удачно); params — словарь списков значений.
            (False, ...) — запрос чужой, ждём дальше. Исключение обработчика завершает
            ожидание страницей «Не получилось» и пробрасывается наружу.
        deadline: момент окончания по time.monotonic() (абсолютный, не длительность).
        form: необязательная форма ввода на своём одноразовом пути (``FormRoute``): GET и POST
            только на точный ``form.path``, после успешного POST путь отвечает 404. Форма итог
            ожидания не завершает: он по-прежнему приходит от ``handler``. Без ``form``
            поведение прежнее.

    Returns:
        "done" — возврат обработан; "timeout" — время вышло.
    """
    srv: _Server | None = None
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(cert.cert), str(cert.key))
        srv = _Server(ctx, path, handler, form)
        listener.settimeout(ACCEPT_TICK)
        while not srv.done.is_set() and time.monotonic() < deadline:
            try:
                conn, addr = listener.accept()
            except (socket.timeout, BlockingIOError):
                srv.sweep()
                continue
            except OSError:
                time.sleep(ACCEPT_TICK)  # например, не хватило дескрипторов
                srv.sweep()
                continue
            conn_id = srv.register(conn, address_key(str(addr[0])) if addr else "")
            if conn_id is None:
                _kill(conn)  # лимит соединений
                continue
            threading.Thread(target=_serve_connection, args=(srv, conn, conn_id),
                             daemon=True).start()
            srv.sweep()
        # Срок вышел (или итог получен): порт закрываем сразу, новых вызовов handler нет.
        with srv.lock:
            srv.closed = True
        listener.close()
        _wait_running_handler(srv)
        _drain_accepted(srv)
        result = RESULT_DONE if srv.done.is_set() else RESULT_TIMEOUT
    finally:
        try:
            listener.close()
        except OSError:
            pass
        if srv is not None:
            srv.sweep(force_all=True)
    if srv.failure is not None:
        raise srv.failure
    return result


def _wait_running_handler(srv: _Server) -> None:
    """Если handler уже работает с верным возвратом — ждём его и отправку ответа.

    Ключ при этом уже сохранён, поэтому честный итог — «done», а не «timeout». Предел —
    HANDLER_WAIT на handler и CONNECTION_TIMEOUT на отправку.
    """
    end = time.monotonic() + HANDLER_WAIT
    while not srv.handler_idle.wait(ACCEPT_TICK):
        srv.sweep()
        if time.monotonic() > end:
            return
    with srv.lock:
        decided = srv.finished
    if decided:
        send_end = time.monotonic() + CONNECTION_TIMEOUT * 2
        while not srv.done.wait(ACCEPT_TICK):
            srv.sweep()
            if time.monotonic() > send_end:
                break


def _drain_accepted(srv: _Server) -> None:
    """После итога коротко ждёт соединения, занятые ответом (в том числе ждавшие итога обмена)."""
    with srv.lock:
        decided = srv.finished
    if not decided:
        return
    end = time.monotonic() + RESULT_GRACE
    while time.monotonic() < end:
        with srv.lock:
            if not any(conn.busy for conn in srv.active.values()):
                return
        time.sleep(SWEEP_TICK / 4)


# ── Аварийный предел (SIGALRM) ───────────────────────────────────────────────
_previous_alarm: list[Any] = []


def _on_alarm(_signum: int, _frame: Any) -> None:
    """Аварийный выход: ядро закроет порт вместе с процессом."""
    os._exit(DEADLINE_EXIT_CODE)


def arm_deadline(seconds: float) -> None:
    """Включает аварийный предел: через seconds секунд процесс завершается кодом 124.

    Страхует от зависания там, где обычный deadline не сработал. Только основной поток.

    Args:
        seconds: предел в секундах, положительный.
    """
    if seconds <= 0:
        raise ValueError("предел должен быть положительным")
    _previous_alarm.append(signal.signal(signal.SIGALRM, _on_alarm))
    signal.setitimer(signal.ITIMER_REAL, seconds)


def disarm() -> None:
    """Снимает аварийный предел и возвращает прежний обработчик SIGALRM."""
    signal.setitimer(signal.ITIMER_REAL, 0)
    if _previous_alarm:
        signal.signal(signal.SIGALRM, _previous_alarm.pop())
