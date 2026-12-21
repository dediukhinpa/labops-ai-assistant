#!/usr/bin/env python3
"""Прямой путь подключения сервиса: ссылка сервиса, возврат на порт 443 сервера агента.

Здесь вся логика прямого пути; ``connect_service.py`` лишь вызывает ``link``, ``overlay`` и
``run_command``. Порядок для человека (решение владельца): сначала прямая ссылка, запасной путь
(claude.ai / ChatGPT) - только пока прямая ссылка НЕ отправлена, то есть подготовка не удалась.
Человек всегда получает одну ссылку.

Процессы:

* родитель (``link``) выбирает путь, запускает ``watch-direct`` в новой сессии процессов и ждёт
  от него одну строку JSON о готовности (не дольше READY_WAIT_S), иначе гасит всю группу;
* ребёнок (``run_child``) один владеет портом: блокировка, порт, сертификат, метаданные,
  регистрация, ссылка, состояние, готовность, ожидание возврата, проверка ключа, итог.

Коды причин ``direct_unavailable``: unsupported (сервиса нет среди прямых или задан --url),
no_bridge (нет метки моста или рабочей папки), off (выключено), no_right (нет помощника или
права), requested (--account), busy (443 занят), cert, service, timeout, error, host_changed (имя
сервера стало другим, чем в адресе возврата, записанном в приложении человека).

Сервисы «только через своё приложение» (``apps.json``, модуль ``direct_apps``): ``link`` без
сохранённого приложения отвечает ``app_setup`` (порт не открывается), после ``--app-ready`` тот же
``watch-direct`` открывает страницу ввода, затем ждёт возврат; при недоступности отвечает
``other_way``. Без ``apps.json`` и без модуля всё работает как раньше.
В журнал не пишутся ссылки, коды, ключи и тексты ответов сервиса.
"""

from __future__ import annotations

import fcntl
import io
import ipaddress
import json
import logging
import os
import secrets as rnd
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import connect_service as cs
import direct_bridge
import direct_oauth
from direct_http import NetError, Transport
from direct_store import (KIND_APP, STATE_EXPIRED, Connection, Expired, SharedExists,
                          Store)

LOG = logging.getLogger("direct_connect")

# --- константы ---------------------------------------------------------------------------
HELPER_PATH = Path("/usr/local/sbin/labops-connect-port")
ENV_BRIDGE, ENV_SWITCH = "LABOPS_DIRECT_BRIDGE", "LABOPS_DIRECT_CONNECT"
CALLBACK_PATH = "/connect/callback"
SLUG_PREFIX = "direct-"
TLS_SUBDIR = Path("shared") / "secrets" / "connect-direct" / "tls"
# Подготовка ссылки (прямой путь) - до 60 с; вместе с запасным путём (30 с у claude) и проверкой
# права (до 30 с) команда укладывается в 180 с, как сказано в SKILL.md.
READY_WAIT_S = 60.0
RIGHT_CHECK_S = 5.0
WAIT_LIMIT_S = float(cs.WAIT_LIMIT_S)
# Аварийный SIGALRM срабатывает чуть позже обычного предела (запас на итог и доставку).
ALARM_MARGIN_S = 120.0
TOOLS_ATTEMPTS = 3
TOOLS_BUDGET_S = 25.0
TOOLS_RETRY_PAUSE_S = 1.0
CLAUDE_PAUSE_S = 5.0
KILL_GRACE_S = 3.0
JOIN_POLL_S = 0.2
READ_CHUNK = 4096
READY_POLL_S = 0.5
MIN_PID = 1
FILE_MODE = 0o600

R_UNSUPPORTED, R_NO_BRIDGE, R_OFF = "unsupported", "no_bridge", "off"
R_NO_RIGHT, R_REQUESTED, R_BUSY = "no_right", "requested", "busy"
R_CERT, R_SERVICE, R_TIMEOUT, R_ERROR = "cert", "service", "timeout", "error"
R_HOST_CHANGED = "host_changed"
# Исключения открытия порта (из direct_page) по имени класса; прочее - общий сбой.
PORT_REASONS = {"PortBusy": R_BUSY, "NoRight": R_NO_RIGHT}

BUSY_NOTE = "Порт занят другим подключением: сервис ждёт его завершения, повторите позже."
EXPIRED_NOTE = "Вход истёк: человеку нужна новая ссылка (запусти link)."
NOT_DIRECT_NOTE = ("Это подключение не прямое: оно отключается человеком в настройках "
                   "ChatGPT или claude.ai.")
UNREVOKED_NOTE = ("Ключ у нас удалён, но сервис не подтвердил отзыв: доступ можно отозвать "
                  "в настройках самого сервиса.")
SHARED_EXISTS_NOTE = ("Общее подключение к этому сервису уже есть: замена переключит всех агентов "
                      "на другой аккаунт. Спроси человека; по его согласию повтори share с "
                      "--replace (прежний ключ будет отозван).")
SHARE_CODEX_NOTE = "Остальные агенты увидят новые инструменты после своего перезапуска."
# --- подключение через своё приложение человека ---
PATH_DIRECT, PATH_APP = "direct", "app"
APP_FORM_PREFIX = "/connect/app/"
APP_TOKEN_BYTES = 24          # 192 бита (требование: не меньше 128)
APP_STATE_BYTES = 32          # 256 бит
APP_PROFILE_TOOL = "profile"
APP_DISCONNECT_NOTES = {
    "meta_instagram": ("Доступ у Instagram отозвать из скрипта нельзя: ключ у нас удалён, а "
                       "приложение можно убрать в Instagram: настройки, «Приложения и сайты»."),
    "meta_threads": ("Доступ у Threads отозвать из скрипта нельзя: ключ у нас удалён, а "
                     "приложение можно убрать в Threads: «Разрешения для веб-сайтов»."),
}
APP_DISCONNECT_DEFAULT_NOTE = ("Доступ у сервиса отозвать из скрипта нельзя: ключ у нас удалён, "
                               "а приложение можно убрать в настройках самого сервиса.")
APP_NO_SHARE_NOTE = ("Подключение через своё приложение общим не делается: у каждого агента "
                     "оно своё.")
APP_NOT_CONNECTED_NOTE = ("Сервис подключается через ваше собственное приложение: запусти link, "
                          "агент проведёт по шагам.")


class Fail(Exception):
    """Подготовка прямой ссылки не удалась; ``reason`` - короткий код причины."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --- окружение ---------------------------------------------------------------------------
class ChildProc:
    """Дочерний сторож: умеет убить свою группу процессов."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self.pid = proc.pid

    def kill_group(self) -> None:
        """SIGTERM всей группе, через KILL_GRACE_S - SIGKILL; процесс собран."""
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(self.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            try:
                self._proc.wait(timeout=KILL_GRACE_S)
                break
            except subprocess.TimeoutExpired:
                continue
        try:
            self._proc.wait(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            LOG.error("сторож не завершился")


def default_spawner(ctx: Ctx, key: str, chat_id: str, ready_w: int, log_path: Path) -> ChildProc:
    """Запускает ``watch-direct`` отдельным процессом; владение ``ready_w`` переходит сюда."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, FILE_MODE)
    try:
        proc = subprocess.Popen(
            [sys.executable, str(Path(cs.__file__).resolve()), "watch-direct", "--key", key,
             "--chat-id", chat_id, "--ready-fd", str(ready_w)],
            stdin=subprocess.DEVNULL, stdout=log_fd, stderr=log_fd, start_new_session=True,
            close_fds=True, pass_fds=(ready_w,))
    finally:
        os.close(log_fd)
        os.close(ready_w)
    return ChildProc(proc)


@dataclass
class Ctx:
    """Окружение прямого пути; всё подменяемое в тестах - поля, а не переменные окружения."""

    workspace: Path | None
    lab: Path
    agent_id: str = ""
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    helper: Path = HELPER_PATH
    catalog: list[dict[str, Any]] | None = None
    transport: Transport | None = None
    clock: cs.Clock = field(default_factory=cs.Clock)
    spawner: Callable[..., Any] | None = None
    ready_wait_s: float = READY_WAIT_S
    tools_budget_s: float = TOOLS_BUDGET_S
    claude_pause_s: float = CLAUDE_PAUSE_S
    right_runner: Callable[..., Any] = subprocess.run
    euid: Callable[[], int] = os.geteuid
    terminate: Callable[[int], None] = lambda pid: os.kill(pid, signal.SIGTERM)
    # Сервисы «через своё приложение»: модуль direct_apps, их список и поиск имени хоста
    # подменяются в тестах; по умолчанию модуль грузится лениво и его сбой ничего не ломает.
    apps: Any = None
    app_list: list[Any] | None = None
    host_finder: Callable[[], str] | None = None

    @classmethod
    def from_env(cls) -> Ctx:
        """Окружение процесса агента."""
        return cls(workspace=cs.workspace_dir(), lab=cs.lab_dir(),
                   agent_id=os.environ.get("AGENT_ID", ""))

    def store(self) -> Store | None:
        """Хранилище подключений агента (нет рабочей папки - None)."""
        if self.workspace is None:
            return None
        return Store(self.workspace, self.lab, self.transport, apps=self.apps)

    def apps_module(self) -> Any:
        """Модуль direct_apps или None (нет файла или сбой импорта)."""
        if self.apps is not None:
            return self.apps
        try:
            import direct_apps
        except Exception as error:  # noqa: BLE001 - приложения необязательны
            LOG.warning("модуль приложений недоступен: %s", type(error).__name__)
            return None
        return direct_apps

    def app_services(self) -> list[Any]:
        """Сервисы из apps.json (пусто, если модуля или файла нет)."""
        if self.app_list is not None:
            return self.app_list
        module = self.apps_module()
        if module is None:
            return []
        try:
            return list(module.load_apps())
        except Exception as error:  # noqa: BLE001
            LOG.warning("apps.json не прочитан: %s", type(error).__name__)
            return []

    def app_store(self) -> Any:
        """Хранилище приложений агента или None."""
        module = self.apps_module()
        if module is None or self.workspace is None:
            return None
        return module.AppStore(self.workspace)

    def entries(self) -> list[dict[str, Any]]:
        """Записи каталога с блоком direct."""
        try:
            items = self.catalog if self.catalog is not None else cs.load_catalog()
        except cs.BackendError:
            return []
        return [e for e in items if isinstance(e.get("direct"), dict)]


@dataclass
class Plan:
    """Выбор пути для одного ``link``/``find``/``status``."""

    entry: dict[str, Any] | None
    svc: direct_oauth.DirectService | None
    reason: str          # "" - прямой путь возможен
    readable: bool       # можно смотреть уже готовые прямые подключения
    app: Any = None      # AppService, если имя - сервис «через своё приложение»
    form_host: str = ""  # хост страницы ввода (только app без сохранённых id и секрета)

    @property
    def key(self) -> str:
        """Ключ подключения."""
        if self.svc:
            return self.svc.key
        return str(self.app.key) if self.app is not None else ""

    @property
    def hosts(self) -> tuple[str, ...]:
        """Закреплённые домены сервиса."""
        if self.svc:
            return self.svc.hosts
        return tuple(self.app.hosts) if self.app is not None else ()

    @property
    def path(self) -> str:
        """Значение ``path`` в ответах: direct или app."""
        return PATH_APP if self.app is not None else PATH_DIRECT


def find_entry(name: str, ctx: Ctx) -> dict[str, Any] | None:
    """Запись каталога с прямым путём: имя точно (normalize, с aliases)."""
    want = cs.normalize(name)
    for entry in ctx.entries():
        names = [entry.get("name", ""), *entry.get("aliases", [])]
        if want and want in {cs.normalize(str(n)) for n in names}:
            return entry
    return None


def entry_by_key(key: str, ctx: Ctx) -> dict[str, Any] | None:
    """Запись каталога по ``direct.key``."""
    for entry in ctx.entries():
        if entry["direct"].get("key") == key:
            return entry
    return None


def find_app(name: str, ctx: Ctx) -> Any:
    """Сервис «через своё приложение» по имени (normalize, с псевдонимами) или None."""
    module = ctx.apps_module()
    apps = ctx.app_services()
    if module is None or not apps:
        return None
    try:
        return module.find_app(name, apps)
    except Exception as error:  # noqa: BLE001
        LOG.warning("поиск приложения не удался: %s", type(error).__name__)
        return None


def app_by_key(key: str, ctx: Ctx) -> Any:
    """Сервис «через своё приложение» по ключу или None."""
    for app in ctx.app_services():
        if getattr(app, "key", None) == key:
            return app
    return None


def switched_off(ctx: Ctx) -> bool:
    """Выключатель LABOPS_DIRECT_CONNECT=off."""
    return ctx.env.get(ENV_SWITCH, "").strip().lower() == "off"


def make_plan(name: str, url: str | None, account: bool, no_watch: bool, ctx: Ctx) -> Plan:
    """Выбирает путь; первая сработавшая причина становится ``reason``."""
    entry = find_entry(name, ctx) if not url else None
    svc: direct_oauth.DirectService | None = None
    if entry is not None:
        try:
            svc = direct_oauth.load_direct(entry)
        except direct_oauth.OAuthError:
            entry = None
    app = find_app(name, ctx) if (svc is None and not url) else None
    bridge = ctx.env.get(ENV_BRIDGE) == "1" and ctx.workspace is not None
    readable = (svc is not None or app is not None) and bridge and not switched_off(ctx)
    if account:
        reason = R_REQUESTED
    elif (svc is None and app is None) or no_watch:
        reason = R_UNSUPPORTED
    elif switched_off(ctx):
        reason = R_OFF
    elif not bridge:
        reason = R_NO_BRIDGE
    elif not ctx.helper.exists():
        reason = R_NO_RIGHT
    else:
        reason = ""
    return Plan(entry, svc, reason, readable, app)


def service_of(plan: Plan) -> cs.Service:
    """Service для ответов и итога прямого пути."""
    if plan.app is not None:
        return cs.Service(plan.key, str(plan.app.name), "", "",
                          ref={"direct": True, "key": plan.key, "app": True})
    assert plan.entry is not None and plan.svc is not None
    return cs.Service(plan.svc.key, str(plan.entry["name"]), "", "",
                      ref={"direct": True, "key": plan.svc.key})


def connected_json(plan: Plan, path: str) -> dict[str, Any]:
    """Ответ link: уже подключено."""
    return {"status": "connected", "url": None, "service": service_of(plan).public(),
            "shared_login": False, "other_agents": [], "watching": False, "wait_minutes": 0,
            "path": path}


def pending_json(plan: Plan, url: str, started: float) -> dict[str, Any]:
    """Ответ link: прямая ссылка."""
    return {"status": "pending", "url": url, "service": service_of(plan).public(),
            "shared_login": False, "other_agents": [], "watching": True,
            "wait_minutes": cs.minutes_left(started), "path": plan.path}


def url_allowed(url: str, hosts: tuple[str, ...]) -> bool:
    """Ссылка человека: https и домен из закреплённых (как safe_url, но для списка доменов)."""
    return any(cs.safe_url(url, host) for host in hosts)


# --- link: родитель ----------------------------------------------------------------------
def annotate(out: dict[str, Any], reason: str) -> dict[str, Any]:
    """Поля path и direct_unavailable в ответе прежнего пути (connected - только path)."""
    if "watching" in out:
        out["path"] = "account"
        if out.get("status") != "connected":
            out["direct_unavailable"] = reason
    return out


def link(args: Any, backend: cs.Backend, legacy: Callable[..., dict[str, Any]],
         ctx: Ctx | None = None) -> dict[str, Any]:
    """link: активное прямое, прежнее подключено, прямая ссылка, запасной путь."""
    ctx = ctx or Ctx.from_env()
    plan = make_plan(args.name, args.url, bool(getattr(args, "account", False)),
                     bool(args.no_watch), ctx)
    if plan.app is not None:
        return link_app(plan, args, ctx)
    store = ctx.store() if plan.readable else None
    if store is not None and plan.svc is not None:
        conn = store.get(plan.key)
        if conn is not None and conn.state == "active":
            return connected_json(plan, "direct")
    if plan.reason:
        before = (lambda: stop_watcher(plan, ctx)) if plan.reason == R_REQUESTED else None
        return annotate(legacy(args, backend, None, before), plan.reason)
    res = known_resolution(args, backend)
    if res is not None and res.status == "connected":
        return annotate(legacy(args, backend, res), "")
    result, reason = start_direct(plan, args, ctx)
    if result is not None:
        return result
    try:
        out = legacy(args, backend, res)
    except Exception as error:  # noqa: BLE001 - при busy человеку нужен понятный ответ
        if reason != R_BUSY:
            raise
        LOG.warning("прежний путь недоступен: %s", type(error).__name__)
        out = {"status": "unavailable", "url": None, "service": service_of(plan).public(),
               "shared_login": False, "other_agents": [], "watching": False,
               "wait_minutes": 0}
    if reason == R_BUSY and out.get("status") not in ("pending", "connected"):
        out = {"status": "unavailable", "url": None, "service": service_of(plan).public(),
               "shared_login": False, "other_agents": [], "watching": False,
               "wait_minutes": 0, "note": BUSY_NOTE}
    return annotate(out, reason)


# --- link для сервисов «через своё приложение» -------------------------------------------
def other_way_json(plan: Plan, reason: str) -> dict[str, Any]:
    """Ответ link: прямой путь недоступен; ссылки нет, способы подмешает ``attach_ways``."""
    return {"status": "other_way", "url": None, "service": service_of(plan).public(),
            "shared_login": False, "other_agents": [], "watching": False, "wait_minutes": 0,
            "direct_unavailable": reason}


def pick_host(ctx: Ctx) -> str:
    """Имя сервера для адреса возврата, без порта: сертификат, иначе обратная запись, иначе IP."""
    if ctx.host_finder is not None:
        return ctx.host_finder()
    import direct_acme
    tls_dir = ctx.lab / TLS_SUBDIR
    try:
        meta = direct_acme.load_state(tls_dir).get("cert")
        info = direct_acme.inspect_certificate((tls_dir / direct_acme.CERT_FILE).read_bytes())
        host = str(meta.get("host", "")).lower() if isinstance(meta, dict) else ""
        if host and host in info.sans and info.not_after > time.time():
            return host
    except Exception as error:  # noqa: BLE001 - нет действующего сертификата: ищем имя
        LOG.info("действующего сертификата нет: %s", type(error).__name__)
    net = direct_acme.HostInfo()
    address = net.local_ip()
    name, _ = direct_acme.find_hostname(net, address)
    return name or address


def app_setup_json(plan: Plan, apps_mod: Any, rec: Any) -> dict[str, Any]:
    """Ответ link: приложения нет - ограничения и шаги с точным адресом возврата."""
    texts = apps_mod.person_texts(plan.app, rec.redirect_uri)
    return {"status": "app_setup", "service": service_of(plan).public(), "path": PATH_APP,
            "redirect_uri": rec.redirect_uri, "limits": texts["limits"],
            "steps": texts["steps"], "if_stuck": texts["if_stuck"], "done": texts["done"],
            "watching": False, "url": None}


def link_app(plan: Plan, args: Any, ctx: Ctx) -> dict[str, Any]:
    """link для сервиса «через своё приложение».

    Подключено - ``connected``; нет моста, права, порта и т.п. - ``other_way``; приложения нет
    (или нет id и секрета, а человек не сказал «готово») - ``app_setup`` без порта; иначе
    ``watch-direct`` открывает страницу ввода (или сразу ссылку «Разрешить»).
    """
    store = ctx.store() if plan.readable else None
    if store is not None:
        conn = store.get(plan.key)
        if conn is not None and conn.state == "active":
            return connected_json(plan, PATH_APP)
    if plan.reason:
        return other_way_json(plan, plan.reason)
    try:
        apps_mod, app_store = ctx.apps_module(), ctx.app_store()
        if apps_mod is None or app_store is None:
            return other_way_json(plan, R_ERROR)
        rec = app_store.get(plan.key)
        ready = rec is not None and bool(rec.ready)
        wants = bool(getattr(args, "app_ready", False))
        if not ready and not (wants and rec is not None and rec.redirect_uri):
            # Адрес возврата запоминается один раз и дальше используется ровно он.
            if rec is None or not rec.redirect_uri:
                rec = app_store.begin(plan.key, f"https://{pick_host(ctx)}{CALLBACK_PATH}")
            return app_setup_json(plan, apps_mod, rec)
        plan.form_host = "" if ready else str(urlsplit(rec.redirect_uri).hostname or "")
    except Exception as error:  # noqa: BLE001 - любой сбой: другой способ, а не трассировка
        LOG.error("подготовка приложения не удалась: %s", type(error).__name__)
        return other_way_json(plan, R_CERT if type(error).__name__ == "AcmeError" else R_ERROR)
    result, reason = start_direct(plan, args, ctx)
    if result is not None:
        return result
    return other_way_json(plan, reason)


def known_resolution(args: Any, backend: cs.Backend) -> cs.Resolution | None:
    """Спрашивает прежний бэкенд, подключено ли уже; сбой не мешает прямому пути.

    Returns:
        Resolution (connected - если подключено) или None при сбое.
    """
    try:
        res = backend.resolve(args.name, None)
        if res.status == "found" and res.service is not None and backend.name == "codex":
            if backend.is_connected(res.service):
                return cs.Resolution("connected", res.service)
        return res
    except Exception as error:  # noqa: BLE001
        LOG.warning("прежний бэкенд не ответил: %s", type(error).__name__)
        return None


def stop_watcher(plan: Plan, ctx: Ctx) -> None:
    """Аккуратно завершает прямой сторож сервиса: порт закрыт, итога в чат нет."""
    if ctx.workspace is None or plan.svc is None:
        return
    paths = cs.StatePaths.of(ctx.workspace, SLUG_PREFIX + plan.key)
    if not cs.watcher_running(paths.lock):
        return
    pid = cs.read_state(paths.state).get("pid")
    if isinstance(pid, int) and pid > MIN_PID:
        try:
            ctx.terminate(pid)
        except OSError:
            return
    cs.wait_for_finish(paths.lock)


def join_existing(plan: Plan, chat_id: str, paths: cs.StatePaths, ctx: Ctx
                  ) -> dict[str, Any] | None:
    """Сторож этого сервиса уже работает: та же ссылка, чат добавляется. None - сторож исчез."""
    deadline = time.monotonic() + ctx.ready_wait_s
    while cs.watcher_running(paths.lock):
        with cs.state_guard(paths):
            saved = cs.read_state(paths.state)
            if saved.get("url") and not saved.get("closed"):
                chats = [str(c) for c in saved.get("chats") or []]
                if chat_id not in chats:
                    chats.append(chat_id)
                cs.write_state(paths.state, {**saved, "chats": chats})
                return pending_json(plan, str(saved["url"]), float(saved.get("started") or 0))
        if time.monotonic() >= deadline:
            return None
        ctx.clock.sleep(JOIN_POLL_S)
    return None


def read_ready(fd: int, wait_s: float) -> str | None:
    """Одна строка из pipe: текст, пустая строка при EOF без данных, None - не дождались."""
    deadline = time.monotonic() + wait_s
    buf = b""
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        ready, _, _ = select.select([fd], [], [], min(left, READY_POLL_S))
        if not ready:
            continue
        chunk = os.read(fd, READ_CHUNK)
        if not chunk:
            return buf.decode("utf-8", "replace").strip()
        buf += chunk
        if b"\n" in buf:
            return buf.split(b"\n", 1)[0].decode("utf-8", "replace").strip()


def start_direct(plan: Plan, args: Any, ctx: Ctx) -> tuple[dict[str, Any] | None, str]:
    """Прямая ссылка: (ответ, "") или (None, причина) - тогда идём прежним путём."""
    assert ctx.workspace is not None and plan.key
    paths = cs.StatePaths.of(ctx.workspace, SLUG_PREFIX + plan.key)
    if cs.watcher_running(paths.lock):
        joined = join_existing(plan, args.chat_id, paths, ctx)
        if joined is not None:
            return joined, ""
        cs.wait_for_finish(paths.lock)
    read_fd, write_fd = os.pipe()
    spawner = ctx.spawner or default_spawner
    try:
        child = spawner(ctx, plan.key, args.chat_id, write_fd, paths.log)
    except OSError as error:
        LOG.error("сторож не запущен: %s", type(error).__name__)
        os.close(read_fd)
        return None, R_ERROR
    try:
        line = read_ready(read_fd, ctx.ready_wait_s)
    finally:
        os.close(read_fd)
    if line is None:
        child.kill_group()
        return None, R_TIMEOUT
    info = parse_ready(line, plan)
    if info is None:
        child.kill_group()
        return None, R_ERROR
    if "reason" in info:
        return None, str(info["reason"])
    return pending_json(plan, info["url"], float(info["started"])), ""


def parse_ready(line: str, plan: Plan) -> dict[str, Any] | None:
    """Разбор строки готовности; ссылка обязана быть https на закреплённый домен."""
    try:
        data = json.loads(line)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("ok") is not True:
        reason = data.get("reason")
        allowed = {R_BUSY, R_NO_RIGHT, R_CERT, R_SERVICE, R_TIMEOUT, R_ERROR}
        if plan.app is not None:
            allowed.add(R_HOST_CHANGED)
        return {"reason": reason if reason in allowed else R_ERROR}
    url, started = data.get("url"), data.get("started")
    if not isinstance(url, str) or not isinstance(started, (int, float)):
        return None
    if plan.form_host:
        # Страница ввода живёт на нашем сервере, а не на домене сервиса.
        parts = urlsplit(url)
        ok = (parts.scheme == "https" and (parts.hostname or "") == plan.form_host
              and parts.path.startswith(APP_FORM_PREFIX) and not parts.query
              and not parts.fragment)
    else:
        ok = bool(plan.hosts) and url_allowed(url, plan.hosts)
    if not ok:
        return None
    return {"url": url, "started": started}


# --- find / status ------------------------------------------------------------------------
def overlay(args: Any, backend: cs.Backend, legacy: Callable[..., dict[str, Any]],
            ctx: Ctx | None = None) -> dict[str, Any]:
    """find/status: активное прямое -> connected; истёкшее -> not_connected (или прежнее)."""
    ctx = ctx or Ctx.from_env()
    plan = make_plan(args.name, args.url, False, False, ctx)
    store = ctx.store() if plan.readable else None
    conn = store.get(plan.key) if store is not None else None
    if conn is None:
        if plan.app is not None and plan.readable:
            return overlay_app_unconnected(plan, args, backend, legacy)
        return legacy(args, backend)
    base = {"service": service_of(plan).public(), "alternatives": []}
    if conn.state == "active":
        return {"status": "connected", **base, "path": plan.path}
    try:
        out = legacy(args, backend)
    except Exception as error:  # noqa: BLE001 - истёкший вход важнее сбоя прежнего пути
        LOG.warning("прежний бэкенд не ответил: %s", type(error).__name__)
        out = {}
    if out.get("status") == "connected":
        return out
    return {"status": "not_connected", **base, "note": EXPIRED_NOTE}


def overlay_app_unconnected(plan: Plan, args: Any, backend: cs.Backend,
                            legacy: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    """find/status сервиса «через своё приложение» без подключения: можно подключить через link."""
    try:
        out = legacy(args, backend)
    except Exception as error:  # noqa: BLE001
        LOG.warning("прежний бэкенд не ответил: %s", type(error).__name__)
        out = {}
    if out.get("status") in ("connected", "found", "not_connected", "pending"):
        return out
    return {"status": "not_connected", "service": service_of(plan).public(),
            "alternatives": [], "path": PATH_APP, "note": APP_NOT_CONNECTED_NOTE}


# --- ребёнок: ожидание возврата ----------------------------------------------------------
class Reporter:
    """Одна строка JSON о готовности родителю; потом pipe закрывается."""

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def send(self, data: dict[str, Any]) -> bool:
        """Пишет строку и закрывает pipe; False - родителя уже нет."""
        if self._fd is None:
            return False
        try:
            os.write(self._fd, (json.dumps(data) + "\n").encode())
            return True
        except OSError:
            return False
        finally:
            self.close()

    def gone(self) -> bool:
        """Родитель закрыл свой конец pipe (его нет или он нас бросил)."""
        if self._fd is None:
            return False
        poller = select.poll()
        poller.register(self._fd, 0)
        mask = select.POLLERR | select.POLLHUP | select.POLLNVAL
        return any(event & mask for _, event in poller.poll(0))

    def close(self) -> None:
        """Закрывает pipe (повторно безопасно)."""
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


@dataclass
class Deps:
    """Подменяемые части ребёнка: порт, сертификат, страница, сигналы, доставка."""

    open_port: Callable[[], Any]
    ensure_certificate: Callable[..., Any]
    serve_once: Callable[..., str]
    arm_deadline: Callable[[float], None]
    disarm: Callable[[], None]
    harness: str = ""
    delivery: Any = None


def real_deps() -> Deps:
    """Боевые direct_page и direct_acme (импортируются лениво)."""
    import direct_acme
    import direct_page
    return Deps(direct_page.open_port, direct_acme.ensure_certificate, direct_page.serve_once,
                direct_page.arm_deadline, direct_page.disarm)


class Outcome:
    """Итог входа человека (заполняет обработчик страницы)."""

    def __init__(self) -> None:
        self.value = ""


class TrialStore:
    """Хранилище в памяти для проверки нового ключа: на диск он до успеха не попадает."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self._tools: list[dict[str, Any]] | None = None

    def get(self, key: str) -> Connection | None:
        """Проверяемое подключение."""
        return self._conn if key == self._conn.key else None

    def access_token(self, key: str, rejected: str | None = None) -> str:  # noqa: ARG002
        """Новый ключ; отвергнутый сервисом не обновляем - вход просто не удался."""
        if rejected:
            raise Expired("сервис отверг новый ключ")
        return self._conn.access_token

    def save_tools(self, key: str, tools: list[dict[str, Any]]) -> None:  # noqa: ARG002
        """Запоминает список инструментов."""
        self._tools = tools

    def load_tools(self, key: str) -> list[dict[str, Any]] | None:  # noqa: ARG002
        """Полученный список или None."""
        return self._tools


def fetch_tools(store: Any, key: str, transport: Transport | None, budget_s: float
                ) -> list[dict[str, Any]] | None:
    """tools/list новым ключом: до TOOLS_ATTEMPTS попыток, общий срок ``budget_s``."""
    box: list[list[dict[str, Any]] | None] = [None]

    def work() -> None:
        bridge = direct_bridge.Bridge(store, transport, out=io.StringIO())
        for attempt in range(TOOLS_ATTEMPTS):
            try:
                bridge.refresh_tools(key)
                box[0] = store.load_tools(key) or []
                return
            except Exception as error:  # noqa: BLE001 - любая неудача - лишь попытка
                LOG.warning("tools/list не удался: %s", type(error).__name__)
                if attempt + 1 < TOOLS_ATTEMPTS:
                    time.sleep(TOOLS_RETRY_PAUSE_S)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(budget_s)
    return box[0]


def forget_registration_quietly(svc: direct_oauth.DirectService, meta: direct_oauth.Meta,
                                reg: direct_oauth.Registration, store: Store) -> None:
    """После тишины в 30 минут регистрация клиента могла стать негодной: забываем её.

    Следующая ссылка зарегистрирует клиента заново, а не повторит прежнюю ошибку сервиса.
    """
    try:
        direct_oauth.forget_registration(svc, meta, reg.redirect_uri, store)
    except Exception as error:  # noqa: BLE001 - итог важнее уборки
        LOG.warning("регистрация не забыта: %s", type(error).__name__)


def revoke_quietly(conn: Connection, transport: Transport | None) -> None:
    """Отзыв только что полученного ключа; сбой не страшен (ключ нигде не сохранён)."""
    try:
        direct_oauth.revoke(conn, transport)
    except Exception as error:  # noqa: BLE001
        LOG.warning("отзыв не удался: %s", type(error).__name__)


def complete_login(ctx: Ctx, store: Store, conn: Connection) -> str:
    """Проверяет новый ключ в памяти и только затем кладёт в хранилище.

    Неудачная проверка не трогает прежнюю (истёкшую) запись, а оборванный процесс не
    оставляет непроверенный ключ на диске. В общую папку ключ идёт, только если заменяет
    истёкшее общее (общий доступ человек уже разрешал). Живое общее, которое появилось за
    время входа, чужое: не трогаем, сохраняем своё.
    """
    if conn.kind == KIND_APP:
        return complete_app_login(ctx, store, conn)
    tools = fetch_tools(TrialStore(conn), conn.key, ctx.transport, ctx.tools_budget_s)
    if tools is None:
        revoke_quietly(conn, ctx.transport)
        return cs.OUTCOME_ERROR
    previous = store.owned(conn.key)
    renew_shared = (previous is not None and previous.shared
                    and previous.state == STATE_EXPIRED)
    try:
        store.save(conn, shared=renew_shared)
        store.save_tools(conn.key, tools)
    except Exception as error:  # noqa: BLE001
        LOG.error("ключ не сохранён: %s", type(error).__name__)
        revoke_quietly(conn, ctx.transport)
        return cs.OUTCOME_ERROR
    return cs.OUTCOME_CONNECTED


def verify_app(ctx: Ctx, conn: Connection) -> list[dict[str, Any]] | None:
    """Инструменты из кода и один вызов ``profile`` новым ключом (в срок ``tools_budget_s``).

    Returns:
        Список инструментов или None, если проверка не прошла.
    """
    apps = ctx.apps_module()
    if apps is None:
        return None
    box: list[list[dict[str, Any]] | None] = [None]

    def work() -> None:
        try:
            tools = list(apps.tools(conn.flavor))
            result = apps.call(conn, APP_PROFILE_TOOL, {}, ctx.transport)
            if isinstance(result, dict) and not result.get("isError"):
                box[0] = tools
        except Exception as error:  # noqa: BLE001 - любая неудача - проверка не пройдена
            LOG.warning("проверка ключа приложения не удалась: %s", type(error).__name__)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(ctx.tools_budget_s)
    return box[0]


def complete_app_login(ctx: Ctx, store: Store, conn: Connection) -> str:
    """Проверка ключа приложения и сохранение; отзывать нечего: у Meta отзыва по API нет."""
    tools = verify_app(ctx, conn)
    if tools is None:
        return cs.OUTCOME_ERROR
    try:
        store.save(conn, shared=False)  # ключ приложения общим не бывает
        store.save_tools(conn.key, tools)
    except Exception as error:  # noqa: BLE001
        LOG.error("ключ не сохранён: %s", type(error).__name__)
        return cs.OUTCOME_ERROR
    return cs.OUTCOME_CONNECTED


def make_handler(ctx: Ctx, svc: direct_oauth.DirectService, meta: direct_oauth.Meta,
                 reg: direct_oauth.Registration, flow: direct_oauth.Flow, store: Store,
                 outcome: Outcome) -> Callable[[dict[str, list[str]]], tuple[bool, bool]]:
    """Обработчик страницы возврата: ``(завершить, удачно)``."""

    def handler(params: dict[str, list[str]]) -> tuple[bool, bool]:
        try:
            return decide(params)
        except Exception as error:  # noqa: BLE001 - исключение страницы оборвало бы итог
            LOG.error("обработчик возврата упал: %s", type(error).__name__)
            outcome.value = cs.OUTCOME_ERROR
            return True, False

    def decide(params: dict[str, list[str]]) -> tuple[bool, bool]:
        try:
            code = direct_oauth.check_callback(params, flow)
        except direct_oauth.Declined:
            outcome.value = cs.OUTCOME_DECLINED
            return True, False
        except direct_oauth.CallbackRejected:
            if not flow.used:
                return False, False  # чужой state: ждём дальше
            outcome.value = cs.OUTCOME_ERROR  # наш state, но возврат негоден: повтор невозможен
            return True, False
        try:
            conn = direct_oauth.exchange(svc, meta, reg, flow, code, ctx.transport)
        except Exception as error:  # noqa: BLE001
            LOG.error("обмен кода не удался: %s", type(error).__name__)
            outcome.value = cs.OUTCOME_ERROR
            return True, False
        outcome.value = complete_login(ctx, store, conn)
        return True, outcome.value == cs.OUTCOME_CONNECTED

    return handler


class ClaudeDirectDelivery:
    """claude: мост сам шлёт list_changed, поэтому команд в панель нет, лишь пауза."""

    def __init__(self, inner: Any, pause_s: float, clock: cs.Clock) -> None:
        self._inner, self._pause, self._clock = inner, pause_s, clock
        self._waited = False

    def send(self, outcome: str, service: cs.Service, chat_id: str, **_: Any) -> bool:
        """Первое сообщение о подключении ждёт паузу; инструменты считаются обновлёнными."""
        if outcome == cs.OUTCOME_CONNECTED and not self._waited:
            self._waited = True
            self._clock.sleep(self._pause)
        return bool(self._inner.send(outcome, service, chat_id, refreshed_before=True))


def build_direct_delivery(ctx: Ctx, deps: Deps) -> Any:
    """Доставка по харнесу (или подмена из ``deps``)."""
    if deps.delivery is not None:
        return deps.delivery
    assert ctx.workspace is not None
    inner = cs.build_delivery(deps.harness, ctx.workspace, ctx.clock)
    if deps.harness == "codex":
        return inner
    return ClaudeDirectDelivery(inner, ctx.claude_pause_s, ctx.clock)


def prepare(ctx: Ctx, deps: Deps, svc: direct_oauth.DirectService, reporter: Reporter,
            holder: dict[str, Any]) -> tuple[Any, Any, Any, Any, Any]:
    """Порт, сертификат, метаданные, регистрация, ссылка. Fail(код) при неудаче.

    Returns:
        (listener, certificate, meta, registration, flow); ссылка - в ``holder["url"]``.
    """
    assert ctx.workspace is not None
    try:
        listener = deps.open_port()
    except Exception as error:  # noqa: BLE001
        raise Fail(PORT_REASONS.get(type(error).__name__, R_ERROR)) from None
    holder["listener"] = listener
    check_parent(reporter)
    tls_dir = ctx.lab / TLS_SUBDIR
    try:
        cert = deps.ensure_certificate(listener, tls_dir, require_hostname=svc.needs_hostname)
    except Exception as error:  # noqa: BLE001
        LOG.error("сертификат не получен: %s", type(error).__name__)
        raise Fail(R_CERT) from None
    check_parent(reporter)
    store = Store(ctx.workspace, ctx.lab, ctx.transport)
    redirect = f"https://{cert.host}{CALLBACK_PATH}"
    try:
        meta = direct_oauth.discover(svc, ctx.transport)
        reg = direct_oauth.register(svc, meta, redirect, store, ctx.transport)
        flow = direct_oauth.new_flow(svc, meta, redirect)
        url = direct_oauth.authorize_url(svc, meta, reg, flow)
    except (direct_oauth.OAuthError, NetError) as error:
        LOG.error("подготовка входа не удалась: %s", type(error).__name__)
        raise Fail(R_SERVICE) from None
    if not url_allowed(url, svc.hosts):
        raise Fail(R_SERVICE)
    check_parent(reporter)
    holder["url"] = url
    return listener, cert, meta, reg, flow


def check_parent(reporter: Reporter) -> None:
    """Родитель ушёл, пока готовились: дальше ждать некому."""
    if reporter.gone():
        raise Fail(R_ERROR)


def run_child(ctx: Ctx, deps: Deps, key: str, chat_id: str, ready_fd: int) -> int:
    """Тело ``watch-direct``: один владелец порта от подготовки до итога."""
    reporter = Reporter(ready_fd)
    entry = entry_by_key(key, ctx)
    if entry is None and ctx.workspace is not None:
        app = app_by_key(key, ctx)
        if app is not None:
            return run_child_app(ctx, deps, app, chat_id, reporter)
    if ctx.workspace is None or entry is None:
        reporter.send({"ok": False, "reason": R_ERROR})
        return 1
    svc = direct_oauth.load_direct(entry)
    paths = cs.StatePaths.of(ctx.workspace, SLUG_PREFIX + key)
    handle = cs.acquire_lock(paths.lock, ctx.clock)
    if handle is None:
        reporter.send({"ok": False, "reason": R_BUSY})
        return 0
    # Состояние убитого предшественника: его ссылка мертва, а pid мог достаться другому процессу.
    with cs.state_guard(paths):
        paths.state.unlink(missing_ok=True)
    holder: dict[str, Any] = {}
    outcome = Outcome()
    try:
        deps.arm_deadline(ctx.ready_wait_s + ALARM_MARGIN_S)  # на подготовку
        try:
            listener, cert, meta, reg, flow = prepare(ctx, deps, svc, reporter, holder)
        except Fail as failure:
            reporter.send({"ok": False, "reason": failure.reason})
            return 0
        started = time.time()
        with cs.state_guard(paths):
            cs.write_state(paths.state, {"url": holder["url"], "chats": [chat_id],
                                         "started": started, "pid": os.getpid(),
                                         "path": "direct"})
        if not reporter.send({"ok": True, "url": holder["url"], "started": started}):
            return 0  # родителя нет: ссылку никто не получит
        deps.disarm()
        deps.arm_deadline(WAIT_LIMIT_S + ALARM_MARGIN_S)  # аварийный предел ожидания
        store = Store(ctx.workspace, ctx.lab, ctx.transport)
        handler = make_handler(ctx, svc, meta, reg, flow, store, outcome)
        status = deps.serve_once(listener, cert, CALLBACK_PATH, handler,
                                 time.monotonic() + WAIT_LIMIT_S)
        if not outcome.value:
            outcome.value = cs.OUTCOME_TIMEOUT if status == "timeout" else cs.OUTCOME_ERROR
        if outcome.value == cs.OUTCOME_TIMEOUT:
            forget_registration_quietly(svc, meta, reg, store)
        close_quietly(holder.get("listener"))  # порт закрыт ДО доставки итога
        deps.disarm()
        LOG.info("итог ожидания: %s", outcome.value)
        deliver(ctx, deps, paths, entry, svc, outcome.value, chat_id)
    finally:
        close_quietly(holder.get("listener"))
        reporter.close()
        paths.state.unlink(missing_ok=True)
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()
    return 0


def app_page_route(ctx: Ctx, app: Any, redirect: str, flow: direct_oauth.Flow) -> Any:
    """Одноразовая страница ввода id и секрета: путь ``/connect/app/<токен>``."""
    import direct_page
    apps, app_store = ctx.apps_module(), ctx.app_store()
    path = APP_FORM_PREFIX + rnd.token_urlsafe(APP_TOKEN_BYTES)

    def page(error: bool) -> bytes:
        return bytes(apps.form_page(app, redirect, error))

    def submit(fields: dict[str, list[str]]) -> str | None:
        try:
            checked = apps.check_form(app, fields)
            if checked is None:
                return None
            client_id, secret = checked
            app_store.save_creds(app.key, client_id, secret)
            url = str(apps.authorize_url(app, client_id, redirect, flow.state))
        except Exception as error:  # noqa: BLE001 - секрет в текст ошибки не попадает
            LOG.error("ввод приложения не принят: %s", type(error).__name__)
            return None
        return url if url_allowed(url, tuple(app.hosts)) else None

    # Домены страницы «Разрешить» нужны в form-action, иначе Chrome оборвёт переход 303.
    return direct_page.FormRoute(path=path, page=page, submit=submit,
                                 redirect_hosts=tuple(app.hosts))


def prepare_app(ctx: Ctx, deps: Deps, app: Any, rec: Any, reporter: Reporter,
                holder: dict[str, Any]) -> tuple[Any, Any, direct_oauth.Flow, Any]:
    """Порт, сертификат на запомненный хост, ссылка (или страница ввода). Fail(код).

    Returns:
        (listener, certificate, flow, FormRoute или None); ссылка - в ``holder["url"]``.
    """
    try:
        listener = deps.open_port()
    except Exception as error:  # noqa: BLE001
        raise Fail(PORT_REASONS.get(type(error).__name__, R_ERROR)) from None
    holder["listener"] = listener
    check_parent(reporter)
    host = (urlsplit(rec.redirect_uri).hostname or "").lower()
    try:
        ipaddress.ip_address(host)
        by_name = False
    except ValueError:
        by_name = True
    try:
        cert = deps.ensure_certificate(listener, ctx.lab / TLS_SUBDIR, require_hostname=by_name)
    except Exception as error:  # noqa: BLE001
        LOG.error("сертификат не получен: %s", type(error).__name__)
        raise Fail(R_CERT) from None
    if str(cert.host).lower() != host:
        raise Fail(R_HOST_CHANGED)
    check_parent(reporter)
    flow = direct_oauth.Flow(key=app.key, issuer=str(app.authorize_url),
                             redirect_uri=rec.redirect_uri,
                             state=rnd.token_urlsafe(APP_STATE_BYTES), verifier="",
                             iss_required=False)
    apps, form = ctx.apps_module(), None
    try:
        if rec.ready:
            url = str(apps.authorize_url(app, rec.client_id, rec.redirect_uri, flow.state))
            if not url_allowed(url, tuple(app.hosts)):
                raise Fail(R_SERVICE)
        else:
            form = app_page_route(ctx, app, rec.redirect_uri, flow)
            url = f"https://{cert.host}{form.path}"
    except Fail:
        raise
    except Exception as error:  # noqa: BLE001
        LOG.error("подготовка входа не удалась: %s", type(error).__name__)
        raise Fail(R_SERVICE) from None
    check_parent(reporter)
    holder["url"] = url
    return listener, cert, flow, form


def make_app_handler(ctx: Ctx, app: Any, redirect: str, flow: direct_oauth.Flow, store: Store,
                     outcome: Outcome) -> Callable[[dict[str, list[str]]], tuple[bool, bool]]:
    """Обработчик возврата: проверка state, обмен кода, проверка ключа, сохранение."""
    apps, app_store = ctx.apps_module(), ctx.app_store()

    def handler(params: dict[str, list[str]]) -> tuple[bool, bool]:
        try:
            return decide(params)
        except Exception as error:  # noqa: BLE001
            LOG.error("обработчик возврата упал: %s", type(error).__name__)
            outcome.value = cs.OUTCOME_ERROR
            return True, False

    def decide(params: dict[str, list[str]]) -> tuple[bool, bool]:
        try:
            code = direct_oauth.check_callback(params, flow)
        except direct_oauth.Declined:
            outcome.value = cs.OUTCOME_DECLINED
            return True, False
        except direct_oauth.CallbackRejected:
            if not flow.used:
                return False, False  # чужой state: ждём дальше
            outcome.value = cs.OUTCOME_ERROR
            return True, False
        rec = app_store.get(app.key)
        if rec is None or not rec.ready:
            outcome.value = cs.OUTCOME_ERROR
            return True, False
        try:
            conn = apps.exchange(app, rec, redirect, code, ctx.transport)
        except direct_oauth.TokenRejected as error:
            LOG.error("обмен кода отвергнут: %s", type(error).__name__)
            reset_app_creds(app_store, app.key, redirect)  # неверный секрет: ввод заново
            outcome.value = cs.OUTCOME_ERROR
            return True, False
        except Exception as error:  # noqa: BLE001
            LOG.error("обмен кода не удался: %s", type(error).__name__)
            outcome.value = cs.OUTCOME_ERROR
            return True, False
        outcome.value = complete_login(ctx, store, conn)
        return True, outcome.value == cs.OUTCOME_CONNECTED

    return handler


def reset_app_creds(app_store: Any, key: str, redirect: str) -> None:
    """Сервис отверг id или секрет: забываем их, адрес возврата остаётся тем же."""
    try:
        app_store.forget(key)
        app_store.begin(key, redirect)
    except Exception as error:  # noqa: BLE001
        LOG.warning("приложение не сброшено: %s", type(error).__name__)


def run_child_app(ctx: Ctx, deps: Deps, app: Any, chat_id: str, reporter: Reporter) -> int:
    """Тело ``watch-direct`` для сервиса «через своё приложение».

    Тот же порядок, что у прямого пути: блокировка, порт, сертификат, ссылка, ожидание, итог.
    Отличия: страница ввода id и секрета до ссылки «Разрешить» и обмен кода с секретом.
    """
    assert ctx.workspace is not None
    app_store = ctx.app_store()
    rec = app_store.get(app.key) if app_store is not None else None
    if rec is None or not rec.redirect_uri:
        reporter.send({"ok": False, "reason": R_ERROR})
        return 1
    paths = cs.StatePaths.of(ctx.workspace, SLUG_PREFIX + app.key)
    handle = cs.acquire_lock(paths.lock, ctx.clock)
    if handle is None:
        reporter.send({"ok": False, "reason": R_BUSY})
        return 0
    with cs.state_guard(paths):
        paths.state.unlink(missing_ok=True)
    holder: dict[str, Any] = {}
    outcome = Outcome()
    try:
        deps.arm_deadline(ctx.ready_wait_s + ALARM_MARGIN_S)
        try:
            listener, cert, flow, form = prepare_app(ctx, deps, app, rec, reporter, holder)
        except Fail as failure:
            reporter.send({"ok": False, "reason": failure.reason})
            return 0
        started = time.time()
        with cs.state_guard(paths):
            cs.write_state(paths.state, {"url": holder["url"], "chats": [chat_id],
                                         "started": started, "pid": os.getpid(),
                                         "path": PATH_APP})
        if not reporter.send({"ok": True, "url": holder["url"], "started": started}):
            return 0
        deps.disarm()
        deps.arm_deadline(WAIT_LIMIT_S + ALARM_MARGIN_S)
        store = Store(ctx.workspace, ctx.lab, ctx.transport, apps=ctx.apps)
        handler = make_app_handler(ctx, app, rec.redirect_uri, flow, store, outcome)
        # Страница ввода передаётся только когда id и секрета ещё нет.
        extra = {"form": form} if form is not None else {}
        status = deps.serve_once(listener, cert, CALLBACK_PATH, handler,
                                 time.monotonic() + WAIT_LIMIT_S, **extra)
        if not outcome.value:
            outcome.value = cs.OUTCOME_TIMEOUT if status == "timeout" else cs.OUTCOME_ERROR
        close_quietly(holder.get("listener"))
        deps.disarm()
        LOG.info("итог ожидания: %s", outcome.value)
        deliver(ctx, deps, paths, {"name": app.name}, app, outcome.value, chat_id, app=True)
    finally:
        close_quietly(holder.get("listener"))
        reporter.close()
        paths.state.unlink(missing_ok=True)
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()
    return 0


def close_quietly(listener: Any) -> None:
    """Закрывает слушающий сокет (повторно безопасно)."""
    if listener is not None:
        try:
            listener.close()
        except OSError:
            pass


def deliver(ctx: Ctx, deps: Deps, paths: cs.StatePaths, entry: dict[str, Any],
            svc: Any, outcome: str, chat_id: str, app: bool = False) -> None:
    """Итог во все чаты, что просили ссылку (у приложения запасной путь - не claude.ai/ChatGPT)."""
    fallback = "" if app else cs.DIRECT_FALLBACK_NAMES.get(deps.harness, "")
    ref: dict[str, Any] = {"direct": True, "key": svc.key, "fallback": fallback}
    if app:
        ref["app"] = True
    service = cs.Service(svc.key, str(entry["name"]), "", "", ref=ref)
    try:
        delivery = build_direct_delivery(ctx, deps)
        cs.deliver_everywhere(delivery, paths, outcome, service, chat_id, 0, ctx.clock)
    except Exception as error:  # noqa: BLE001
        LOG.error("итог не доставлен: %s", type(error).__name__)


def run_child_process(args: Any) -> int:
    """Точка входа ``watch-direct`` в боевом процессе."""
    ctx = Ctx.from_env()
    deps = real_deps()
    deps.harness = cs.harness_name()
    return run_child(ctx, deps, args.key, args.chat_id, args.ready_fd)


# --- direct-status, disconnect, share ------------------------------------------------------
def check_right(ctx: Ctx) -> str:
    """ok | missing | unknown: ``sudo -k -n <помощник> check`` не дольше RIGHT_CHECK_S.

    -k: пароль, введённый минуту назад, не считается правом. Под root sudo проходит всегда,
    поэтому проверка там ничего не говорит о пользователе агентов: ``unknown``.
    """
    if not ctx.helper.exists():
        return "missing"
    if ctx.euid() == 0:
        return "unknown"
    try:
        proc = ctx.right_runner(["sudo", "-k", "-n", str(ctx.helper), "check"],
                                stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=RIGHT_CHECK_S, check=False)
    except subprocess.TimeoutExpired:
        return "unknown"
    except OSError:
        return "missing"
    return "ok" if proc.returncode == 0 else "missing"


def direct_status(ctx: Ctx) -> dict[str, Any]:
    """Состояние для doctor: без сети и без обращения к харнесу."""
    store = ctx.store()
    names = {e["direct"]["key"]: str(e["name"]) for e in ctx.entries()}
    app_names = {str(a.key): str(a.name) for a in ctx.app_services()}
    items = []
    for conn in (store.list() if store is not None else []):
        item = {"key": conn.key, "name": names.get(conn.key, app_names.get(conn.key, conn.key)),
                "state": conn.state, "shared": conn.shared}
        if conn.kind != "mcp":
            item["kind"] = conn.kind  # у обычных подключений поле не пишется: вывод как прежде
        items.append(item)
    return {"enabled": not switched_off(ctx), "right": check_right(ctx),
            "bridge": ctx.env.get(ENV_BRIDGE) == "1", "connections": items,
            "apps": app_status(ctx)}


def app_status(ctx: Ctx) -> list[dict[str, Any]]:
    """Сохранённые приложения людей: ключ и готовность, без id и секрета."""
    found: list[dict[str, Any]] = []
    try:
        app_store = ctx.app_store()
        for app in ctx.app_services() if app_store is not None else []:
            rec = app_store.get(app.key)
            if rec is not None:
                found.append({"key": str(app.key), "ready": bool(rec.ready)})
    except Exception as error:  # noqa: BLE001 - состояние для doctor не должно падать
        LOG.warning("приложения не прочитаны: %s", type(error).__name__)
    return found


def harness_or_empty() -> str:
    """Харнес без ошибок (нужен только для подсказок)."""
    try:
        return cs.harness_name()
    except cs.BackendError:
        return ""


def own_conn_plan(args: Any, ctx: Ctx, *,
                  honor_switch: bool = True) -> tuple[Plan, Store | None]:
    """План для disconnect/share: сервис из каталога прямых, есть папка.

    Выключатель мешает только новым действиям (share). Отключить уже выданный ключ можно
    всегда: ``honor_switch=False`` у disconnect.
    """
    plan = make_plan(args.name, None, False, False, ctx)
    ok = bool(plan.key) and ctx.workspace is not None
    if honor_switch and switched_off(ctx):
        ok = False
    return plan, (ctx.store() if ok else None)


def disconnect(args: Any, ctx: Ctx) -> dict[str, Any]:
    """Отключает только прямое подключение: отзыв, затем удаление (и при сбое отзыва)."""
    plan, store = own_conn_plan(args, ctx, honor_switch=False)
    found = store.get(plan.key) if store is not None else None
    forget = bool(getattr(args, "app", False)) and plan.app is not None
    if store is None or found is None:
        if forget and store is not None:
            return forget_app_only(plan, ctx)
        return {"status": "not_direct", "note": NOT_DIRECT_NOTE}
    if found.kind == KIND_APP:
        return disconnect_app(plan, store, ctx, forget)
    removed = store.remove(plan.key, lambda c: direct_oauth.revoke(c, ctx.transport))
    if removed is None:
        return {"status": "not_direct", "note": NOT_DIRECT_NOTE}
    conn, revoked = removed
    out: dict[str, Any] = {
        "status": "disconnected", "service": service_of(plan).public(), "revoked": revoked,
        "scope": "shared" if conn.shared else "own",
        "still_shared": store.has_shared(plan.key),
        "affects": cs.lab_agents(ctx.agent_id) if conn.shared else []}
    if not revoked:
        out["note"] = UNREVOKED_NOTE
    return out


def forget_app_quietly(plan: Plan, ctx: Ctx) -> bool:
    """Удаляет сохранённое приложение человека (id и секрет); False - нечего или сбой."""
    try:
        app_store = ctx.app_store()
        return bool(app_store.forget(plan.key)) if app_store is not None else False
    except Exception as error:  # noqa: BLE001
        LOG.warning("приложение не забыто: %s", type(error).__name__)
        return False


def forget_app_only(plan: Plan, ctx: Ctx) -> dict[str, Any]:
    """``disconnect --app`` без подключения: забываем только приложение."""
    if not forget_app_quietly(plan, ctx):
        return {"status": "not_direct", "note": NOT_DIRECT_NOTE}
    return {"status": "app_forgotten", "service": service_of(plan).public()}


def disconnect_app(plan: Plan, store: Store, ctx: Ctx, forget: bool) -> dict[str, Any]:
    """Отключение через своё приложение: файл ключа удалён, у сервиса отзыва нет."""
    removed = store.remove(plan.key, None)
    if removed is None:
        return {"status": "not_direct", "note": NOT_DIRECT_NOTE}
    conn, _ = removed
    note = APP_DISCONNECT_NOTES.get(conn.flavor, APP_DISCONNECT_DEFAULT_NOTE)
    out: dict[str, Any] = {
        "status": "disconnected", "service": service_of(plan).public(), "revoked": False,
        "scope": "own", "still_shared": store.has_shared(plan.key), "affects": [],
        "note": note}
    if forget:
        out["app_forgotten"] = forget_app_quietly(plan, ctx)
    return out


def revoke_previous(previous: Connection, ctx: Ctx) -> bool:
    """Отзыв ключа замещённого общего подключения; сбой - False (файл уже заменён)."""
    try:
        return bool(direct_oauth.revoke(previous, ctx.transport))
    except Exception as error:  # noqa: BLE001
        LOG.warning("отзыв прежнего общего ключа не удался: %s", type(error).__name__)
        return False


def share(args: Any, ctx: Ctx) -> dict[str, Any]:
    """Переносит своё прямое подключение в общую папку (только по просьбе человека)."""
    plan, store = own_conn_plan(args, ctx)
    conn = store.get(plan.key) if store is not None else None
    if store is None or conn is None:
        return {"status": "not_direct", "note": NOT_DIRECT_NOTE}
    if conn.kind == KIND_APP:
        return {"status": "not_direct", "note": APP_NO_SHARE_NOTE}
    others = cs.lab_agents(ctx.agent_id)
    if conn.shared:
        return {"status": "already_shared", "service": service_of(plan).public(),
                "other_agents": others}
    replace = bool(getattr(args, "replace", False))
    try:
        previous = store.share(plan.key, replace=replace)
    except SharedExists:
        return {"status": "shared_exists", "service": service_of(plan).public(),
                "other_agents": others, "note": SHARED_EXISTS_NOTE}
    out: dict[str, Any] = {"status": "shared", "service": service_of(plan).public(),
                           "other_agents": others}
    if previous is not None:
        # Прежний общий ключ больше никому не нужен: отзываем его у сервиса.
        out["revoked_previous"] = revoke_previous(previous, ctx)
    if harness_or_empty() == "codex":
        out["note"] = SHARE_CODEX_NOTE
    return out


def run_command(args: Any, ctx: Ctx | None = None) -> dict[str, Any]:
    """direct-status | disconnect | share."""
    ctx = ctx or Ctx.from_env()
    if args.command == "direct-status":
        return direct_status(ctx)
    if args.command == "disconnect":
        return disconnect(args, ctx)
    return share(args, ctx)
