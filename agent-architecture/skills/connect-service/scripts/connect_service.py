#!/usr/bin/env python3
"""Подключение внешнего сервиса (календарь, почта, Notion...) по ссылке для человека в чате.

Команды (в stdout всегда один JSON-объект; код 0 для штатных ответов, 1 при сбое):

    find "<имя>" [--url <адрес MCP>]
    link "<имя или id>" --chat-id <чат> [--url <адрес MCP>]
         [--no-watch]
    status "<имя или id>"
    ways "<имя>" [--note-owner [--source <ссылка>]]
         запасные способы (шаги для человека из каталога запасных)
    watch ...            внутренняя команда: отдельный процесс-сторож

Харнес берётся из LABOPS_HARNESS, иначе из shared/swarm.env (как в lib/harness.sh):

* codex: каталог плагинов и список подключений читает ``codex app-server`` (только
  чтение, отдельный временный CODEX_HOME со ссылками на общий вход агента);
* claude: ``claude mcp list`` / ``login`` / ``add --web`` из новой пустой папки.

Скрипт НИЧЕГО не отключает и не подключает сам: он лишь получает ссылку, которую человек
открывает в браузере. Не вызываются logout, login (codex), plugin/install, plugin/uninstall,
config/*; auth.json не записывается (список разрешённых методов держит ALLOWED_METHODS).

Переменные окружения: AGENT_WORKSPACE, AGENT_ID, CLAUDE_LAB, CODEX_HOME, CODEX_BIN,
CLAUDE_BIN, TELEGRAM_WEBHOOK_PORT / TELEGRAM_WEBHOOK_TOKEN / TELEGRAM_WEBHOOK_HOST.
"""

from __future__ import annotations

import argparse
import difflib
import fcntl
import hashlib
import importlib.util
import json
import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

LOG = logging.getLogger("connect_service")

# --- общие константы ---------------------------------------------------------------------
MAX_ALTERNATIVES = 5
WAIT_LIMIT_S = 30 * 60
SEC_PER_MIN = 60
# Ожидание заканчивается ошибкой, только если проверки непрерывно не удаются столько секунд.
FAILURE_LIMIT_S = 5 * 60
# Паузы между проверками: (первые FAST_WINDOW_S секунд, потом).
CODEX_FAST_S, CODEX_SLOW_S, CODEX_FAST_WINDOW_S = 15.0, 30.0, 300.0
CLAUDE_FAST_S, CLAUDE_SLOW_S, CLAUDE_FAST_WINDOW_S = 20.0, 60.0, 300.0
IDLE_WAIT_S = 10 * 60
IDLE_POLL_S = 5.0
AFTER_COMMAND_PAUSE_S = 3.0
POST_RETRY_WINDOW_S = 5 * 60
POST_RETRY_PAUSE_S = 10.0
DELIVERY_ATTEMPTS = 3
LOCK_TRIES = 10
LOCK_RETRY_PAUSE_S = 0.2
MAX_NAME_LEN = 80
MAX_DESC_LEN = 200
HTTP_TIMEOUT_S = 10.0
CODEX_REQUEST_TIMEOUT_S = 15.0
CODEX_STOP_GRACE_S = 3.0
CLAUDE_TIMEOUT_S = 30.0
SEARCH_LIMIT = 20
DEFAULT_INPUT_COL0 = 2
DIR_MODE = 0o700
FILE_MODE = 0o600
STATE_SUBDIR = Path("state") / "connect-service"
INBOX_SUBDIR = Path("state") / "codex-inbox"
CATALOG_FILE = "claude_services.json"
PREFERRED_DEVELOPER = "openai"
CODEX_SHARED_FILES = ("auth.json", "auth.json.lock", "auth.lock")
CODEX_URL_HOST = "chatgpt.com"
CLAUDE_URL_HOST = "claude.ai"
CLAUDE_PREFIX = "claude.ai "
SIMILAR_RATIO = 0.8
MIN_SIMILAR_LEN = 3
MS_PER_SEC = 1000
SECRET_RE = re.compile(r"[A-Za-z0-9_\-]{32,}")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
HIDDEN = "[скрыто]"
# Проверенная ссылка (safe_url) и id каталога: вырезание испортило бы адрес для человека.
RAW_FIELDS = frozenset({"url", "id"})

OUTCOME_CONNECTED, OUTCOME_TIMEOUT, OUTCOME_ERROR = "connected", "timeout", "error"
# Отказ человека на странице сервиса: итог только прямого пути.
OUTCOME_DECLINED = "declined"
# Подсказки итога прямого пути (service.ref["direct"]): как называются инструменты и запасной путь.
DIRECT_TOOLS_HINT = (
    " The tools of this service are exposed by the MCP server \"connect\" and are named "
    "{key}__<tool> (for example connect / {key}__...).")
DIRECT_FALLBACK_NAMES = {"claude": "claude.ai", "codex": "ChatGPT"}

# Встроенный общий способ «передать просьбу владельцу»: работает, даже если модуль запасных
# способов (connect_fallbacks) не загрузился. Вид такой же, как у Way.to_json(None).
BUILTIN_OWNER_WAY: dict[str, Any] = {
    "id": "ask_owner",
    "title": "Передать просьбу владельцу помощника",
    "via": None,
    "via_connected": None,
    "access": "read_write",
    "delay": "Зависит от владельца помощника: это не мгновенно.",
    "limits": "Это не сразу: способ подключения добавит владелец помощника, просьба не потеряется.",
    "steps": ["Ничего делать не нужно: я записываю вашу просьбу для владельца помощника."],
    "if_stuck": "",
    "done": "Владелец помощника увидит просьбу и добавит способ подключения, когда он появится.",
}
# Причина прямого пути «порт занят»: временная, способы не подмешиваем.
DIRECT_BUSY_REASON = "busy"
# Итоги повтора под другим именем, которые значат «сервис настоящий».
RETRY_OK_STATUSES = frozenset({"found", "connected", "pending", "not_connected"})
# Статусы ответа, к которым подмешиваются запасные способы.
WAYS_STATUSES = frozenset({"not_found", "similar", "unavailable"})
OTHER_WAY_STATUS = "other_way"
# Фраза итога timeout/error: куда идти, если человек не хочет повторять ту же ссылку.
WAYS_HINT = (
    " If the person does not want to try the same link again, run the connect-service command "
    "`ways \"<name>\"` for this service and offer the first way from its answer, one step at "
    "a time, never saying it is impossible.")

# Единственные методы app-server, которые клиент вообще согласен отправить (R8).
ALLOWED_METHODS = frozenset({"initialize", "plugin/search", "plugin/read", "app/installed"})
ALLOWED_NOTIFICATIONS = frozenset({"initialized"})


class BackendError(Exception):
    """Сбой бэкенда: текст безопасен для показа (без токенов и адресов почты)."""


class ForbiddenMethod(BackendError):
    """Клиент отказался отправлять метод вне списка разрешённых."""


# --- модель -------------------------------------------------------------------------------
def clean_text(text: object, limit: int) -> str:
    """Текст из каталога без управляющих символов и переносов, не длиннее ``limit``."""
    chars = (" " if unicodedata.category(c).startswith("C") else c for c in str(text))
    return " ".join("".join(chars).split())[:limit]


@dataclass
class Service:
    """Сервис в каталоге. ``ref`` - служебные данные бэкенда, наружу не выдаются."""

    id: str
    name: str
    developer: str = ""
    description: str = ""
    ref: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Имя и описание приходят извне (каталог): чистим их один раз здесь."""
        self.name = clean_text(self.name, MAX_NAME_LEN)
        self.developer = clean_text(self.developer, MAX_NAME_LEN)
        self.description = clean_text(self.description, MAX_DESC_LEN)

    def public(self) -> dict[str, str]:
        """Поля, которые попадают в JSON ответа."""
        return {
            "id": self.id, "name": self.name,
            "developer": self.developer, "description": self.description,
        }


@dataclass
class Resolution:
    """Итог поиска имени: found | similar | not_found | connected."""

    status: str
    service: Service | None = None
    alternatives: list[Service] = field(default_factory=list)
    note: str = ""


@dataclass
class LinkResult:
    """Итог получения ссылки: pending | connected | unavailable | not_found."""

    status: str
    url: str = ""
    note: str = ""


class Backend(Protocol):
    """Бэкенд харнеса."""

    name: str

    def resolve(self, query: str, url: str | None) -> Resolution:
        """Ищет сервис по имени или id."""

    def start_link(self, service: Service, url: str | None) -> LinkResult:
        """Получает ссылку подключения (или сообщает, что уже подключено)."""

    def is_connected(self, service: Service) -> bool:
        """Подключён ли сервис сейчас."""

    def other_agents(self, own_id: str) -> list[str]:
        """Агенты, у которых то же подключение (общий вход)."""


def normalize(text: str) -> str:
    """Сравнимая форма имени: без регистра, пробелов, знаков и ™."""
    text = unicodedata.normalize("NFKC", text.replace("™", "").replace("®", ""))
    return re.sub(r"[\W_]+", "", text.casefold())


def safe_url(raw: str, host: str) -> str:
    """Возвращает ссылку, если она https на ровно этот домен; иначе пустую строку."""
    raw = (raw or "").strip()
    if not raw or re.search(r"[\s\x00-\x1f\x7f]", raw):
        return ""
    try:
        parts = urlsplit(raw)
        hostname = parts.hostname
        parts.port  # noqa: B018 - проверка порта
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.username or parts.password or hostname != host:
        return ""
    return raw


def scrub(text: str) -> str:
    """Убирает из текста адреса почты и длинные токеноподобные строки."""
    return SECRET_RE.sub(HIDDEN, EMAIL_RE.sub(HIDDEN, text))


def similar_names(query: str, services: list[Service]) -> list[Service]:
    """Похожие на запрос сервисы (подстрока или близкая строка), до MAX_ALTERNATIVES."""
    key = normalize(query)
    if not key:
        return []
    scored: list[tuple[float, Service]] = []
    for svc in services:
        other = normalize(svc.name)
        if not other:
            continue
        ratio = difflib.SequenceMatcher(None, key, other).ratio()
        contains = min(len(key), len(other)) >= MIN_SIMILAR_LEN and (key in other or other in key)
        if contains or ratio >= SIMILAR_RATIO:
            scored.append((1.0 if contains else ratio, svc))
    scored.sort(key=lambda item: -item[0])
    return [svc for _, svc in scored[:MAX_ALTERNATIVES]]


# --- окружение роя ------------------------------------------------------------------------
def lab_dir() -> Path:
    """Корень лаборатории агентов."""
    return Path(os.environ.get("CLAUDE_LAB") or Path.home() / ".claude-lab")


def read_swarm_key(key: str) -> str:
    """Значение строки KEY=... из shared/swarm.env (последняя строка выигрывает)."""
    value = ""
    try:
        lines = (lab_dir() / "shared" / "swarm.env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        match = re.match(rf"\s*{re.escape(key)}=(.*)$", line)
        if match:
            value = match.group(1).strip().strip("\"'")
    return value


def harness_name() -> str:
    """Харнес: LABOPS_HARNESS, иначе собственный харнес агента, иначе харнес роя."""
    value = os.environ.get("LABOPS_HARNESS", "").strip()
    agent = os.environ.get("AGENT_ID", "")
    if not value and re.fullmatch(r"[a-z0-9][a-z0-9-]*", agent):
        value = read_swarm_key("HARNESS_AGENT_" + agent.upper().replace("-", "_"))
    value = value or read_swarm_key("HARNESS") or "claude"
    if value not in ("claude", "codex"):
        raise BackendError("неизвестный харнес роя")
    return value


def lab_agents(own_id: str) -> list[str]:
    """Другие агенты лаборатории этого пользователя (по каталогам с .claude или .codex)."""
    names: list[str] = []
    try:
        entries = sorted(lab_dir().iterdir())
    except OSError:
        return names
    for entry in entries:
        if entry.name in ("shared", own_id) or not entry.is_dir():
            continue
        if (entry / ".claude").is_dir() or (entry / ".codex").is_dir():
            names.append(entry.name)
    return names


# --- бэкенд codex -------------------------------------------------------------------------
class CodexClient:
    """Клиент ``codex app-server`` с временным CODEX_HOME.

    В временном каталоге лежат только ссылки на realpath общего входа агента: auth.json и
    оба файла блокировки (без общей блокировки обновление токена сломало бы вход всему рою).
    Каталог удаляется всегда: при ошибке, выходе и SIGTERM (обработчик в ``main``).
    """

    def __init__(self, source_home: Path, binary: str) -> None:
        """Args:
            source_home: CODEX_HOME агента (откуда берутся ссылки на вход).
            binary: Путь к codex.
        """
        self._source = source_home
        self._binary = binary
        self._tmp: Path | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._next_id = 0

    def __enter__(self) -> CodexClient:
        try:
            self._start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _start(self) -> None:
        auth = self._source / "auth.json"
        if not auth.is_file():
            raise BackendError("codex не залогинен: нет auth.json")
        self._tmp = Path(tempfile.mkdtemp(prefix="connect-service-codex-"))
        self._tmp.chmod(DIR_MODE)
        for fname in CODEX_SHARED_FILES:
            src = self._source / fname
            if src.exists() or src.is_symlink():
                (self._tmp / fname).symlink_to(Path(os.path.realpath(src)))
        env = dict(os.environ, CODEX_HOME=str(self._tmp))
        try:
            self._proc = subprocess.Popen(
                [self._binary, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, env=env, cwd=str(self._tmp),
            )
        except OSError as error:
            raise BackendError("не удалось запустить codex app-server") from error
        threading.Thread(target=self._read_loop, daemon=True).start()
        self.request("initialize", {
            "clientInfo": {"name": "connect-service", "title": None, "version": "1"},
            "capabilities": {"experimentalApi": True, "requestAttestation": False},
        })
        self._send({"method": "initialized"}, ALLOWED_NOTIFICATIONS)

    def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _send(self, message: dict[str, Any], allowed: frozenset[str]) -> None:
        method = message.get("method")
        if method not in allowed:
            raise ForbiddenMethod(f"метод не разрешён: {method}")
        assert self._proc is not None and self._proc.stdin is not None
        try:
            self._proc.stdin.write(json.dumps(message) + "\n")
            self._proc.stdin.flush()
        except OSError as error:
            raise BackendError("codex app-server закрыл канал") from error

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Отправляет запрос (только из ALLOWED_METHODS) и ждёт ответ."""
        self._next_id += 1
        req_id = self._next_id
        self._send({"id": req_id, "method": method, "params": params}, ALLOWED_METHODS)
        deadline = time.monotonic() + CODEX_REQUEST_TIMEOUT_S
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty as error:
                raise BackendError("codex app-server не ответил вовремя") from error
            if line is None:
                raise BackendError("codex app-server завершился")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if "method" in message and "id" in message:
                self._reject(message["id"])  # серверные запросы нам не нужны
                continue
            if message.get("id") != req_id:
                continue
            if "error" in message:
                raise BackendError(f"codex отклонил запрос {method}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def _reject(self, req_id: object) -> None:
        """Отвечает ошибкой на запрос сервера (это ответ, а не новый метод)."""
        assert self._proc is not None and self._proc.stdin is not None
        reply = {"id": req_id, "error": {"code": -32601, "message": "unsupported"}}
        try:
            self._proc.stdin.write(json.dumps(reply) + "\n")
            self._proc.stdin.flush()
        except OSError:
            pass

    def close(self) -> None:
        """Останавливает процесс и удаляет временный каталог (ссылки, не цели)."""
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=CODEX_STOP_GRACE_S)
            except (OSError, subprocess.SubprocessError):
                proc.kill()
        if self._tmp is not None:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None


def installed_ok(app_ids: list[str], apps: list[dict[str, Any]]) -> bool:
    """Подключено = все apps плагина есть в app/installed с callable и enabled."""
    if not app_ids:
        return False
    live = {
        str(app.get("id")) for app in apps
        if isinstance(app, dict) and app.get("callable") is True and app.get("enabled") is True
    }
    return all(app_id in live for app_id in app_ids)


class CodexBackend:
    """Каталог и подключения через ``codex app-server``."""

    name = "codex"

    def __init__(self, client_factory: Callable[[], CodexClient] | None = None) -> None:
        """Args:
            client_factory: Подмена клиента в тестах.
        """
        self._factory = client_factory or self._default_client

    @staticmethod
    def _home() -> Path:
        env = os.environ.get("CODEX_HOME")
        if env:
            return Path(env)
        return lab_dir() / os.environ.get("AGENT_ID", "") / ".codex"

    def _default_client(self) -> CodexClient:
        binary = os.environ.get("CODEX_BIN") or shutil.which("codex")
        if not binary:
            raise BackendError("codex не найден")
        return CodexClient(self._home(), binary)

    @staticmethod
    def _installed(client: CodexClient) -> list[dict[str, Any]]:
        result = client.request("app/installed", {"forceRefresh": True})
        apps = result.get("apps")
        return [a for a in apps if isinstance(a, dict)] if isinstance(apps, list) else []

    @staticmethod
    def _service_of(item: dict[str, Any]) -> Service | None:
        plugin = item.get("plugin")
        if not isinstance(plugin, dict) or not plugin.get("name"):
            return None
        info = plugin.get("interface") if isinstance(plugin.get("interface"), dict) else {}
        pname = str(plugin["name"])
        return Service(
            id=pname, name=str(info.get("displayName") or pname),
            developer=str(info.get("developerName") or ""),
            description=str(info.get("shortDescription") or ""),
            ref={"plugin": pname, "marketplace": item.get("marketplaceName") or None},
        )

    def resolve(self, query: str, url: str | None) -> Resolution:  # noqa: ARG002
        """Сначала среди подключённых (runtimeName), затем поиск в каталоге."""
        key = normalize(query)
        with self._factory() as client:
            for app in self._installed(client):
                runtime = str(app.get("runtimeName") or "")
                if runtime and normalize(runtime) == key and app.get("callable") is True \
                        and app.get("enabled") is True:
                    svc = Service(str(app.get("id")), runtime, ref={"app_ids": [app.get("id")]})
                    return Resolution("connected", svc)
            found = client.request("plugin/search", {"searchTerm": query, "limit": SEARCH_LIMIT})
        data = found.get("data")
        services = [s for s in (self._service_of(i) for i in (data or []) if isinstance(i, dict))
                    if s is not None]
        exact = [s for s in services if key in (normalize(s.name), normalize(s.id))]
        if len(exact) > 1:
            preferred = [s for s in exact if PREFERRED_DEVELOPER in normalize(s.developer)]
            exact = preferred if len(preferred) == 1 else exact
        if len(exact) == 1:
            return Resolution("found", exact[0])
        if exact:
            return Resolution("similar", None, exact[:MAX_ALTERNATIVES])
        if services:
            return Resolution("similar", None, services[:MAX_ALTERNATIVES])
        return Resolution("not_found", note="Такого сервиса в каталоге нет.")

    def _read_apps(self, client: CodexClient, service: Service) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"pluginName": service.ref.get("plugin") or service.id}
        if service.ref.get("marketplace"):
            params["remoteMarketplaceName"] = service.ref["marketplace"]
        detail = client.request("plugin/read", params).get("plugin")
        apps = detail.get("apps") if isinstance(detail, dict) else None
        return [a for a in apps if isinstance(a, dict)] if isinstance(apps, list) else []

    @staticmethod
    def _all_ids(apps: list[dict[str, Any]]) -> list[str]:
        """Все id приложений плагина."""
        return [str(app["id"]) for app in apps if app.get("id")]

    @staticmethod
    def _required(apps: list[dict[str, Any]]) -> list[tuple[str, str]]:
        """Приложения плагина с годной ссылкой подключения: (id, ссылка)."""
        result = []
        for app in apps:
            link = safe_url(str(app.get("installUrl") or ""), CODEX_URL_HOST)
            if link and app.get("id"):
                result.append((str(app["id"]), link))
        return result

    def start_link(self, service: Service, url: str | None) -> LinkResult:  # noqa: ARG002
        """Ссылка на первое НЕподключённое приложение плагина (с годной ссылкой).

        Приложения без ссылки не требуются. Сторож потом ждёт именно то приложение, на
        которое дана ссылка (``wait_app``).
        """
        with self._factory() as client:
            apps = self._read_apps(client, service)
            required = self._required(apps)
            if not required:
                if installed_ok(self._all_ids(apps), self._installed(client)):
                    return LinkResult("connected")
                return LinkResult("unavailable", note="У сервиса нет ссылки для подключения.")
            service.ref["app_ids"] = [app_id for app_id, _ in required]
            live = self._installed(client)
        for app_id, link in required:
            if not installed_ok([app_id], live):
                service.ref["wait_app"] = app_id
                return LinkResult("pending", link)
        return LinkResult("connected")

    def is_connected(self, service: Service) -> bool:
        """Подключён ли сервис: ожидаемое приложение, а без него (status) все требуемые."""
        with self._factory() as client:
            ids = [str(i) for i in service.ref.get("app_ids") or []]
            if not ids:
                apps = self._read_apps(client, service)
                # Ни у одного приложения нет ссылки: требовать нечего, смотрим все.
                ids = [app_id for app_id, _ in self._required(apps)] or self._all_ids(apps)
                service.ref["app_ids"] = ids
            if service.ref.get("wait_app"):
                ids = [str(service.ref["wait_app"])]
            return installed_ok(ids, self._installed(client))

    def remaining(self, service: Service) -> int:
        """Сколько требуемых приложений плагина ещё не подключено."""
        with self._factory() as client:
            live = self._installed(client)
        ids = [str(i) for i in service.ref.get("app_ids") or []]
        return sum(1 for app_id in ids if not installed_ok([app_id], live))

    def other_agents(self, own_id: str) -> list[str]:
        """Агенты с тем же realpath auth.json."""
        mine = os.path.realpath(self._home() / "auth.json")
        result = []
        for agent in lab_agents(own_id):
            auth = lab_dir() / agent / ".codex" / "auth.json"
            if auth.exists() and os.path.realpath(auth) == mine:
                result.append(agent)
        return result


# --- бэкенд claude ------------------------------------------------------------------------
OSC_RE = re.compile(r"\x1b\]8;[^\x07\x1b]*;([^\x07\x1b]*)(?:\x07|\x1b\\)")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
URL_RE = re.compile(r"https://[^\s\x07\x1b]+")
LIST_LINE_RE = re.compile(r"^(claude\.ai .+?): (\S+) - (.*)$")


def run_claude(args: list[str]) -> str:
    """Запускает claude из новой пустой папки (иначе поднимется второй плагин Telegram)."""
    binary = os.environ.get("CLAUDE_BIN") or shutil.which("claude")
    if not binary:
        raise BackendError("claude не найден")
    with tempfile.TemporaryDirectory(prefix="connect-service-claude-") as cwd:
        try:
            proc = subprocess.run(
                [binary, *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=CLAUDE_TIMEOUT_S, check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise BackendError("claude не ответил") from error
    return (proc.stdout or "") + "\n" + (proc.stderr or "")


@dataclass
class Listed:
    """Строка ``claude mcp list`` про коннектор claude.ai."""

    full_name: str
    address: str
    connected: bool

    @property
    def short(self) -> str:
        """Имя без префикса claude.ai."""
        return self.full_name[len(CLAUDE_PREFIX):]


def parse_list(output: str) -> list[Listed]:
    """Разбирает вывод ``claude mcp list`` (почта аккаунта не нужна и не сохраняется)."""
    items = []
    for raw in output.splitlines():
        line = ANSI_RE.sub("", OSC_RE.sub("", raw)).strip()
        match = LIST_LINE_RE.match(line)
        if not match:
            continue
        # Подключено только «Connected» в начале статуса (после значка): не «Disconnected»,
        # не «Not connected», не «Needs authentication».
        ok = re.match(r"^[^\w]*connected\b", match.group(3).strip(), re.I) is not None
        items.append(Listed(match.group(1), match.group(2), ok))
    return items


def extract_claude_link(output: str) -> str:
    """Первая ссылка https://claude.ai/... из вывода (OSC-8 разобран, чужие отброшены)."""
    targets = [m.group(1) for m in OSC_RE.finditer(output)]
    plain = ANSI_RE.sub("", OSC_RE.sub("", output))
    for candidate in [*targets, *URL_RE.findall(plain)]:
        link = safe_url(candidate.rstrip(".,)"), CLAUDE_URL_HOST)
        if link:
            return link
    return ""


def load_catalog(path: Path | None = None) -> list[dict[str, Any]]:
    """Список известных адресов MCP для claude."""
    path = path or Path(__file__).with_name(CATALOG_FILE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BackendError("не читается список сервисов claude") from error
    return [e for e in data if isinstance(e, dict) and e.get("name") and e.get("address")]


class ClaudeBackend:
    """Коннекторы claude.ai через ``claude mcp``."""

    name = "claude"

    def __init__(self, runner: Callable[[list[str]], str] | None = None,
                 catalog: list[dict[str, Any]] | None = None) -> None:
        """Args:
            runner: Подмена запуска claude в тестах.
            catalog: Подмена списка адресов.
        """
        self._run = runner or run_claude
        self._catalog = catalog if catalog is not None else load_catalog()

    def _listed(self) -> list[Listed]:
        return parse_list(self._run(["mcp", "list"]))

    def _entry_service(self, entry: dict[str, Any]) -> Service:
        name = str(entry["name"])
        return Service(normalize(name), name, "", str(entry["address"]),
                       ref={"address": str(entry["address"]), "known": False})

    def _catalog_services(self) -> list[Service]:
        return [self._entry_service(e) for e in self._catalog]

    def _catalog_exact(self, key: str) -> Service | None:
        for entry in self._catalog:
            names = [entry["name"], *entry.get("aliases", [])]
            if key in {normalize(str(n)) for n in names}:
                return self._entry_service(entry)
        return None

    def resolve(self, query: str, url: str | None) -> Resolution:
        """Подключённые, затем список адресов; свой адрес проверяет сам claude."""
        key = normalize(query)
        entry = self._catalog_exact(key)
        for item in self._listed():
            by_name = normalize(item.short) in {key, normalize(entry.name) if entry else ""}
            if by_name or (url and item.address.rstrip("/") == url.rstrip("/")):
                svc = Service(normalize(item.short), item.short, "", item.address,
                              ref={"address": item.address, "known": True})
                return Resolution("connected" if item.connected else "found", svc)
        if entry:
            return Resolution("found", entry)
        if url:
            return self._resolve_url(query, url)
        similar = similar_names(query, self._catalog_services())
        if similar:
            return Resolution("similar", None, similar)
        return Resolution("not_found", note=(
            "Сервиса нет в списке известных. Найди официальный адрес MCP у самого сервиса "
            "и повтори с --url."))

    def _resolve_url(self, query: str, url: str) -> Resolution:
        output = self._run(["mcp", "add", "--web", query.strip(), url])
        text = ANSI_RE.sub("", OSC_RE.sub("", output))
        if re.search(r"will connect to|only if you trust", text, re.I):
            return Resolution("not_found", note=(
                "Этого адреса нет в каталоге коннекторов claude.ai; ссылку не выдаю."))
        match = re.search(r'belongs to "([^"]+)"', text)
        if not match:
            raise BackendError("claude вернул непонятный ответ на проверку адреса")
        svc = Service(normalize(match.group(1)), match.group(1), "", url,
                      ref={"address": url, "known": False})
        want, got = normalize(query), normalize(svc.name)
        if not want or not got or not (want in got or got in want):
            return Resolution("similar", None, [svc])
        if re.search(r"already connected", text, re.I):
            return Resolution("connected", svc)
        return Resolution("found", svc)

    def start_link(self, service: Service, url: str | None) -> LinkResult:
        """login для известного коннектора, иначе add --web; ссылка только claude.ai."""
        if service.ref.get("known"):
            output = self._run(["mcp", "login", CLAUDE_PREFIX + service.name, "--no-browser"])
        else:
            address = url or str(service.ref.get("address") or "")
            output = self._run(["mcp", "add", "--web", service.name, address])
        text = ANSI_RE.sub("", OSC_RE.sub("", output))
        if re.search(r"will connect to|only if you trust", text, re.I):
            return LinkResult("not_found", note="Адреса нет в каталоге коннекторов claude.ai.")
        if re.search(r"already connected", text, re.I):
            return LinkResult("connected")
        link = extract_claude_link(output)
        if not link:
            return LinkResult("unavailable", note="Не удалось получить ссылку подключения.")
        return LinkResult("pending", link)

    def is_connected(self, service: Service) -> bool:
        """Есть ли коннектор в ``claude mcp list`` в состоянии Connected."""
        address = str(service.ref.get("address") or "").rstrip("/")
        for item in self._listed():
            if normalize(item.short) == normalize(service.name) or (
                    address and item.address.rstrip("/") == address):
                return item.connected
        return False

    def other_agents(self, own_id: str) -> list[str]:
        """Общий ~/.claude: остальные агенты лаборатории пользователя."""
        return lab_agents(own_id)


def make_backend(harness: str) -> Backend:
    """Бэкенд по имени харнеса."""
    return CodexBackend() if harness == "codex" else ClaudeBackend()


# --- сторож и доставка итога --------------------------------------------------------------
class Clock:
    """Часы и паузы; в тестах подменяются."""

    def now(self) -> float:
        """Текущее монотонное время, секунды."""
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        """Пауза."""
        time.sleep(seconds)


@dataclass(frozen=True)
class Timing:
    """Расписание проверок."""

    limit_s: float
    fast_s: float
    slow_s: float
    fast_window_s: float

    def pause(self, elapsed: float) -> float:
        """Пауза до следующей проверки."""
        return self.fast_s if elapsed < self.fast_window_s else self.slow_s


def timing_for(harness: str) -> Timing:
    """Расписание по харнесу."""
    if harness == "codex":
        return Timing(WAIT_LIMIT_S, CODEX_FAST_S, CODEX_SLOW_S, CODEX_FAST_WINDOW_S)
    return Timing(WAIT_LIMIT_S, CLAUDE_FAST_S, CLAUDE_SLOW_S, CLAUDE_FAST_WINDOW_S)


def agent_text(outcome: str, service: Service, refreshed: bool, remaining: int = 0) -> str:
    """Текст итога для агента (человеку агент напишет сам, на его языке)."""
    name = f'"{service.name}"'
    direct = bool(service.ref.get("direct"))
    if direct and outcome == OUTCOME_DECLINED:
        return (
            f"The person declined access to {name} on the service's page. Send ONE short "
            "message in their language: it was not connected, as they chose. Do not offer "
            "another way and do not send another link unless they ask. If they ask for another "
            "way themselves, use the connect-service command `ways` for this service.")
    if direct and outcome in (OUTCOME_TIMEOUT, OUTCOME_ERROR):
        way = service.ref.get("fallback") or "the account link"
        return (
            f"The direct link for {name} did not work out "
            + ("(the person did not finish within "
               f"{WAIT_LIMIT_S // SEC_PER_MIN} minutes)." if outcome == OUTCOME_TIMEOUT
               else "(it could not be confirmed).")
            + f" Send ONE short honest message in their language: it was not connected, and "
            f"offer another way, through {way}. If they agree, run the connect-service link "
            "command for the same service again with --account. Do NOT send a second link "
            "yourself and do not poll. No technical details." + WAYS_HINT)
    if outcome == OUTCOME_CONNECTED:
        if remaining > 0:
            text = (
                f"Connection progress: one part of {name} is now connected, but {remaining} "
                "more part(s) still need their own link. Make ONE safe read-only call with "
                "what works. Then send the person ONE short message in their language: "
                "part is connected, one more link is needed, and offer to send it (run the "
                "connect-service link command for the same service again)."
            )
        else:
            text = (
                f"Connection finished: {name} is now connected. Make ONE safe read-only call "
                f"to {name} (nothing that changes data) and check that it answers. Then send "
                "the person ONE short message in their language: it is connected, plus what "
                "you can see in a few words, no excess content. If the call fails, say so "
                "honestly."
            )
        if direct:
            text += DIRECT_TOOLS_HINT.format(key=service.ref.get("key") or service.id)
        if not refreshed:
            text += (" The tool list of this session was NOT refreshed: if the tools are "
                     "missing, say honestly that they will appear after a new session starts.")
        return text
    if outcome == OUTCOME_TIMEOUT:
        return (
            f"The person did not finish connecting {name} within "
            f"{WAIT_LIMIT_S // SEC_PER_MIN} minutes. Send ONE short honest message in their "
            "language: it was not connected, and offer to send the link again. Do not poll "
            f"or call {name} any further." + WAYS_HINT
        )
    return (
        f"Connecting {name} could not be confirmed. Send ONE short honest message in their "
        "language: it did not work out and offer to send the link again. No technical details."
        + WAYS_HINT
    )


class CodexDelivery:
    """Итог агенту на codex: файл в очередь драйвера (контракт 1), атомарно."""

    def __init__(self, workspace: Path) -> None:
        """Args:
            workspace: Рабочая папка агента.
        """
        self._dir = workspace / INBOX_SUBDIR

    def send(self, outcome: str, service: Service, chat_id: str, refresh: bool = True,
             refreshed_before: bool | None = None, remaining: int = 0) -> bool:
        """Кладёт файл; refresh_tools только при connected и только в первом файле.

        Returns:
            True, если инструменты агента обновляются (этим или первым файлом).
        """
        self._dir.mkdir(parents=True, exist_ok=True)
        connected = outcome == OUTCOME_CONNECTED
        item = {
            "text": agent_text(outcome, service, connected, remaining),
            "source": "connect_service", "chat_id": chat_id,
            "refresh_tools": connected and refresh and refreshed_before is None,
            "ts": int(time.time() * MS_PER_SEC),
        }
        stem = f"{time.time_ns():020d}-{os.getpid()}-connect"
        tmp = self._dir / f".{stem}.tmp"
        tmp.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
        tmp.chmod(FILE_MODE)
        tmp.replace(self._dir / f"{stem}.json")
        return connected


class PaneLike(Protocol):
    """Нужная часть TmuxPane."""

    def has_session(self) -> bool:
        """Жива ли сессия."""

    def clean_idle(self) -> bool:
        """Чистый простой."""

    def send_line(self, text: str) -> bool:
        """Напечатать строку и отправить."""


def load_tmux_pane(workspace: Path, agent_id: str) -> PaneLike:
    """TmuxPane из task_poller.py рабочей папки (запасной путь - соседний каталог репо)."""
    candidates = [workspace / "scripts" / "task_poller.py",
                  Path(__file__).resolve().parents[3] / "agent-template" / "scripts"
                  / "task_poller.py"]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("task_poller_for_connect", path)
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                col0 = int(os.environ.get("PANE_INPUT_COL0") or DEFAULT_INPUT_COL0)
                return module.TmuxPane(f"labops-{agent_id}", col0)
    raise BackendError("нет task_poller.py для работы с сессией")


def post_agent_message(message: str, chat_id: str) -> bool:
    """POST /hooks/agent плагина (loopback, Bearer, без прокси)."""
    port = os.environ.get("TELEGRAM_WEBHOOK_PORT")
    token = os.environ.get("TELEGRAM_WEBHOOK_TOKEN")
    if not port or not token:
        LOG.error("нет порта или токена вебхука плагина")
        return False
    host = os.environ.get("TELEGRAM_WEBHOOK_HOST") or "127.0.0.1"
    request = urllib.request.Request(
        f"http://{host}:{port}/hooks/agent",
        data=json.dumps({"message": message, "chatId": chat_id}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT_S):
            return True
    except OSError as error:
        LOG.error("вебхук плагина недоступен: %s", type(error).__name__)
        return False


class ClaudeDelivery:
    """Итог агенту на claude: обновить список инструментов в простое, затем сообщение."""

    def __init__(self, pane: PaneLike | None, clock: Clock | None = None,
                 poster: Callable[[str, str], bool] = post_agent_message) -> None:
        """Args:
            pane: Панель tmux агента; None - панели нет, сообщение уходит без обновления.
            clock: Часы (подмена в тестах).
            poster: Отправка сообщения через плагин.
        """
        self._pane = pane
        self._clock = clock or Clock()
        self._post = poster

    def _wait_idle(self, limit_s: float) -> bool:
        assert self._pane is not None
        start = self._clock.now()
        while True:
            if self._pane.clean_idle():
                return True
            if self._clock.now() - start >= limit_s:
                return False
            self._clock.sleep(IDLE_POLL_S)

    def _refresh(self, service: Service) -> bool:
        """/reload-plugins или /mcp reconnect в чистом простое; False - не вышло."""
        if self._pane is None:
            return False
        try:
            if not self._wait_idle(IDLE_WAIT_S):
                return False
            if service.ref.get("known"):
                command = f"/mcp reconnect {CLAUDE_PREFIX}{service.name}"
            else:
                command = "/reload-plugins"
            done = self._pane.send_line(command)
            if done:
                self._clock.sleep(AFTER_COMMAND_PAUSE_S)
                self._wait_idle(IDLE_WAIT_S)
            return done
        except Exception as error:  # noqa: BLE001 - сообщение важнее обновления
            LOG.warning("обновление инструментов не удалось: %s", type(error).__name__)
            return False

    def send(self, outcome: str, service: Service, chat_id: str, refresh: bool = True,
             refreshed_before: bool | None = None, remaining: int = 0) -> bool:
        """При connected сначала обновление (один раз), потом сообщение с повторами.

        Returns:
            True, если список инструментов сессии обновлён.
        """
        refreshed = bool(refreshed_before)
        if refreshed_before is None and refresh and outcome == OUTCOME_CONNECTED:
            refreshed = self._refresh(service)
        text = agent_text(outcome, service, refreshed, remaining)
        start = self._clock.now()
        while not self._post(text, chat_id):
            if self._clock.now() - start >= POST_RETRY_WINDOW_S:
                LOG.error("итог не доставлен агенту")
                break
            self._clock.sleep(POST_RETRY_PAUSE_S)
        return refreshed


class Watcher:
    """Ожидание подключения: ровно один итог connected | timeout | error."""

    def __init__(self, backend: Backend, service: Service, timing: Timing,
                 clock: Clock | None = None) -> None:
        """Args:
            backend: Бэкенд проверки.
            service: Сервис, который ждём.
            timing: Расписание.
            clock: Часы (подмена в тестах).
        """
        self._backend = backend
        self._service = service
        self._timing = timing
        self._clock = clock or Clock()

    def run(self) -> str:
        """Крутит проверки до итога и возвращает его."""
        start = self._clock.now()
        failing_since: float | None = None
        while True:
            try:
                if self._backend.is_connected(self._service):
                    return OUTCOME_CONNECTED
                failing_since = None
            except Exception as error:  # noqa: BLE001 - любой сбой проверки - лишь попытка
                now = self._clock.now()
                failing_since = now if failing_since is None else failing_since
                LOG.warning("проверка не удалась: %s", scrub(str(error) or type(error).__name__))
                if now - failing_since >= FAILURE_LIMIT_S:
                    return OUTCOME_ERROR
            elapsed = self._clock.now() - start
            if elapsed >= self._timing.limit_s:
                return OUTCOME_TIMEOUT
            pause = min(self._timing.pause(elapsed), self._timing.limit_s - elapsed)
            self._clock.sleep(pause)


# --- состояние и сторож-процесс -----------------------------------------------------------
def workspace_dir() -> Path | None:
    """Рабочая папка агента (AGENT_WORKSPACE) или None."""
    env = os.environ.get("AGENT_WORKSPACE")
    return Path(env) if env else None


def state_slug(backend: str, service: Service) -> str:
    """Имя файлов состояния сервиса."""
    digest = hashlib.sha1(f"{backend}:{service.id}".encode()).hexdigest()[:8]
    base = re.sub(r"[^a-z0-9]+", "-", service.id.lower()).strip("-")[:32] or "svc"
    return f"{backend}-{base}-{digest}"


@dataclass(frozen=True)
class StatePaths:
    """Файлы состояния ожидания одного сервиса."""

    lock: Path    # flock держит сам сторож
    state: Path   # ссылка, чаты, время начала
    guard: Path   # короткая блокировка на чтение-запись state
    log: Path

    @classmethod
    def of(cls, workspace: Path, slug: str) -> StatePaths:
        """Пути для сервиса ``slug``."""
        base = workspace / STATE_SUBDIR / slug
        return cls(base.with_suffix(".lock"), base.with_suffix(".json"),
                   base.with_suffix(".guard"), base.with_suffix(".log"))


def watcher_running(lock_path: Path) -> bool:
    """True, если сторож держит блокировку файла (проверка неблокирующая)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
    return False


@contextmanager
def state_guard(paths: StatePaths) -> Iterator[None]:
    """Короткая взаимная блокировка чтения-записи файла состояния."""
    paths.guard.parent.mkdir(parents=True, exist_ok=True)
    with open(paths.guard, "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_state(path: Path) -> dict[str, Any]:
    """Состояние ожидания или пустой словарь."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state(path: Path, data: dict[str, Any]) -> None:
    """Пишет состояние (ссылка и чаты) с правами 600, атомарно."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.touch(mode=FILE_MODE)
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def minutes_left(started: float) -> int:
    """Сколько минут ожидания осталось (не меньше одной)."""
    left = started + WAIT_LIMIT_S - time.time()
    return max(1, -(-int(max(0.0, left)) // SEC_PER_MIN))


def spawn_watcher(backend: str, service: Service, chat_id: str, log_path: Path) -> None:
    """Запускает отдельный процесс-сторож в новой сессии процессов."""
    keep = ("app_ids", "wait_app", "plugin", "marketplace", "address", "known")
    ref = {k: v for k, v in service.ref.items() if k in keep}
    payload = json.dumps({**service.public(), "ref": ref}, ensure_ascii=False)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "watch", "--backend", backend,
             "--service", payload, "--chat-id", chat_id],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
            close_fds=True,
        )


def service_from_json(raw: str) -> Service:
    """Разбор --service сторожа."""
    data = json.loads(raw)
    return Service(str(data["id"]), str(data["name"]), str(data.get("developer", "")),
                   str(data.get("description", "")), dict(data.get("ref") or {}))


def build_delivery(backend_name: str, workspace: Path, clock: Clock | None) -> Any:
    """Доставка по харнесу; нет панели tmux - сообщение всё равно уйдёт (без обновления)."""
    if backend_name == "codex":
        return CodexDelivery(workspace)
    try:
        pane: PaneLike | None = load_tmux_pane(workspace, os.environ.get("AGENT_ID", ""))
    except Exception as error:  # noqa: BLE001
        LOG.warning("нет панели tmux: %s", scrub(str(error) or type(error).__name__))
        pane = None
    return ClaudeDelivery(pane, clock)


def deliver_everywhere(delivery: Any, paths: StatePaths, outcome: str, service: Service,
                       first_chat: str, remaining: int, clock: Clock) -> None:
    """Итог - во все чаты, что просили ссылку; инструменты обновляются один раз.

    Чаты читаются под блокировкой до тех пор, пока не появятся новых; в конце состояние
    закрывается, и поздний ``link`` начнёт новое ожидание.
    """
    done: set[str] = set()
    refreshed: bool | None = None
    while True:
        with state_guard(paths):
            state = read_state(paths.state)
            chats = [str(c) for c in state.get("chats") or []]
            if first_chat not in chats:
                chats.insert(0, first_chat)
            todo = [c for c in chats if c not in done]
            if not todo:
                write_state(paths.state, {**state, "closed": True})
                return
        for chat in todo:
            done.add(chat)
            for attempt in range(DELIVERY_ATTEMPTS):
                try:
                    result = delivery.send(outcome, service, chat, refreshed_before=refreshed,
                                           remaining=remaining)
                    refreshed = result if refreshed is None else refreshed
                    break
                except Exception as error:  # noqa: BLE001 - итог нельзя терять молча
                    LOG.error("доставка итога не удалась: %s", type(error).__name__)
                    if attempt + 1 < DELIVERY_ATTEMPTS:
                        clock.sleep(POST_RETRY_PAUSE_S)


def acquire_lock(path: Path, clock: Clock) -> Any:
    """Берёт блокировку сторожа (несколько попыток за ~2 с); None - её держит другой."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    for attempt in range(LOCK_TRIES):
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            if attempt + 1 < LOCK_TRIES:
                clock.sleep(LOCK_RETRY_PAUSE_S)
    handle.close()
    return None


def cmd_watch(args: argparse.Namespace, clock: Clock | None = None,
              backend: Backend | None = None,
              delivery: Any = None) -> int:
    """Сторож: держит flock, ждёт подключения, доставляет единственный итог."""
    workspace = workspace_dir()
    if workspace is None:
        LOG.error("AGENT_WORKSPACE не задан")
        return 1
    clock = clock or Clock()
    service = service_from_json(args.service)
    paths = StatePaths.of(workspace, state_slug(args.backend, service))
    handle = acquire_lock(paths.lock, clock)
    if handle is None:
        LOG.info("сторож для сервиса уже работает")
        return 0
    try:
        remaining = 0
        try:
            backend = backend or make_backend(args.backend)
            outcome = Watcher(backend, service, timing_for(args.backend), clock).run()
        except Exception as error:  # noqa: BLE001 - итог error лучше молчания
            LOG.error("сторож не смог проверить: %s", type(error).__name__)
            outcome = OUTCOME_ERROR
        LOG.info("итог ожидания: %s", outcome)
        if outcome == OUTCOME_CONNECTED and hasattr(backend, "remaining"):
            try:
                remaining = int(backend.remaining(service))  # type: ignore[union-attr]
            except Exception as error:  # noqa: BLE001
                LOG.warning("остаток не определён: %s", type(error).__name__)
        try:
            delivery = delivery or build_delivery(args.backend, workspace, clock)
            deliver_everywhere(delivery, paths, outcome, service, args.chat_id, remaining, clock)
        except Exception as error:  # noqa: BLE001
            LOG.error("итог не доставлен: %s", type(error).__name__)
    finally:
        paths.state.unlink(missing_ok=True)
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()
    return 0


# --- команды ------------------------------------------------------------------------------
def resolution_json(res: Resolution) -> dict[str, Any]:
    """JSON ответа find."""
    out: dict[str, Any] = {
        "status": res.status,
        "service": res.service.public() if res.service else None,
        "alternatives": [s.public() for s in res.alternatives[:MAX_ALTERNATIVES]],
    }
    if res.note:
        out["note"] = res.note
    return out


def load_direct_connect() -> Any:
    """Модуль прямого пути или None, если он не загрузился (тогда всё как в пакете 1)."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    # Запуск как скрипта: direct_connect делает ``import connect_service`` и должен получить
    # ЭТОТ модуль, а не вторую копию.
    sys.modules.setdefault("connect_service", sys.modules[__name__])
    try:
        import direct_connect
    except Exception as error:  # noqa: BLE001 - прямой путь необязателен
        LOG.warning("прямой путь недоступен: %s", type(error).__name__)
        return None
    return direct_connect


def load_fallbacks() -> Any:
    """Модуль запасных способов или None, если он не загрузился (тогда встроенный способ)."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        import connect_fallbacks
    except Exception as error:  # noqa: BLE001 - запасные способы необязательны
        LOG.warning("модуль запасных способов недоступен: %s", type(error).__name__)
        return None
    return connect_fallbacks


def make_via_check(backend: Backend) -> Callable[[str], bool | None]:
    """Проверка посредника тем же бэкендом (учитывает прямые подключения)."""
    def via_check(via: str) -> bool | None:
        try:
            status = cmd_status(argparse.Namespace(name=via, url=None), backend,
                                with_ways=False).get("status")
        except Exception:  # noqa: BLE001 - сбой проверки = «неизвестно»
            return None
        if status == "connected":
            return True
        if status in ("not_connected", "found", "not_found"):
            return False
        return None
    return via_check


def builtin_ways() -> dict[str, Any]:
    """Поля ответа без модуля запасных способов: только встроенный способ."""
    return {"ways": [dict(BUILTIN_OWNER_WAY)], "connect_first": False, "known": False}


def build_ways(query: str, backend: Backend, similar: list[str],
               entry: Any = None, module: Any = None) -> dict[str, Any]:
    """Поля ways/connect_first/known для имени (любой сбой модуля даёт встроенный способ)."""
    try:
        module = module if module is not None else load_fallbacks()
        if module is None:
            return builtin_ways()
        if entry is None:
            entry = module.load().match(query)
        built = module.build(entry, backend.name, make_via_check(backend), similar)
        if not built.get("ways"):
            return builtin_ways()
        return {"ways": built["ways"], "connect_first": built.get("connect_first"),
                "known": bool(built.get("known"))}
    except Exception as error:  # noqa: BLE001 - отказа «нельзя» не бывает никогда
        LOG.warning("запасные способы не собраны: %s", type(error).__name__)
        return builtin_ways()


def is_busy_answer(out: dict[str, Any]) -> bool:
    """Временная занятость порта прямого пути: способы к такому ответу не нужны."""
    if out.get("direct_unavailable") == DIRECT_BUSY_REASON:
        return True
    note = out.get("note")
    if not note:
        return False
    direct = load_direct_connect()
    return direct is not None and note == getattr(direct, "BUSY_NOTE", None)


def same_service_alternative(catalog: Any, entry: Any, out: dict[str, Any]) -> bool:
    """Есть ли среди похожих сервис, который относится к той же записи каталога."""
    own = {normalize(n) for n in getattr(entry, "try_names", ())}
    for alt in out.get("alternatives") or []:
        name = str(alt.get("name") or "") if isinstance(alt, dict) else ""
        if not name:
            continue
        if normalize(name) in own:
            return True
        found = catalog.match(name)
        if found is not None and getattr(found, "name", None) == entry.name:
            return True
    return False


def claude_known_names() -> set[str]:
    """Имена и псевдонимы каталога claude (normalize); сбой чтения - пусто."""
    try:
        entries = load_catalog()
    except BackendError:
        return set()
    return {normalize(str(n)) for e in entries for n in [e["name"], *e.get("aliases", [])]}


def retry_try_names(out: dict[str, Any], query: str, entry: Any, catalog: Any,
                    retry: Callable[[str], dict[str, Any]],
                    backend: Backend | None = None) -> dict[str, Any] | None:
    """Повтор команды под другими именами записи; ответ настоящего сервиса или None.

    На claude повторяются только имена из каталога claude: остальные заведомо дают similar
    или not_found, а каждый повтор - ещё один ``claude mcp list`` (до 30 с) в пределах 180 с
    у ``link``.
    """
    asked = normalize(query)
    known = claude_known_names() if backend is not None and backend.name == "claude" else None
    for name in getattr(entry, "try_names", ()):
        if normalize(name) == asked or (known is not None and normalize(name) not in known):
            continue
        try:
            again = retry(name)
        except Exception as error:  # noqa: BLE001 - сбой повтора не мешает остальным
            LOG.warning("повтор под другим именем не удался: %s", type(error).__name__)
            continue
        if again.get("status") in RETRY_OK_STATUSES:
            return {**again, "matched_as": query}
    return None


def attach_ways(out: dict[str, Any], query: str, backend: Backend,
                retry: Callable[[str], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Подмешивает запасные способы к ответу find/link/status (F1, F2, F9).

    not_found/similar с записью каталога: сначала повтор под другими именами записи
    (try_names; на codex плагин может называться иначе), и только если ничего не нашлось,
    -> other_way. Похожий сервис той же записи -> ответ без изменений (агент спросит, тот ли).
    unavailable с записью остаётся unavailable, но получает способы записи; временная занятость
    порта способов не получает. Остальные not_found/unavailable получают общие способы.
    Исключение наружу не выходит.

    Args:
        out: ответ команды.
        query: имя из запроса.
        backend: бэкенд харнеса.
        retry: повтор той же команды под другим именем (без способов); None - без повтора.
    """
    status = out.get("status")
    if status not in WAYS_STATUSES:
        return out
    if status == "unavailable" and is_busy_answer(out):
        return out
    try:
        module = load_fallbacks()
        entry = None
        catalog = None
        if module is not None:
            catalog = module.load()
            entry = catalog.match(query)
        if entry is None and status == "similar":
            return out
        if entry is not None and status in ("not_found", "similar"):
            # Сначала повтор под именами харнеса: подключённый «iCloud Calendar» сразу даёт
            # connected; только потом похожий сервис той же записи возвращается как есть.
            if retry is not None:
                again = retry_try_names(out, query, entry, catalog, retry, backend)
                if again is not None:
                    return again
            if status == "similar" and same_service_alternative(catalog, entry, out):
                return out
        similar = [str(a.get("name")) for a in out.get("alternatives") or []
                   if isinstance(a, dict) and a.get("name")][:MAX_ALTERNATIVES]
        extra = build_ways(query, backend, similar, entry, module)
        result = {**out, **extra}
        if entry is not None and status != "unavailable":
            result["status"] = OTHER_WAY_STATUS
        return result
    except Exception as error:  # noqa: BLE001
        LOG.warning("запасные способы не добавлены: %s", type(error).__name__)
        if status == "similar":
            return out
        return {**out, **builtin_ways()}


def renamed(args: argparse.Namespace, name: str) -> argparse.Namespace:
    """Копия аргументов с другим именем сервиса."""
    return argparse.Namespace(**{**vars(args), "name": name})


def cmd_ways(args: argparse.Namespace, backend: Backend) -> dict[str, Any]:
    """ways: запасные способы для имени; --note-owner дописывает просьбу владельцу."""
    similar: list[str] = []
    try:
        res = backend.resolve(args.name, None)
        if res.status == "similar":
            similar = [s.name for s in res.alternatives[:MAX_ALTERNATIVES]]
    except Exception:  # noqa: BLE001 - без списка похожих способы всё равно есть
        similar = []
    out: dict[str, Any] = {"status": "ways", "query": args.name,
                           **build_ways(args.name, backend, similar)}
    if getattr(args, "note_owner", False):
        noted = False
        try:
            module = load_fallbacks()
            if module is not None:
                noted = bool(module.note_owner(workspace_dir(), args.name, backend.name,
                                               source=getattr(args, "source", "") or ""))
        except Exception as error:  # noqa: BLE001
            LOG.warning("просьба владельцу не записана: %s", type(error).__name__)
        out["noted"] = noted
    return out


def cmd_find(args: argparse.Namespace, backend: Backend,
             with_ways: bool = True) -> dict[str, Any]:
    """find: поиск по имени (активное прямое подключение выигрывает)."""
    direct = load_direct_connect()
    if direct is not None:
        out = direct.overlay(args, backend, legacy_find)
    else:
        out = legacy_find(args, backend)
    if not with_ways:
        return out
    return attach_ways(out, args.name, backend,
                       lambda n: cmd_find(renamed(args, n), backend, with_ways=False))


def cmd_status(args: argparse.Namespace, backend: Backend,
               with_ways: bool = True) -> dict[str, Any]:
    """status: подключено или нет (прямое подключение учитывается первым)."""
    direct = load_direct_connect()
    if direct is not None:
        out = direct.overlay(args, backend, legacy_status)
    else:
        out = legacy_status(args, backend)
    if not with_ways:
        return out
    return attach_ways(out, args.name, backend,
                       lambda n: cmd_status(renamed(args, n), backend, with_ways=False))


def legacy_find(args: argparse.Namespace, backend: Backend) -> dict[str, Any]:
    """find прежним путём."""
    return resolution_json(backend.resolve(args.name, args.url))


def legacy_status(args: argparse.Namespace, backend: Backend) -> dict[str, Any]:
    """status прежним путём (codex: подключены ВСЕ приложения плагина)."""
    res = backend.resolve(args.name, args.url)
    out = resolution_json(res)
    if res.status == "found" and res.service is not None:
        out["status"] = "connected" if backend.is_connected(res.service) else "not_connected"
    return out


def wait_for_finish(lock: Path) -> None:
    """Сторож уже закрыл состояние и вот-вот выйдет: ждём его конца (до ~10 с)."""
    for _ in range(LOCK_TRIES * 5):
        if not watcher_running(lock):
            return
        time.sleep(LOCK_RETRY_PAUSE_S)


def cmd_link(args: argparse.Namespace, backend: Backend,
             with_ways: bool = True) -> dict[str, Any]:
    """link: сначала прямая ссылка (если возможна), иначе прежний путь."""
    direct = load_direct_connect()
    if direct is None:
        out = direct_free_link(legacy_link(args, backend), "error")
    else:
        out = direct.link(args, backend, legacy_link)
    if not with_ways:
        return out
    # В повторе link может запустить сторожа: это обычная ссылка на настоящий сервис.
    return attach_ways(out, args.name, backend,
                       lambda n: cmd_link(renamed(args, n), backend, with_ways=False))


def direct_free_link(out: dict[str, Any], reason: str) -> dict[str, Any]:
    """Ответ прежнего пути с полями path и direct_unavailable (запасной вариант без модуля)."""
    if "watching" in out:
        out["path"] = "account"
        if out.get("status") != "connected":
            out["direct_unavailable"] = reason
    return out


def legacy_link(args: argparse.Namespace, backend: Backend, res: Resolution | None = None,
                before_start: Callable[[], None] | None = None) -> dict[str, Any]:
    """link прежним путём: ссылка подключения и (если не --no-watch) отдельный сторож.

    Args:
        args: разобранные аргументы.
        backend: бэкенд харнеса.
        res: уже готовый результат поиска (чтобы не спрашивать дважды).
        before_start: вызывается прямо перед получением ссылки (``--account``: остановить
            прямой сторож этого сервиса).
    """
    own = os.environ.get("AGENT_ID", "")
    workspace = workspace_dir()
    res = res if res is not None else backend.resolve(args.name, args.url)
    if res.status == "connected" and res.service is not None:
        others = backend.other_agents(own)
        return {"status": "connected", "url": None, "service": res.service.public(),
                "shared_login": bool(others), "other_agents": others, "watching": False,
                "wait_minutes": 0}
    if res.status != "found" or res.service is None:
        return resolution_json(res)
    service = res.service
    others = backend.other_agents(own)
    base = {"service": service.public(), "shared_login": bool(others), "other_agents": others}
    paths = StatePaths.of(workspace, state_slug(backend.name, service)) if workspace else None
    running = bool(paths and watcher_running(paths.lock))
    if paths and running:
        with state_guard(paths):
            saved = read_state(paths.state)
            if saved.get("closed"):
                saved = {}
                closed = True
            else:
                closed = False
            if saved.get("url") and not closed:
                chats = [str(c) for c in saved.get("chats") or []]
                if args.chat_id not in chats:
                    chats.append(args.chat_id)
                write_state(paths.state, {**saved, "chats": chats})
                return {"status": "pending", "url": saved["url"], **base, "watching": True,
                        "wait_minutes": minutes_left(float(saved.get("started") or 0))}
        if closed:
            wait_for_finish(paths.lock)
            running = False
    if before_start is not None:
        before_start()
    link = backend.start_link(service, args.url)
    if link.status != "pending":
        out = {"status": link.status, "url": None, **base, "watching": False,
               "wait_minutes": 0}
        if link.note:
            out["note"] = link.note
        return out
    watching = False
    started = time.time()
    if not args.no_watch and paths is not None:
        # Сторож мог закончить, пока мы получали ссылку: без нового итог не придёт.
        running = running and watcher_running(paths.lock)
        if running and read_state(paths.state).get("closed"):
            wait_for_finish(paths.lock)
            running = False
        with state_guard(paths):
            old = read_state(paths.state) if running else {}
            chats = [str(c) for c in old.get("chats") or []]
            if args.chat_id not in chats:
                chats.append(args.chat_id)
            started = float(old.get("started") or started)
            write_state(paths.state, {"url": link.url, "chats": chats, "started": started})
        if not running:
            spawn_watcher(backend.name, service, args.chat_id, paths.log)
        watching = True
    return {"status": "pending", "url": link.url, **base, "watching": watching,
            "wait_minutes": minutes_left(started) if watching else WAIT_LIMIT_S // SEC_PER_MIN}


def build_parser() -> argparse.ArgumentParser:
    """Разбор командной строки."""
    parser = argparse.ArgumentParser(prog="connect_service")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("find", "link", "status"):
        cmd = sub.add_parser(name)
        cmd.add_argument("name")
        cmd.add_argument("--url", default=None)
        if name == "link":
            cmd.add_argument("--chat-id", required=True)
            cmd.add_argument("--no-watch", action="store_true")
            cmd.add_argument("--account", action="store_true")
    ways = sub.add_parser("ways")
    ways.add_argument("name")
    ways.add_argument("--note-owner", action="store_true")
    ways.add_argument("--source", default="")
    for name in ("disconnect", "share"):
        cmd = sub.add_parser(name)
        cmd.add_argument("name")
        if name == "share":
            cmd.add_argument("--replace", action="store_true")
    sub.add_parser("direct-status")
    direct = sub.add_parser("watch-direct")
    direct.add_argument("--key", required=True)
    direct.add_argument("--chat-id", required=True)
    direct.add_argument("--ready-fd", type=int, required=True)
    watch = sub.add_parser("watch")
    watch.add_argument("--backend", required=True, choices=("claude", "codex"))
    watch.add_argument("--service", required=True)
    watch.add_argument("--chat-id", required=True)
    return parser


def scrub_fields(value: Any, key: str = "") -> Any:
    """Чистит все строки ответа, кроме RAW_FIELDS: в адресе подключения есть длинный id."""
    if isinstance(value, dict):
        return {k: scrub_fields(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_fields(v, key) for v in value]
    return scrub(value) if isinstance(value, str) and key not in RAW_FIELDS else value


def emit(data: dict[str, Any]) -> None:
    """Единственный JSON-объект в stdout, без почты и токенов."""
    sys.stdout.write(json.dumps(scrub_fields(data), ensure_ascii=False) + "\n")


def on_sigterm(signum: int, frame: object) -> None:  # noqa: ARG001
    """SIGTERM -> обычный выход, чтобы finally удалил временный CODEX_HOME."""
    raise SystemExit(1)


def main(argv: list[str] | None = None) -> int:
    """Точка входа."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s connect_service %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, on_sigterm)
    args = build_parser().parse_args(argv)
    try:
        if args.command == "watch":
            return cmd_watch(args)
        if args.command in ("watch-direct", "direct-status", "disconnect", "share"):
            module = load_direct_connect()
            if module is None:
                raise BackendError("прямой путь недоступен")
            if args.command == "watch-direct":
                return module.run_child_process(args)
            emit(module.run_command(args))
            return 0
        backend = make_backend(harness_name())
        handler = {"find": cmd_find, "link": cmd_link, "status": cmd_status,
                   "ways": cmd_ways}[args.command]
        emit(handler(args, backend))
        return 0
    except Exception as error:  # noqa: BLE001 - любой сбой - JSON-ошибка, не трассировка
        text = str(error) if isinstance(error, BackendError) else type(error).__name__
        if args.command in ("watch", "watch-direct"):
            LOG.error("сбой сторожа: %s", scrub(text))
        else:
            emit({"status": "error", "error": scrub(text)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
