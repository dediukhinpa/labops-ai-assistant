#!/usr/bin/env python3
"""Заглушка модуля ``direct_apps`` для тестов direct_store / direct_connect / direct_bridge.

Тот же интерфейс, что в контракте (CONTRACT-2.md), но без сети и без файлов: приложения людей
лежат в памяти. Учебные секреты случайные и собираются в ``StubApps.issued``: тесты ищут их во
всех выводах и журналах.
"""

from __future__ import annotations

import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
import connect_service as cs  # noqa: E402
import direct_oauth  # noqa: E402
from direct_http import NetError  # noqa: E402
from direct_store import KIND_APP, Connection  # noqa: E402

APP_HOST = "graph.insta.test"
DAY_S = 86400.0
LONG_LIVED_S = 60 * DAY_S
WEEK_S = 7 * DAY_S
CLIENT_ID_RE = re.compile(r"^[0-9]{5,32}$")
SECRET_RE = re.compile(r"^[A-Za-z0-9]{16,128}$")


class Unauthorized(Exception):
    """Сервис отверг ключ (401 или код 190)."""


@dataclass(frozen=True)
class StubApp:
    """Описание сервиса «через своё приложение» (как AppService)."""

    key: str = "instasvc"
    flavor: str = "meta_instagram"
    name: str = "Insta Test"
    aliases: tuple[str, ...] = ("инста тест",)
    authorize_url: str = f"https://www.{APP_HOST}/oauth/authorize"
    token_url: str = f"https://api.{APP_HOST}/oauth/access_token"
    exchange_url: str = f"https://{APP_HOST}/access_token"
    refresh_url: str = f"https://{APP_HOST}/refresh_access_token"
    api_base: str = f"https://{APP_HOST}"
    hosts: tuple[str, ...] = (f"www.{APP_HOST}", f"api.{APP_HOST}", APP_HOST)
    scopes: tuple[str, ...] = ("basic",)
    id_label: str = "App ID"
    secret_label: str = "App secret"


@dataclass
class StubRecord:
    """Запись приложения; ``repr`` без секрета."""

    key: str
    redirect_uri: str
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    created_at: float = 0.0

    @property
    def ready(self) -> bool:
        """Есть id и секрет."""
        return bool(self.client_id and self.client_secret)

    def __repr__(self) -> str:
        return f"StubRecord(key={self.key!r}, ready={self.ready})"


class StubAppStore:
    """Хранилище приложений в памяти (одно на все рабочие папки теста)."""

    def __init__(self, owner: StubApps) -> None:
        self._owner = owner

    def get(self, key: str) -> StubRecord | None:
        """Запись или None."""
        return self._owner.records.get(key)

    def begin(self, key: str, redirect_uri: str) -> StubRecord:
        """Та же запись при том же адресе, иначе новая без id и секрета."""
        rec = self._owner.records.get(key)
        if rec is not None and rec.redirect_uri == redirect_uri:
            return rec
        rec = StubRecord(key, redirect_uri, created_at=time.time())
        self._owner.records[key] = rec
        return rec

    def save_creds(self, key: str, client_id: str, client_secret: str) -> StubRecord:
        """Сохраняет id и секрет в существующую запись."""
        rec = self._owner.records[key]
        rec.client_id, rec.client_secret = client_id, client_secret
        return rec

    def forget(self, key: str) -> bool:
        """Удаляет запись."""
        return self._owner.records.pop(key, None) is not None


class StubApps:
    """Подмена модуля direct_apps: поля для сценариев теста и счётчики вызовов."""

    Unauthorized = Unauthorized

    def __init__(self, app: StubApp | None = None) -> None:
        self.app = app or StubApp()
        self.records: dict[str, StubRecord] = {}
        self.issued: list[str] = []
        self.lock = threading.Lock()
        self.refresh_calls = 0
        self.refresh_delay = 0.0
        self.refresh_error: Exception | None = None
        self.exchange_error: Exception | None = None
        self.call_script: list[Any] = []     # исключения или результаты по порядку
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.exchanges: list[str] = []
        self.broken = False                  # load_apps падает

    # --- интерфейс контракта --------------------------------------------------------------
    def AppStore(self, workspace: Path) -> StubAppStore:  # noqa: N802 - как класс в модуле
        """Хранилище (рабочая папка не нужна: всё в памяти)."""
        del workspace
        return StubAppStore(self)

    def load_apps(self, path: Path | None = None) -> list[StubApp]:
        """Список сервисов."""
        del path
        if self.broken:
            raise RuntimeError("broken apps.json")
        return [self.app]

    def find_app(self, name: str, apps: list[StubApp]) -> StubApp | None:
        """Поиск по имени и псевдонимам."""
        want = cs.normalize(name)
        for app in apps:
            if want and want in {cs.normalize(n) for n in (app.name, *app.aliases)}:
                return app
        return None

    def person_texts(self, svc: StubApp, redirect_uri: str) -> dict[str, Any]:
        """Тексты для человека с подставленным адресом возврата."""
        return {"limits": "Только чтение профиля.",
                "steps": [f"Создайте приложение, адрес возврата: {redirect_uri}",
                          "Скопируйте идентификатор и секрет приложения на мою страницу."],
                "if_stuck": "Скажите, где застряли.", "done": "Скажите «готово»."}

    def check_form(self, svc: StubApp, fields: dict[str, list[str]]) -> tuple[str, str] | None:
        """Ровно по одному значению, по шаблонам."""
        ids, secs = fields.get("client_id", []), fields.get("client_secret", [])
        if len(ids) != 1 or len(secs) != 1:
            return None
        if not CLIENT_ID_RE.match(ids[0]) or not SECRET_RE.match(secs[0]):
            return None
        return ids[0], secs[0]

    def form_page(self, svc: StubApp, redirect_uri: str, error: bool) -> bytes:
        """Страница ввода."""
        return f"<html>{svc.id_label} {redirect_uri} {'ERR' if error else ''}</html>".encode()

    def authorize_url(self, svc: StubApp, client_id: str, redirect_uri: str, state: str) -> str:
        """Ссылка «Разрешить»."""
        query = urlencode({"client_id": client_id, "redirect_uri": redirect_uri,
                           "response_type": "code", "scope": ",".join(svc.scopes),
                           "state": state})
        return f"{svc.authorize_url}?{query}"

    def new_secret(self, prefix: str) -> str:
        """Случайное учебное значение; запоминается для поиска утечек."""
        value = f"{prefix}{secrets.token_hex(12)}"
        with self.lock:
            self.issued.append(value)
        return value

    def exchange(self, svc: StubApp, rec: StubRecord, redirect_uri: str, code: str,
                 transport: Any = None) -> Connection:
        """Код -> долгий ключ."""
        del transport
        self.exchanges.append(code)
        if self.exchange_error is not None:
            raise self.exchange_error
        now = time.time()
        return Connection(
            key=svc.key, issuer=svc.authorize_url, resource=svc.api_base, address=svc.api_base,
            hosts=list(svc.hosts), token_endpoint=svc.refresh_url, client_id=rec.client_id,
            client_secret=rec.client_secret, redirect_uri=redirect_uri,
            access_token=self.new_secret("tok"), expires_at=now + LONG_LIVED_S,
            created_at=now, kind=KIND_APP, flavor=svc.flavor)

    def needs_refresh(self, conn: Connection, now: float) -> bool:
        """Остаток < 7 суток и возраст >= 24 часа."""
        if conn.expires_at is None:
            return False
        return conn.expires_at - now < WEEK_S and now - conn.created_at >= DAY_S

    def refresh(self, conn: Connection, transport: Any = None) -> Connection:
        """Продление ключа (счётчик вызовов)."""
        del transport
        with self.lock:
            self.refresh_calls += 1
        if self.refresh_delay:
            time.sleep(self.refresh_delay)
        if self.refresh_error is not None:
            raise self.refresh_error
        now = time.time()
        return replace(conn, access_token=self.new_secret("tok"), expires_at=now + LONG_LIVED_S,
                       created_at=now)

    def tools(self, flavor: str) -> list[dict[str, Any]]:
        """Инструменты из кода."""
        del flavor
        schema = {"type": "object", "properties": {}}
        return [{"name": "profile", "description": "Profile", "inputSchema": schema},
                {"name": "recent_media", "description": "Recent media",
                 "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer"}}}}]

    def call(self, conn: Connection, tool: str, args: dict[str, Any],
             transport: Any = None) -> dict[str, Any]:
        """Вызов инструмента: по сценарию ``call_script`` или обычный ответ."""
        del transport
        self.calls.append((tool, dict(args), conn.access_token))
        if self.call_script:
            item = self.call_script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return {"content": [{"type": "text", "text": '{"username": "demo"}'}]}


def net_error() -> NetError:
    """Сбой сети для сценариев."""
    return NetError("net")


def rejected() -> direct_oauth.TokenRejected:
    """Отказ сервиса."""
    return direct_oauth.TokenRejected("rejected")
