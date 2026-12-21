#!/usr/bin/env python3
"""Сервисы «через своё приложение человека» (Instagram, Threads): данные, секрет, вход, продление.

У LabOps своих приложений у этих сервисов нет: человек регистрирует приложение сам и вводит
идентификатор и секрет на странице агента (``direct_page`` с формой). Модуль:

* читает ``apps.json`` и проверяет каждую запись (https, домены из ``hosts``, тексты);
* хранит приложение человека в ``<workspace>/secrets/connect-apps/<key>.json`` (0700/0600);
* собирает ссылку «Разрешить», обменивает код на короткий, затем на долгий ключ;
* продлевает долгий ключ и даёт два-три инструмента только для чтения.

Секрет приложения и ключи не попадают в журнал, ``repr``, тексты исключений и ответы: ошибки
несут только фиксированные тексты, адреса запросов нигде не пишутся (``direct_http`` их тоже
не пишет).
"""

from __future__ import annotations

import copy
import fcntl
import hmac
import json
import logging
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import direct_http
from direct_http import NetError, Transport
from direct_oauth import OAuthError, TokenRejected
from direct_store import FILE_MODE, Connection, atomic_write, check_key, ensure_dir

LOG = logging.getLogger("direct_apps")

APPS_FILE = "apps.json"
SUBDIR = Path("secrets") / "connect-apps"
KIND_APP = "app"
FLAVOR_INSTAGRAM, FLAVOR_THREADS = "meta_instagram", "meta_threads"
FLAVORS = (FLAVOR_INSTAGRAM, FLAVOR_THREADS)

# Пределы тестов описания (P7): шагов не больше, текст не длиннее, без управляющих символов.
MAX_STEPS = 8
MAX_TEXT_CHARS = 400
MAX_LABEL_CHARS = 100
MAX_PATTERN_CHARS = 200
MAX_ALIASES = 20
MAX_FIELD_VALUE = 128          # пределы значений формы (длинные шаблоны всё равно не пройдут)
MIN_STATE_CHARS = 22           # 22 символа base64url = 132 бита (требование: не меньше 128)
STATE_CHARS = re.compile(r"[A-Za-z0-9_-]+")

# Сроки продления (P4).
REFRESH_WINDOW_S = 7 * 86400.0
REFRESH_MIN_AGE_S = 24 * 3600.0

# Сеть: срок и пределы размера ответа.
REQUEST_TIMEOUT_S = 15.0
MAX_TOKEN_RESPONSE = 64 * 1024
MAX_API_RESPONSE = 256 * 1024
HTTP_OK_MIN, HTTP_OK_MAX = 200, 299
HTTP_REJECT = (400, 401)
HTTP_UNAUTHORIZED = 401
HTTP_SERVER_ERROR_MIN = 500
HTTP_TOO_MANY = 429
OAUTH_ERROR_CODE = 190         # у Meta: ключ недействителен
FORM_HEADERS = {"Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json"}
JSON_HEADERS = {"Accept": "application/json"}

# Инструменты (P5).
LIMIT_MIN, LIMIT_MAX, LIMIT_DEFAULT = 1, 25, 10
MAX_FIELD_CHARS = 2000         # значение поля из ответа сервиса обрезается до этого
TEXT_FIELD_TYPES = (str, int, float, bool)
TOOL_PROFILE = "profile"
TOOL_RECENT = {FLAVOR_INSTAGRAM: "recent_media", FLAVOR_THREADS: "recent_posts"}

# Версии и поля запросов к сервису: закреплены в коде, ввод человека в адрес не попадает.
API_VERSION = {FLAVOR_INSTAGRAM: "v23.0", FLAVOR_THREADS: "v1.0"}
PROFILE_FIELDS = {
    FLAVOR_INSTAGRAM: ("user_id", "username", "name", "account_type", "profile_picture_url",
                       "followers_count", "follows_count", "media_count"),
    FLAVOR_THREADS: ("id", "username", "name", "threads_profile_picture_url",
                     "threads_biography"),
}
RECENT_FIELDS = {
    FLAVOR_INSTAGRAM: ("id", "caption", "media_type", "permalink", "timestamp",
                       "like_count", "comments_count"),
    FLAVOR_THREADS: ("id", "text", "media_type", "permalink", "timestamp", "username",
                     "shortcode", "is_quote_post"),
}
RECENT_PATH = {FLAVOR_INSTAGRAM: "me/media", FLAVOR_THREADS: "me/threads"}
GRANT_EXCHANGE = {FLAVOR_INSTAGRAM: "ig_exchange_token", FLAVOR_THREADS: "th_exchange_token"}
GRANT_REFRESH = {FLAVOR_INSTAGRAM: "ig_refresh_token", FLAVOR_THREADS: "th_refresh_token"}

FORM_ERROR_TEXT = "Значения не подошли по виду. Проверьте и введите их снова."
FORM_TITLE = "Подключение приложения"
SUBMIT_TEXT = "Отправить"

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


class AppError(OAuthError):
    """Ошибка работы с приложением человека; текст безопасен для показа."""


class Unauthorized(Exception):
    """Сервис не принял ключ (401 или код 190): вызывающий повторяет один раз с новым ключом."""


# --- описание сервисов ---------------------------------------------------------------------
@dataclass(frozen=True)
class AppService:
    """Закреплённое описание сервиса из блока ``app`` записи ``apps.json``."""

    key: str
    flavor: str
    name: str
    aliases: tuple[str, ...]
    authorize_url: str
    token_url: str
    exchange_url: str
    refresh_url: str
    api_base: str
    hosts: tuple[str, ...]
    scopes: tuple[str, ...]
    client_id_re: re.Pattern[str]
    secret_re: re.Pattern[str]
    id_label: str
    secret_label: str
    limits: str
    steps: tuple[str, ...]
    if_stuck: str
    done: str


def normalize(text: str) -> str:
    """Сравнимая форма имени (как ``connect_service.normalize``): без регистра и знаков."""
    import unicodedata
    text = unicodedata.normalize("NFKC", text.replace("™", "").replace("®", ""))
    return re.sub(r"[\W_]+", "", text.casefold())


def _text(value: Any, limit: int = MAX_TEXT_CHARS, empty: bool = False) -> str:
    """Текст для человека: строка, без управляющих символов, не длиннее ``limit``."""
    if not isinstance(value, str) or (not value.strip() and not empty):
        raise AppError("недопустимый текст описания")
    if len(value) > limit or _CONTROL.search(value):
        raise AppError("недопустимый текст описания")
    return value


def validate_steps(steps: Any) -> tuple[str, ...]:
    """Шаги для человека: список из 1..8 текстов, каждый до 400 символов, без управляющих.

    Raises:
        AppError: список негоден.
    """
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise AppError("недопустимый список шагов")
    return tuple(_text(step) for step in steps)


def _url(value: Any, hosts: tuple[str, ...]) -> str:
    """https, домен из ``hosts``, без порта, данных для входа, запроса и фрагмента."""
    if not isinstance(value, str) or _CONTROL.search(value) or " " in value:
        raise AppError("адрес сервиса не прошёл проверку")
    parts = urlsplit(value)
    try:
        port = parts.port
    except ValueError as error:
        raise AppError("адрес сервиса не прошёл проверку") from error
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or "@" in parts.netloc or port is not None
            or host not in hosts or parts.fragment or parts.query
            or ":" in parts.netloc):
        raise AppError("адрес сервиса не прошёл проверку")
    return value


def _pattern(value: Any) -> re.Pattern[str]:
    """Шаблон значения формы: короткий, компилируется, обязательно с границами."""
    if not isinstance(value, str) or not value or len(value) > MAX_PATTERN_CHARS:
        raise AppError("недопустимый шаблон")
    if not (value.startswith("^") and value.endswith("$")):
        raise AppError("недопустимый шаблон")
    try:
        return re.compile(value, re.ASCII)
    except re.error as error:
        raise AppError("недопустимый шаблон") from error


def _parse_service(item: Any) -> AppService:
    """Одна запись ``apps.json`` -> ``AppService``; любой дефект - ``AppError``."""
    if not isinstance(item, Mapping) or not isinstance(item.get("app"), Mapping):
        raise AppError("запись без блока app")
    block = item["app"]
    key = check_key_safe(block.get("key"))
    flavor = block.get("flavor")
    if flavor not in FLAVORS:
        raise AppError("неизвестный вид сервиса")
    hosts_raw = block.get("hosts")
    if not isinstance(hosts_raw, list) or not hosts_raw or not all(
            isinstance(h, str) and h and h == h.lower() and re.fullmatch(r"[a-z0-9.-]+", h)
            for h in hosts_raw):
        raise AppError("недопустимые домены")
    hosts = tuple(hosts_raw)
    scopes_raw = block.get("scopes")
    if not isinstance(scopes_raw, list) or not scopes_raw or not all(
            isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_.:-]+", s) for s in scopes_raw):
        raise AppError("недопустимые разрешения")
    aliases_raw = item.get("aliases", [])
    if not isinstance(aliases_raw, list) or len(aliases_raw) > MAX_ALIASES:
        raise AppError("недопустимые псевдонимы")
    aliases = tuple(_text(a, MAX_LABEL_CHARS) for a in aliases_raw)
    return AppService(
        key=key, flavor=flavor, name=_text(item.get("name"), MAX_LABEL_CHARS), aliases=aliases,
        authorize_url=_url(block.get("authorize_url"), hosts),
        token_url=_url(block.get("token_url"), hosts),
        exchange_url=_url(block.get("exchange_url"), hosts),
        refresh_url=_url(block.get("refresh_url"), hosts),
        api_base=_url(block.get("api_base"), hosts),
        hosts=hosts, scopes=tuple(scopes_raw),
        client_id_re=_pattern(block.get("client_id_pattern")),
        secret_re=_pattern(block.get("secret_pattern")),
        id_label=_text(block.get("id_label"), MAX_LABEL_CHARS),
        secret_label=_text(block.get("secret_label"), MAX_LABEL_CHARS),
        limits=_text(item.get("limits")), steps=validate_steps(item.get("steps")),
        if_stuck=_text(item.get("if_stuck"), empty=True),
        done=_text(item.get("done"), empty=True))


def check_key_safe(key: Any) -> str:
    """Имя подключения по правилам хранилища; иначе ``AppError``."""
    try:
        return check_key(key)  # type: ignore[arg-type]
    except Exception as error:  # noqa: BLE001 - StoreError любого вида
        raise AppError("недопустимое имя сервиса") from error


def load_apps(path: Path | None = None) -> list[AppService]:
    """Сервисы из ``apps.json``; негодная запись отбрасывается (нет файла - пустой список)."""
    source = Path(path) if path else Path(__file__).with_name(APPS_FILE)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("services") if isinstance(data, dict) else None
    result: list[AppService] = []
    for item in items if isinstance(items, list) else []:
        try:
            svc = _parse_service(item)
        except AppError:
            LOG.warning("запись apps.json отброшена как негодная")
            continue
        if all(svc.key != other.key for other in result):
            result.append(svc)
    return result


def find_app(name: str, apps: list[AppService]) -> AppService | None:
    """Сервис по имени, ключу или псевдониму (сравнение через ``normalize``)."""
    wanted = normalize(name or "")
    if not wanted:
        return None
    for svc in apps:
        if wanted in {normalize(svc.name), normalize(svc.key),
                      *(normalize(alias) for alias in svc.aliases)}:
            return svc
    return None


def person_texts(svc: AppService, redirect_uri: str) -> dict[str, Any]:
    """Тексты для человека с подставленным ``{redirect_uri}``.

    Подстановка простая (не ``str.format``): в текстах могут быть другие фигурные скобки.
    """
    if not isinstance(redirect_uri, str) or _CONTROL.search(redirect_uri):
        raise AppError("недопустимый адрес возврата")

    def put(text: str) -> str:
        return text.replace("{redirect_uri}", redirect_uri)

    return {"limits": put(svc.limits), "steps": [put(s) for s in svc.steps],
            "if_stuck": put(svc.if_stuck), "done": put(svc.done)}


# --- хранение приложения человека ----------------------------------------------------------
@dataclass
class AppRecord:
    """Приложение человека: адрес возврата, идентификатор и секрет. ``repr`` без секрета."""

    key: str
    redirect_uri: str
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    created_at: float = 0.0

    @property
    def ready(self) -> bool:
        """Есть и идентификатор, и секрет."""
        return bool(self.client_id and self.client_secret)

    def __repr__(self) -> str:
        """Только безопасные поля."""
        return f"AppRecord(key={self.key!r}, ready={self.ready})"

    __str__ = __repr__


class AppStore:
    """Хранилище приложений агента: ``<workspace>/secrets/connect-apps/<key>.json``.

    Папка 0700, файл 0600, запись атомарная с fsync, чтение без перехода по ссылкам.
    """

    def __init__(self, workspace: Path, clock: Callable[[], float] = time.time) -> None:
        self.dir = Path(workspace) / SUBDIR
        self._clock = clock

    def _path(self, key: str) -> Path:
        return self.dir / f"{check_key_safe(key)}.json"

    def get(self, key: str) -> AppRecord | None:
        """Запись или None: нет файла, не 0600, чужой владелец, ссылка, мусор (без содержимого
        в журнале)."""
        path = self._path(key)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError:
            LOG.warning("файл приложения отвергнут: ссылка или нет доступа (%s)", key)
            return None
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != FILE_MODE):
                LOG.warning("файл приложения отвергнут: права или владелец (%s)", key)
                return None
            with os.fdopen(fd, "rb", closefd=False) as handle:
                raw = handle.read(MAX_TOKEN_RESPONSE)
        finally:
            os.close(fd)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            LOG.warning("файл приложения не разобран (%s)", key)
            return None
        return self._record(key, data)

    @staticmethod
    def _record(key: str, data: Any) -> AppRecord | None:
        """Запись из словаря файла; чужой ключ или неверные типы - None."""
        if not isinstance(data, dict) or data.get("key") != key:
            return None
        uri, cid = data.get("redirect_uri"), data.get("client_id", "")
        secret, created = data.get("client_secret", ""), data.get("created_at", 0.0)
        if not (isinstance(uri, str) and isinstance(cid, str) and isinstance(secret, str)
                and isinstance(created, (int, float)) and not isinstance(created, bool)):
            return None
        return AppRecord(key, uri, cid, secret, float(created))

    def _write(self, rec: AppRecord) -> None:
        atomic_write(self._path(rec.key), {
            "key": rec.key, "redirect_uri": rec.redirect_uri, "client_id": rec.client_id,
            "client_secret": rec.client_secret, "created_at": rec.created_at})

    def _locked(self, key: str):  # noqa: ANN202 - контекстный менеджер
        """Блокировка на запись между процессами."""
        return _FileLock(self.dir, check_key_safe(key))

    def begin(self, key: str, redirect_uri: str) -> AppRecord:
        """Начинает приложение: запись с тем же адресом возврата остаётся как есть.

        Другой адрес возврата - адрес заменяется, идентификатор и секрет сбрасываются
        (приложение человека настроено на прежний адрес).
        """
        if not isinstance(redirect_uri, str) or not redirect_uri.startswith("https://") \
                or _CONTROL.search(redirect_uri):
            raise AppError("недопустимый адрес возврата")
        with self._locked(key):
            current = self.get(key)
            if current is not None and current.redirect_uri == redirect_uri:
                return current
            rec = AppRecord(key, redirect_uri, created_at=self._clock())
            self._write(rec)
            return rec

    def save_creds(self, key: str, client_id: str, client_secret: str) -> AppRecord:
        """Сохраняет идентификатор и секрет; только в уже начатую запись.

        Raises:
            AppError: записи нет или значения не строки.
        """
        if not (isinstance(client_id, str) and isinstance(client_secret, str)
                and client_id and client_secret):
            raise AppError("недопустимые данные приложения")
        with self._locked(key):
            current = self.get(key)
            if current is None:
                raise AppError("приложение не начато")
            rec = replace(current, client_id=client_id, client_secret=client_secret)
            self._write(rec)
            return rec

    def forget(self, key: str) -> bool:
        """Удаляет файл приложения; истина, если он был."""
        with self._locked(key):
            try:
                os.unlink(self._path(key))
            except FileNotFoundError:
                return False
            return True


class _FileLock:
    """``flock`` на файле в папке приложений (папка создаётся с 0700)."""

    def __init__(self, directory: Path, key: str) -> None:
        self.directory, self.key = directory, key
        self.fd = -1

    def __enter__(self) -> None:
        ensure_dir(self.directory)
        self.fd = os.open(self.directory / f".{self.key}.lock", os.O_RDWR | os.O_CREAT, FILE_MODE)
        fcntl.flock(self.fd, fcntl.LOCK_EX)

    def __exit__(self, *_exc: object) -> None:
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


# --- форма ---------------------------------------------------------------------------------
def check_form(svc: AppService, fields_: Mapping[str, list[str]]) -> tuple[str, str] | None:
    """(client_id, client_secret), если поля ровно те и значения по шаблонам; иначе None."""
    if not isinstance(fields_, Mapping) or set(fields_) != {"client_id", "client_secret"}:
        return None
    values: list[str] = []
    for name, pattern in (("client_id", svc.client_id_re), ("client_secret", svc.secret_re)):
        got = fields_[name]
        if not isinstance(got, list) or len(got) != 1 or not isinstance(got[0], str):
            return None
        if len(got[0]) > MAX_FIELD_VALUE or not pattern.fullmatch(got[0]):
            return None
        values.append(got[0])
    return values[0], values[1]


def form_page(svc: AppService, redirect_uri: str, error: bool) -> bytes:
    """HTML формы: без внешних ресурсов и скриптов; все подставляемые строки экранированы."""
    e = lambda text: escape(text, quote=True)  # noqa: E731
    note = f'<p class="err" role="alert">{e(FORM_ERROR_TEXT)}</p>' if error else ""
    html = (
        '<!doctype html>\n<html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<link rel="icon" href="data:,">'
        f"<title>{e(FORM_TITLE)}: {e(svc.name)}</title>"
        "<style>body{font-family:sans-serif;max-width:32em;margin:2em auto;padding:0 1em}"
        "label{display:block;margin:1em 0 .3em}input{width:100%;box-sizing:border-box;"
        "padding:.5em;font-size:1em}.err{color:#b00020}button{margin-top:1.5em;"
        "padding:.6em 1.2em;font-size:1em}</style></head><body>"
        f"<h1>{e(FORM_TITLE)}: {e(svc.name)}</h1>"
        f"<p>Адрес возврата, который должен быть указан в приложении: "
        f"<code>{e(redirect_uri)}</code></p>{note}"
        '<form method="post" enctype="application/x-www-form-urlencoded" autocomplete="off">'
        f'<label for="client_id">{e(svc.id_label)}</label>'
        '<input id="client_id" name="client_id" type="text" inputmode="numeric" '
        f'maxlength="{MAX_FIELD_VALUE}" autocomplete="off" required>'
        f'<label for="client_secret">{e(svc.secret_label)}</label>'
        '<input id="client_secret" name="client_secret" type="password" '
        f'maxlength="{MAX_FIELD_VALUE}" autocomplete="off" required>'
        f'<button type="submit">{e(SUBMIT_TEXT)}</button></form></body></html>\n')
    return html.encode("utf-8")


# --- вход ----------------------------------------------------------------------------------
def authorize_url(svc: AppService, client_id: str, redirect_uri: str, state: str) -> str:
    """Ссылка «Разрешить»: адрес из ``apps.json`` + client_id, redirect_uri, scope, state.

    Raises:
        AppError: client_id не по шаблону, state короче 128 бит или с недопустимыми символами,
            адрес возврата не https.
    """
    if not isinstance(client_id, str) or not svc.client_id_re.fullmatch(client_id):
        raise AppError("недопустимый идентификатор приложения")
    if (not isinstance(state, str) or len(state) < MIN_STATE_CHARS
            or not STATE_CHARS.fullmatch(state)):
        raise AppError("недопустимое состояние входа")
    if (not isinstance(redirect_uri, str) or not redirect_uri.startswith("https://")
            or _CONTROL.search(redirect_uri) or " " in redirect_uri):
        raise AppError("недопустимый адрес возврата")
    base = _url(svc.authorize_url, svc.hosts)
    query = urlencode([("client_id", client_id), ("redirect_uri", redirect_uri),
                       ("scope", ",".join(svc.scopes)), ("response_type", "code"),
                       ("state", state)], quote_via=quote)
    return f"{base}?{query}"


def states_equal(left: str, right: str) -> bool:
    """Сравнение state за постоянное время."""
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _json(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def _error_code(data: Any) -> int | None:
    """Числовой код ошибки из ответа Meta (``error.code`` или ``code``)."""
    if not isinstance(data, dict):
        return None
    err = data.get("error")
    code = err.get("code") if isinstance(err, dict) else data.get("code")
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _has_error(data: Any) -> bool:
    return isinstance(data, dict) and ("error" in data or "error_type" in data
                                       or "error_message" in data)


def _token_answer(resp: direct_http.Response) -> dict[str, Any]:
    """Тело удачного ответа с ключом либо исключение нужного вида (без тел и кодов в тексте)."""
    data = _json(resp.body)
    ok = HTTP_OK_MIN <= resp.status <= HTTP_OK_MAX
    if ok and isinstance(data, dict) and not _has_error(data):
        return data
    if resp.status in HTTP_REJECT or _error_code(data) == OAUTH_ERROR_CODE:
        if _has_error(data):
            raise TokenRejected("сервис отверг ключ или приложение")
        raise OAuthError("сервис отклонил запрос")
    if resp.status >= HTTP_SERVER_ERROR_MIN or resp.status == HTTP_TOO_MANY:
        raise NetError("сервис временно недоступен")
    raise OAuthError("сервис отклонил запрос")


def _short_key(data: dict[str, Any]) -> str:
    """Короткий ключ из ответа: плоский объект или ``{"data": [{...}]}``."""
    item: Any = data
    if isinstance(data.get("data"), list):
        item = data["data"][0] if data["data"] else None
    token = item.get("access_token") if isinstance(item, dict) else None
    if not isinstance(token, str) or not token:
        raise OAuthError("в ответе нет ключа доступа")
    return token


def _long_key(data: dict[str, Any], now: float) -> tuple[str, float]:
    """(ключ, момент окончания) из ответа долгого ключа или продления."""
    token, expires_in = data.get("access_token"), data.get("expires_in")
    if not isinstance(token, str) or not token:
        raise OAuthError("в ответе нет ключа доступа")
    if (isinstance(expires_in, bool) or not isinstance(expires_in, (int, float))
            or expires_in <= 0):
        raise OAuthError("некорректный срок ключа")
    return token, now + float(expires_in)


def _flavor_of(conn: Connection) -> str:
    """Вид сервиса подключения; у старых объектов без поля - по домену продления."""
    flavor = getattr(conn, "flavor", "")
    if flavor in FLAVORS:
        return flavor
    host = (urlsplit(conn.token_endpoint).hostname or "").lower()
    return FLAVOR_THREADS if "threads" in host else FLAVOR_INSTAGRAM


def exchange(svc: AppService, rec: AppRecord, redirect_uri: str, code: str,
             transport: Transport | None = None) -> Connection:
    """Обмен кода на короткий, затем на долгий ключ; готовое подключение (не сохраняет).

    Секрет приложения уходит только в теле POST (короткий) и в запросе долгого ключа, как
    требует документация сервиса.

    Raises:
        TokenRejected: сервис отверг код или приложение (400/401 с ошибкой).
        NetError: сбой сети, 5xx, 429.
        OAuthError: прочее (в том числе неполный ответ).
    """
    if not rec.ready or not isinstance(code, str) or not code:
        raise AppError("нет данных приложения или кода")
    form = {"client_id": rec.client_id, "client_secret": rec.client_secret,
            "grant_type": "authorization_code", "redirect_uri": redirect_uri, "code": code}
    resp = direct_http.request("POST", svc.token_url, svc.hosts, FORM_HEADERS,
                               urlencode(form).encode(), timeout=REQUEST_TIMEOUT_S,
                               max_bytes=MAX_TOKEN_RESPONSE, transport=transport)
    short = _short_key(_token_answer(resp))
    query = urlencode({"grant_type": GRANT_EXCHANGE[svc.flavor],
                       "client_secret": rec.client_secret, "access_token": short})
    resp = direct_http.request("GET", f"{svc.exchange_url}?{query}", svc.hosts, JSON_HEADERS,
                               timeout=REQUEST_TIMEOUT_S, max_bytes=MAX_TOKEN_RESPONSE,
                               transport=transport)
    now = time.time()
    access, expires_at = _long_key(_token_answer(resp), now)
    return _make_connection(svc, rec, redirect_uri, access, expires_at, now)


def _make_connection(svc: AppService, rec: AppRecord, redirect_uri: str, access: str,
                     expires_at: float, now: float) -> Connection:
    """Собирает ``Connection``. Поля ``kind`` и ``flavor`` - если они есть у класса.

    Пока в ``direct_store.Connection`` этих полей нет (их добавляет другая часть работы),
    значения ставятся атрибутами экземпляра: ``kind``/``flavor`` читаются через ``getattr``.
    """
    args: dict[str, Any] = dict(
        key=svc.key, issuer=svc.authorize_url, resource=svc.api_base, address=svc.api_base,
        hosts=list(svc.hosts), token_endpoint=svc.refresh_url, client_id=rec.client_id,
        client_secret=rec.client_secret, redirect_uri=redirect_uri, access_token=access,
        expires_at=expires_at, created_at=now, refresh_token=None)
    names = {f.name for f in fields(Connection)}
    extra = {"kind": KIND_APP, "flavor": svc.flavor}
    conn = Connection(**args, **{k: v for k, v in extra.items() if k in names})
    for name, value in extra.items():
        if name not in names:
            setattr(conn, name, value)
    return conn


# --- продление -----------------------------------------------------------------------------
def needs_refresh(conn: Connection, now: float) -> bool:
    """Остаток срока меньше 7 суток И с создания (или продления) прошло не меньше суток."""
    if conn.expires_at is None:
        return False
    base = getattr(conn, "refreshed_at", None) or conn.created_at
    return conn.expires_at - now < REFRESH_WINDOW_S and now - base >= REFRESH_MIN_AGE_S


def refresh(conn: Connection, transport: Transport | None = None) -> Connection:
    """Продлевает долгий ключ самим ключом; возвращает новый объект (не сохраняет).

    ``created_at`` нового объекта - момент продления: от него считаются сутки до следующего.

    Raises:
        TokenRejected: сервис отверг ключ (400/401/190) - подключение мертво.
        NetError: сбой сети или временная ошибка: ключ не тронут.
        OAuthError: прочее.
    """
    flavor = _flavor_of(conn)
    query = urlencode({"grant_type": GRANT_REFRESH[flavor], "access_token": conn.access_token})
    resp = direct_http.request("GET", f"{conn.token_endpoint}?{query}", conn.hosts, JSON_HEADERS,
                               timeout=REQUEST_TIMEOUT_S, max_bytes=MAX_TOKEN_RESPONSE,
                               transport=transport)
    now = time.time()
    access, expires_at = _long_key(_token_answer(resp), now)
    fresh = replace(conn, access_token=access, expires_at=expires_at, created_at=now)
    for name in ("kind", "flavor"):  # поля, не объявленные в классе, ``replace`` не переносит
        if hasattr(conn, name) and not hasattr(fresh, name):
            setattr(fresh, name, getattr(conn, name))
    return fresh


# --- инструменты ---------------------------------------------------------------------------
def tools(flavor: str) -> list[dict[str, Any]]:
    """Описания инструментов MCP для вида сервиса (из кода, без сети)."""
    if flavor not in FLAVORS:
        return []
    noun = "публикации" if flavor == FLAVOR_INSTAGRAM else "посты"
    service = "Instagram" if flavor == FLAVOR_INSTAGRAM else "Threads"
    read_only = {"readOnlyHint": True, "openWorldHint": True}
    return copy.deepcopy([
        {"name": TOOL_PROFILE, "description": f"Профиль {service} (только чтение).",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
         "annotations": read_only},
        {"name": TOOL_RECENT[flavor],
         "description": f"Последние {noun} {service} (только чтение).",
         "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
             "limit": {"type": "integer", "minimum": LIMIT_MIN, "maximum": LIMIT_MAX,
                       "default": LIMIT_DEFAULT}}},
         "annotations": read_only}])


def _result(payload: Any, error: bool = False) -> dict[str, Any]:
    """Результат инструмента MCP: один текстовый блок."""
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        out["isError"] = True
    return out


def _clean(value: Any) -> Any:
    """Значение поля из ответа: только простые типы, строки обрезаны, без управляющих."""
    if not isinstance(value, TEXT_FIELD_TYPES):
        return None
    if isinstance(value, str):
        return re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", " ", value)[:MAX_FIELD_CHARS]
    return value


def _pick(item: Any, allowed: tuple[str, ...]) -> dict[str, Any]:
    """Из объекта сервиса - только поля из белого списка."""
    out: dict[str, Any] = {}
    if isinstance(item, dict):
        for name in allowed:
            value = _clean(item.get(name))
            if value is not None:
                out[name] = value
    return out


def _limit(args: Mapping[str, Any]) -> int:
    """Проверенный ``limit`` (1..25); иначе ``AppError``."""
    if set(args) - {"limit"}:
        raise AppError("лишние параметры")
    value = args.get("limit", LIMIT_DEFAULT)
    if isinstance(value, bool) or not isinstance(value, int) \
            or not LIMIT_MIN <= value <= LIMIT_MAX:
        raise AppError("limit должен быть числом от 1 до 25")
    return value


def call(conn: Connection, tool: str, args: Mapping[str, Any] | None,
         transport: Transport | None = None) -> dict[str, Any]:
    """Вызов инструмента: один GET на ``api_base`` подключения, ответ - только белый список.

    Raises:
        Unauthorized: 401 или код 190 (вызывающий повторит один раз с новым ключом).
    """
    flavor = _flavor_of(conn)
    args = args if isinstance(args, Mapping) else {}
    names = {t["name"] for t in tools(flavor)}
    if tool not in names:
        return _result("Неизвестный инструмент.", True)
    version = API_VERSION[flavor]
    try:
        if tool == TOOL_PROFILE:
            if args:
                raise AppError("лишние параметры")
            path, allowed, query = "me", PROFILE_FIELDS[flavor], {}
        else:
            path, allowed = RECENT_PATH[flavor], RECENT_FIELDS[flavor]
            query = {"limit": str(_limit(args))}
    except AppError as error:
        return _result(str(error), True)
    params = {"fields": ",".join(allowed), **query, "access_token": conn.access_token}
    base = (conn.address or conn.resource).rstrip("/")
    url = f"{base}/{version}/{path}?{urlencode(params, quote_via=quote)}"
    try:
        resp = direct_http.request("GET", url, conn.hosts, JSON_HEADERS,
                                   timeout=REQUEST_TIMEOUT_S, max_bytes=MAX_API_RESPONSE,
                                   transport=transport)
    except NetError:
        return _result("Сервис сейчас недоступен.", True)
    data = _json(resp.body)
    code = _error_code(data)
    if resp.status == HTTP_UNAUTHORIZED or code == OAUTH_ERROR_CODE:
        raise Unauthorized("сервис не принял ключ")
    if not (HTTP_OK_MIN <= resp.status <= HTTP_OK_MAX) or not isinstance(data, dict) \
            or "error" in data:
        suffix = f" (код {code})" if code is not None else ""
        return _result(f"Сервис вернул ошибку{suffix}.", True)
    if tool == TOOL_PROFILE:
        item = data["data"][0] if isinstance(data.get("data"), list) and data["data"] else data
        return _result(_pick(item, allowed))
    rows = data.get("data")
    items = rows[:LIMIT_MAX] if isinstance(rows, list) else []
    wanted = int(query["limit"])
    return _result({"items": [_pick(row, allowed) for row in items[:wanted]]})
