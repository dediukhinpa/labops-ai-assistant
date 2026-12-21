#!/usr/bin/env python3
"""Запасные способы подключения: каталог, проверка текстов, сборка ответа, заметка владельцу.

Только стандартная библиотека. Модуль не импортирует ``connect_service`` (иначе цикл), поэтому
``normalize`` написана здесь заново так же, как там. Данные лежат в ``fallbacks.json`` рядом.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

LOG = logging.getLogger("connect_fallbacks")

DATA_FILE = "fallbacks.json"
ASK_OWNER_ID, SIMILAR_ID = "ask_owner", "similar_service"
ACCESS_VALUES = frozenset({"read", "read_write"})
ID_RE = re.compile(r"[a-z_]{1,40}\Z")
MAX_TEXT, MAX_STEPS = 400, 6
MAX_OPTIONS = 5
MAX_NAME = 80
DIR_MODE, FILE_MODE = 0o700, 0o600
NOTE_DEDUP_S = 24 * 3600.0
NOTE_REL = Path("state") / "connect-service" / "wanted.jsonl"
ALLOWED_DOMAINS = frozenset({"calendar.google.com", "icloud.com"})
FORBIDDEN_WORDS = (
    "URL", "MCP", "OAuth", "CalDAV", "ICS", "iCal", "webcal", "API", "JSON",
    "токен", "token", "пароль", "password", "ключ доступа",
)
_FORBIDDEN_RE = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(w) for w in FORBIDDEN_WORDS) + r")(?!\w)", re.IGNORECASE
)
_QUOTED_RE = re.compile(r"«[^»]*»")
# Любое имя вида «слово.зона» (зона из букв, от двух): чужой домен в любой зоне отвергается.
_DOMAIN_RE = re.compile(
    r"(?<![\w.-])((?:[\w-]+\.)+[a-z]{2,})(?![\w-])", re.IGNORECASE
)
_HTTP_RE = re.compile(r"https?://([^\s/«»]*)", re.IGNORECASE)
# Ссылка на официальную документацию, найденную агентом (способ own_app_api): только https.
MAX_SOURCE = 300
# Без строки запроса и фрагмента (там бывают ключи), только видимые ASCII-символы пути.
_SOURCE_RE = re.compile(r"https://[A-Za-z0-9.-]+(?:/[A-Za-z0-9._~%/+-]*)?\Z")
# Предел файла просьб: дальше не дописываем (разных имён может быть много).
MAX_NOTES_BYTES = 256 * 1024
# Управляющие и невидимые символы (в том числе нулевой ширины и смены направления текста).
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2028\u2029"
                         r"\u2060-\u2064\u2066-\u2069\ufeff]")

# Встроенный способ «передать владельцу»: работает, даже если файл данных пропал.
OWNER_WAY_RAW: dict[str, Any] = {
    "id": ASK_OWNER_ID,
    "title": "Передать просьбу владельцу помощника",
    "via": None,
    "access": "read_write",
    "delay": "Зависит от владельца помощника: это не мгновенно.",
    "limits": "Это не сразу: способ подключения добавит владелец помощника, просьба не потеряется.",
    "steps": ["Ничего делать не нужно: я записываю вашу просьбу для владельца помощника."],
    "if_stuck": "",
    "done": "Владелец помощника увидит просьбу и добавит способ подключения, когда он появится.",
}


def normalize(text: str) -> str:
    """Сравнимая форма имени: без регистра, пробелов, знаков, «™» и «®»."""
    text = unicodedata.normalize("NFKC", text.replace("™", "").replace("®", ""))
    return re.sub(r"[\W_]+", "", text.casefold())


@dataclass(frozen=True)
class Way:
    """Один способ подключения сервиса."""

    id: str
    title: str
    via: str | None
    access: str
    delay: str
    limits: str
    steps: tuple[str, ...]
    if_stuck: str
    done: str

    def to_json(self, via_connected: bool | None) -> dict[str, Any]:
        """Словарь для ответа команды; ``via_connected`` — подключён ли посредник."""
        return {
            "id": self.id, "title": self.title, "via": self.via,
            "via_connected": via_connected, "access": self.access, "delay": self.delay,
            "limits": self.limits, "steps": list(self.steps), "if_stuck": self.if_stuck,
            "done": self.done,
        }


@dataclass(frozen=True)
class Entry:
    """Запись каталога: сервис, его псевдонимы и способы."""

    name: str
    aliases: tuple[str, ...]
    ways: tuple[Way, ...]
    app_only: bool
    # Имена, под которыми этот же сервис может быть у харнеса (codex: плагин ChatGPT
    # «iCloud Calendar»): их пробуют ДО запасных способов, чтобы не увести от работающего пути.
    try_names: tuple[str, ...] = ()


@dataclass
class Catalog:
    """Каталог записей и общие способы."""

    entries: list[Entry]
    generic: list[Way]

    def match(self, query: str) -> Entry | None:
        """Запись, у которой имя или псевдоним совпал с запросом после normalize."""
        key = normalize(query or "")
        if not key:
            return None
        for entry in self.entries:
            if key in {normalize(n) for n in (entry.name, *entry.aliases)}:
                return entry
        return None


def _text_ok(value: object, low: int, high: int) -> bool:
    """Строка нужной длины без управляющих символов."""
    return (
        isinstance(value, str) and low <= len(value) <= high and not _CONTROL_RE.search(value)
    )


def _words_and_domains_ok(text: str) -> bool:
    """Нет запрещённых слов вне «…» и чужих доменов."""
    if _FORBIDDEN_RE.search(_QUOTED_RE.sub(" ", text)):
        return False
    hosts = [m.group(1).lower() for m in _HTTP_RE.finditer(text)]
    hosts += [m.group(1).lower() for m in _DOMAIN_RE.finditer(text)]
    return all(h in ALLOWED_DOMAINS for h in hosts)


def validate_way(raw: object) -> Way | None:
    """Проверяет способ из файла (F3, F8); негодный даёт None."""
    if not isinstance(raw, dict):
        return None
    if "via" not in raw:
        return None
    way_id, access, via = raw.get("id"), raw.get("access"), raw.get("via")
    steps = raw.get("steps")
    if not (isinstance(way_id, str) and ID_RE.match(way_id)) or access not in ACCESS_VALUES:
        return None
    if via is not None and not _text_ok(via, 1, MAX_TEXT):
        return None
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        return None
    required = {k: raw.get(k) for k in ("title", "delay", "limits", "done")}
    if not all(_text_ok(v, 1, MAX_TEXT) for v in required.values()):
        return None
    if not all(_text_ok(s, 1, MAX_TEXT) for s in steps) or not _text_ok(
        raw.get("if_stuck"), 0, MAX_TEXT
    ):
        return None
    texts = [*required.values(), *steps, raw["if_stuck"]]
    if via:
        texts.append(via)
    if not all(_words_and_domains_ok(t) for t in texts):
        return None
    return Way(
        id=way_id, title=required["title"], via=via, access=access, delay=required["delay"],
        limits=required["limits"], steps=tuple(steps), if_stuck=raw["if_stuck"],
        done=required["done"],
    )


OWNER_WAY = validate_way(OWNER_WAY_RAW)
assert OWNER_WAY is not None


def _valid_ways(raw: object, where: str) -> list[Way]:
    """Годные способы из списка; негодные отбрасываются (в журнал без текста)."""
    out: list[Way] = []
    for i, item in enumerate(raw if isinstance(raw, list) else []):
        way = validate_way(item)
        if way is None:
            LOG.warning("fallbacks: способ %s[%d] отброшен как негодный", where, i)
        else:
            out.append(way)
    return out


def _entry(raw: object) -> Entry | None:
    """Запись каталога или None, если она негодна."""
    if not isinstance(raw, dict) or not _text_ok(raw.get("name"), 1, MAX_TEXT):
        return None
    aliases = raw.get("aliases", [])
    if not isinstance(aliases, list):
        aliases = []
    ways = _valid_ways(raw.get("ways"), str(raw["name"]))
    app_only = raw.get("app_only") is True
    if not ways and not app_only:
        return None
    try_names = raw.get("try_names", [])
    if not isinstance(try_names, list):
        try_names = []
    return Entry(
        name=raw["name"], aliases=tuple(a for a in aliases if isinstance(a, str)),
        ways=tuple(ways), app_only=app_only,
        try_names=tuple(t for t in try_names[:MAX_OPTIONS] if _text_ok(t, 1, MAX_NAME)),
    )


def load(path: Path | None = None) -> Catalog:
    """Читает каталог; при любой беде отдаёт только способ «передать владельцу»."""
    path = path or Path(__file__).with_name(DATA_FILE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("корень не объект")
    except (OSError, ValueError):
        LOG.warning("fallbacks: файл данных не прочитан")
        return Catalog([], [OWNER_WAY])
    entries = [e for e in map(_entry, data.get("services") or []) if e is not None]
    generic = _valid_ways(data.get("generic"), "generic")
    if not any(w.id == ASK_OWNER_ID for w in generic):
        generic.append(OWNER_WAY)
    return Catalog(entries, generic)


def build(
    entry: Entry | None, harness: str,
    via_check: Callable[[str], bool | None], similar: list[str],
    catalog: Catalog | None = None,
) -> dict[str, Any]:
    """Собирает ответ ``ways``: способы записи или общие, с отметкой о посреднике.

    Args:
        entry: запись каталога или None (сервиса в каталоге нет).
        harness: харнес (зарезервировано: способы пока одинаковы для всех сред).
        via_check: имя посредника -> подключён ли он (None - неизвестно).
        similar: имена похожих подключаемых сервисов.
        catalog: каталог, из которого брать общие способы; None - файл данных рядом.
    """
    del harness
    if entry is not None and entry.ways:
        ways = list(entry.ways)
    else:
        generic = catalog.generic if catalog is not None else _generic_for_build()
        ways = [w for w in generic if w.id != ASK_OWNER_ID and (w.id != SIMILAR_ID or similar)]
        ways += [w for w in generic if w.id == ASK_OWNER_ID]
    seen: dict[str, bool | None] = {}

    def check(via: str) -> bool | None:
        if via not in seen:
            try:
                seen[via] = via_check(via)
            except Exception:  # noqa: BLE001 - любой сбой проверки значит «неизвестно»
                seen[via] = None
        return seen[via]

    out: list[dict[str, Any]] = []
    for way in ways:
        item = way.to_json(check(way.via) if way.via else None)
        if way.id == SIMILAR_ID:
            item["options"] = list(similar[:MAX_OPTIONS])
        out.append(item)
    first = out[0] if out else None
    if first is None or not first["via"] or first["via_connected"] is True:
        connect_first: bool | None = False
    else:
        connect_first = None if first["via_connected"] is None else True
    return {
        "service": entry.name if entry else None, "known": entry is not None,
        "ways": out, "connect_first": connect_first,
    }


_GENERIC_CACHE: list[Way] | None = None


def _generic_for_build() -> list[Way]:
    """Общие способы из файла данных (читаются один раз)."""
    global _GENERIC_CACHE
    if _GENERIC_CACHE is None:
        _GENERIC_CACHE = load().generic
    return _GENERIC_CACHE


def _clean_name(name: str) -> str:
    """Имя без управляющих символов, не длиннее MAX_NAME."""
    return _CONTROL_RE.sub(" ", name).strip()[:MAX_NAME]


def _recent_keys(fd: int, since: float) -> set[str]:
    """Нормализованные имена из записей не старше ``since``."""
    os.lseek(fd, 0, os.SEEK_SET)
    with os.fdopen(os.dup(fd), "r", encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
    keys: set[str] = set()
    for line in raw.splitlines():
        try:
            rec = json.loads(line)
            if float(rec["time"]) >= since:
                keys.add(normalize(str(rec["name"])))
        except (ValueError, KeyError, TypeError):
            continue
    return keys


def clean_source(source: str) -> str:
    """Ссылка на документацию: https; строка запроса и фрагмент отбрасываются; иначе пусто."""
    source = (source or "").strip().split("#", 1)[0].split("?", 1)[0]
    if _CONTROL_RE.search(source) or any(c.isspace() for c in source):
        return ""
    # Не-ASCII в пути (например, «/путь») кодируется, а не отбрасывается.
    head, sep, path = source.partition("://")
    host, slash, rest = path.partition("/")
    source = head + sep + host + slash + quote(rest, safe="/%._~+-")
    return source if len(source) <= MAX_SOURCE and _SOURCE_RE.match(source) else ""


def note_owner(
    workspace: Path | None, name: str, harness: str, now: float | None = None,
    source: str = "",
) -> bool:
    """Записывает просьбу владельцу в wanted.jsonl; повтор за 24 часа не дописывается.

    Args:
        workspace: рабочая папка агента (None - записать некуда).
        name: имя сервиса.
        harness: харнес.
        now: время (подмена в тестах).
        source: ссылка на официальную документацию, найденную агентом (необязательно).
    """
    if workspace is None:
        return False
    now = time.time() if now is None else now
    clean = _clean_name(str(name))
    if not clean:
        return False
    try:
        folder = Path(workspace) / NOTE_REL.parent
        # Права уже существующих папок не меняем (state/ общая для других частей агента):
        # новые папки создаются сразу 0700, своя папка навыка приводится к 0700.
        folder.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        if folder.is_symlink() or not folder.is_dir():
            # Папка-ссылка увела бы запись в чужое место (O_NOFOLLOW защищает только файл).
            LOG.warning("fallbacks: папка просьб - символьная ссылка, не пишу")
            return False
        os.chmod(folder, DIR_MODE)
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(folder / NOTE_REL.name, flags, FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if normalize(clean) in _recent_keys(fd, now - NOTE_DEDUP_S):
                return True
            if os.fstat(fd).st_size >= MAX_NOTES_BYTES:
                LOG.warning("fallbacks: файл просьб достиг предела, не пишу")
                return False
            record: dict[str, Any] = {"name": clean, "harness": str(harness)[:MAX_NAME],
                                      "time": now}
            if clean_source(source):
                record["source"] = clean_source(source)
            line = json.dumps(record, ensure_ascii=False) + "\n"
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
            return True
        finally:
            os.close(fd)
    except OSError:
        LOG.warning("fallbacks: не удалось записать просьбу про %s", clean)
        return False
