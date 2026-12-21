#!/usr/bin/env python3
"""Хранилище прямых подключений: ключи доступа, обновление под блокировкой (R6, R7).

Раскладка:

* свои подключения агента:  ``<workspace>/secrets/connect-direct/<key>.json``;
* общие (после ``share``):  ``<lab>/shared/secrets/connect-direct/<key>.json``;
* регистрации клиентов:     ``<lab>/shared/secrets/connect-direct/clients/<key>.json``;
* кэш инструментов (без секретов): ``<папка>/tools/<key>.json``;
* блокировки: ``<папка>/locks/<key>.lock``.

Папки 0700, файлы создаются сразу с 0600, запись атомарная (временный файл, fsync файла,
rename, fsync папки). Свой ключ важнее общего с тем же именем.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets as rnd
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from direct_http import NetError, Transport

LOG = logging.getLogger("direct_store")

DIR_MODE = 0o700
FILE_MODE = 0o600
SUBDIR = Path("secrets") / "connect-direct"
CLIENTS_DIR, TOOLS_DIR, LOCKS_DIR = "clients", "tools", "locks"
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}\Z")
# Запас до истечения: токен, у которого осталось меньше, считается просроченным.
EXPIRY_MARGIN_S = 60.0
LOCK_WAIT_S = 90.0
LOCK_POLL_S = 0.05
STATE_ACTIVE, STATE_EXPIRED = "active", "expired"
HIDDEN = "[скрыто]"
CLIENT_LOCK = ".client"      # отдельная блокировка файла регистраций
# Место под новый файл ключа резервируется ДО запроса обновления (И8): старый файл x4, не
# меньше 16 КиБ. Хватает с запасом даже для ответа сервиса с очень длинными ключами.
RESERVE_FACTOR, RESERVE_MIN_BYTES = 4, 16 * 1024
# Секрет клиента, истекающий раньше, чем через сутки, считается негодным (И3).
SECRET_EXPIRY_MARGIN_S = 86400.0
# Вид подключения: обычное (MCP-сервер сервиса) и через собственное приложение человека.
KIND_MCP, KIND_APP = "mcp", "app"
KINDS = (KIND_MCP, KIND_APP)


class StoreError(Exception):
    """Базовая ошибка хранилища (текст без секретов)."""


class Expired(StoreError):
    """Подключение больше не действует: нужна новая ссылка от человека."""


class NotConnected(StoreError):
    """Такого подключения нет."""


class SharedExists(StoreError):
    """Общее подключение с таким именем уже есть: заменять только с согласия человека."""


@dataclass
class Connection:
    """Прямое подключение к сервису. Секретные поля не попадают в ``repr``."""

    key: str
    issuer: str
    resource: str
    hosts: list[str]
    token_endpoint: str
    client_id: str
    access_token: str
    address: str = ""  # адрес MCP; пусто - совпадает с ресурсом
    redirect_uri: str = ""
    revocation_endpoint: str | None = None
    client_secret: str | None = None
    auth_method: str = "none"
    refresh_token: str | None = None
    expires_at: float | None = None
    scope: str = ""
    state: str = STATE_ACTIVE
    expired_notified: bool = False
    created_at: float = field(default_factory=time.time)
    # Вид и разновидность: у старых файлов их нет - читаются как "mcp" без разновидности.
    kind: str = KIND_MCP
    flavor: str = ""
    shared: bool = False  # где лежит; в файл не пишется

    @property
    def endpoint(self) -> str:
        """Куда ходить за инструментами (у Airtable отличается от ресурса OAuth)."""
        return self.address or self.resource

    def __repr__(self) -> str:
        """Только безопасные поля."""
        return f"Connection(key={self.key!r}, state={self.state!r}, shared={self.shared})"

    __str__ = __repr__

    def to_dict(self) -> dict[str, Any]:
        """Словарь для файла (без ``shared``)."""
        data = asdict(self)
        data.pop("shared")
        # Обычное подключение пишется побайтно как раньше: без новых полей.
        if self.kind == KIND_MCP and not self.flavor:
            data.pop("kind")
            data.pop("flavor")
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any], shared: bool = False) -> Connection:
        """Читает запись из файла; лишние поля игнорируются, обязательные проверяются."""
        names = {f.name for f in fields(cls)} - {"shared"}
        clean = {k: v for k, v in data.items() if k in names}
        conn = cls(**clean)
        if not KEY_RE.match(str(conn.key)) or not isinstance(conn.hosts, list):
            raise ValueError("bad record")
        if conn.kind not in KINDS or not isinstance(conn.flavor, str):
            raise ValueError("bad record")
        conn.shared = shared
        return conn


def check_key(key: str) -> str:
    """Проверяет имя подключения по регулярному выражению."""
    if not isinstance(key, str) or not KEY_RE.match(key):
        raise StoreError("недопустимое имя подключения")
    return key


def ensure_dir(path: Path) -> None:
    """Создаёт папку (и недостающих родителей) с правами 0700; конечной - всегда 0700."""
    missing: list[Path] = []
    cur = path
    while not cur.exists():
        missing.append(cur)
        cur = cur.parent
    for item in reversed(missing):
        try:
            os.mkdir(item, DIR_MODE)
        except FileExistsError:
            pass
        os.chmod(item, DIR_MODE)
    os.chmod(path, DIR_MODE)


def _fsync_dir(path: Path) -> None:
    """fsync папки (запись о переименовании должна дойти до диска)."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Reserved:
    """Заранее занятое место под будущий файл: временный файл рядом с целевым (И8)."""

    def __init__(self, fd: int, tmp: Path) -> None:
        self.fd, self.tmp = fd, tmp

    def release(self) -> None:
        """Отказ от резерва: закрыть и удалить временный файл."""
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            os.unlink(self.tmp)
        except OSError:
            pass


def _tmp_path(path: Path) -> Path:
    return path.parent / f".{path.name}.{os.getpid()}.{rnd.token_hex(4)}.tmp"


def reserve_space(path: Path, size: int) -> Reserved:
    """Создаёт временный файл рядом с ``path`` и занимает в нём ``size`` байт.

    Raises:
        OSError: места нет (ENOSPC и др.); временный файл при этом удалён.
    """
    ensure_dir(path.parent)
    tmp = _tmp_path(path)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        try:
            os.posix_fallocate(fd, 0, size)
        except OSError as error:
            if error.errno not in (errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS):
                raise
            os.pwrite(fd, b"\0" * size, 0)  # файловая система без fallocate: пишем нули
            os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return Reserved(fd, tmp)


def atomic_write(path: Path, data: dict[str, Any], reserved: Reserved | None = None) -> None:
    """Пишет JSON атомарно: файл создаётся сразу с 0600, fsync файла и папки.

    С ``reserved`` данные пишутся в уже занятый файл (запись не упрётся в нехватку места),
    затем усечение до нужной длины, fsync и rename.
    """
    payload = json.dumps(data).encode("ascii")  # ASCII: одиночные суррогаты не падают
    if reserved is None:
        ensure_dir(path.parent)
        tmp = _tmp_path(path)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    else:
        tmp, fd = reserved.tmp, reserved.fd
    try:
        view, written = memoryview(payload), 0
        while written < len(payload):
            written += os.pwrite(fd, view[written:], written)
        os.ftruncate(fd, len(payload))
        os.fsync(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    finally:
        os.close(fd)  # ровно один раз: номер мог уже достаться другому потоку
    _fsync_dir(path.parent)


def read_json(path: Path) -> dict[str, Any] | None:
    """Словарь из файла; нет файла или мусор - None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class Store:
    """Хранилище подключений агента (и общих подключений роя).

    Args:
        workspace: рабочая папка агента.
        lab: корень роя (``~/.claude-lab``), для общих подключений и регистраций.
        transport: подмена сети для тестов (передаётся обновлению ключа).
        refresher: ``(Connection, transport) -> Connection``; по умолчанию direct_oauth.refresh.
        clock: источник времени.
        apps: модуль ``direct_apps`` (подмена в тестах); по умолчанию импортируется лениво.
    """

    def __init__(self, workspace: Path, lab: Path, transport: Transport | None = None,
                 refresher: Callable[[Connection, Transport | None], Connection] | None = None,
                 clock: Callable[[], float] = time.time, apps: Any = None) -> None:
        self.own_dir = Path(workspace) / SUBDIR
        self.shared_dir = Path(lab) / "shared" / SUBDIR
        self.transport = transport
        self._refresher = refresher
        self._clock = clock
        self._apps_mod = apps

    # --- пути и блокировки ---------------------------------------------------------------
    def _dir(self, shared: bool) -> Path:
        return self.shared_dir if shared else self.own_dir

    def _path(self, key: str, shared: bool) -> Path:
        return self._dir(shared) / f"{check_key(key)}.json"

    @contextmanager
    def _lock(self, key: str, shared: bool, kind: str = "") -> Iterator[None]:
        """Взаимная блокировка файла подключения между процессами и потоками.

        ``kind`` разводит блокировки разных файлов одного сервиса: регистрация клиента
        удаляется, пока держится блокировка общего подключения, и общая запирала бы сама себя.
        """
        locks = self._dir(shared) / LOCKS_DIR
        ensure_dir(locks)
        fd = os.open(locks / f"{check_key(key)}{kind}.lock", os.O_RDWR | os.O_CREAT, FILE_MODE)
        try:
            until = time.monotonic() + LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > until:
                        raise NetError("хранилище занято") from None
                    time.sleep(LOCK_POLL_S)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _load(self, key: str, shared: bool) -> Connection | None:
        data = read_json(self._path(key, shared))
        if data is None:
            return None
        try:
            return Connection.from_dict(data, shared)
        except (TypeError, ValueError):
            return None

    # --- чтение --------------------------------------------------------------------------
    @staticmethod
    def _pick(own: Connection | None, shared: Connection | None) -> Connection | None:
        """Своё важнее общего, но истёкшее своё не заслоняет живое общее (М2)."""
        if own is None:
            return shared
        if own.state == STATE_EXPIRED and shared is not None and shared.state == STATE_ACTIVE:
            return shared
        return own

    def get(self, key: str) -> Connection | None:
        """Подключение: свое важнее общего (кроме истёкшего своего); нет - None."""
        return self._pick(self._load(key, False), self._load(key, True))

    def owned(self, key: str) -> Connection | None:
        """Запись, которую меняют и удаляют: своя в ЛЮБОМ состоянии, иначе общая.

        Не ``get``: тот вместо истёкшей своей отдаёт живую общую, и «отключи» у одного агента
        отозвало бы доступ у всех.
        """
        return self._load(key, False) or self._load(key, True)

    def has_shared(self, key: str) -> bool:
        """Есть ли общее подключение с таким именем."""
        return self._load(key, True) is not None

    def list(self) -> list[Connection]:
        """Все подключения (свои и общие, свои вытесняют общие), по имени."""
        found: dict[bool, dict[str, Connection]] = {True: {}, False: {}}
        for shared in (True, False):
            folder = self._dir(shared)
            try:
                names = sorted(os.listdir(folder))
            except OSError:
                continue
            for name in names:
                stem, dot, ext = name.rpartition(".")
                if not dot or ext != "json" or not KEY_RE.match(stem):
                    continue
                conn = self._load(stem, shared)
                if conn is not None:
                    found[shared][stem] = conn
        keys = sorted(set(found[True]) | set(found[False]))
        picked = (self._pick(found[False].get(k), found[True].get(k)) for k in keys)
        return [conn for conn in picked if conn is not None]

    def _tools_digest(self, conn: Connection) -> str:
        """Хэш СОДЕРЖИМОГО кэша инструментов (метка времени не в счёт); пусто - кэша нет."""
        data = read_json(self._dir(conn.shared) / TOOLS_DIR / f"{conn.key}.json")
        tools = data.get("tools") if data else None
        if not isinstance(tools, list):
            return ""
        blob = json.dumps(tools, sort_keys=True).encode("ascii")
        return hashlib.sha256(blob).hexdigest()

    def signature(self) -> tuple[tuple[str, bool, str, str], ...]:
        """Состав подключений и их инструментов: (имя, общее, состояние, хэш инструментов).

        Меняется при добавлении, смерти и смене набора инструментов - в том числе тогда, когда
        общий кэш обновил другой агент. Обновление одной метки времени подпись не меняет.
        """
        return tuple((c.key, c.shared, c.state, self._tools_digest(c)) for c in self.list())

    # --- запись --------------------------------------------------------------------------
    def save(self, conn: Connection, shared: bool = False) -> None:
        """Сохраняет подключение (новое или замену); сбрасывает признак «сообщено»."""
        check_key(conn.key)
        with self._lock(conn.key, shared):
            atomic_write(self._path(conn.key, shared), conn.to_dict())

    def delete(self, key: str) -> bool:
        """Удаляет действующее подключение (свое, иначе общее) вместе с кэшем инструментов.

        Берёт ту же блокировку, что и обновление: идущее обновление закончится до удаления,
        а следующее увидит, что файла нет, и ничего не воскресит.
        """
        conn = self.owned(key)
        if conn is None:
            return False
        with self._lock(key, conn.shared):
            for path in (self._path(key, conn.shared),
                         self._dir(conn.shared) / TOOLS_DIR / f"{key}.json"):
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            _fsync_dir(self._dir(conn.shared))
        return True

    def remove(self, key: str, before_delete: Callable[[Connection], bool] | None = None
               ) -> tuple[Connection, bool] | None:
        """Отзыв и удаление подключения под ОДНОЙ блокировкой с обновлением ключа.

        Идущее обновление заканчивается до нас, поэтому отзыв видит самый свежий ключ, а
        следующее обновление не воскресит удалённый файл.

        Args:
            key: имя подключения (свое, иначе общее).
            before_delete: ``(Connection) -> bool`` - отзыв у сервиса; сбой не мешает удалению.

        Returns:
            ``(подключение, отозвано)`` или None, если подключения нет.
        """
        conn = self.owned(key)
        if conn is None:
            return None
        with self._lock(key, conn.shared):
            fresh = self._load(key, conn.shared)
            if fresh is None:
                return None
            revoked = False
            if before_delete is not None:
                try:
                    revoked = bool(before_delete(fresh))
                except Exception as error:  # noqa: BLE001 - файл удаляем в любом случае
                    LOG.warning("отзыв ключа не удался: %s", type(error).__name__)
            for path in (self._path(key, fresh.shared),
                         self._dir(fresh.shared) / TOOLS_DIR / f"{key}.json"):
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            _fsync_dir(self._dir(fresh.shared))
        return fresh, revoked

    def share(self, key: str, replace: bool = False) -> Connection | None:
        """Переносит свое подключение в общую папку (только по явной просьбе человека).

        Args:
            key: имя подключения.
            replace: заменить уже существующее общее. Без него общее чужое не трогаем.

        Returns:
            Прежнее общее подключение, если оно было и заменено (вызывающий отзывает его
            ключ у сервиса), иначе None.

        Raises:
            NotConnected: своего подключения нет.
            SharedExists: общее с таким именем уже есть, а ``replace`` ложно.
        """
        previous: Connection | None = None
        with self._lock(key, False):
            conn = self._load(key, False)
            if conn is None:
                raise NotConnected("подключение не найдено")
            tools = self.load_tools(key)
            with self._lock(key, True):
                previous = self._load(key, True)
                if previous is not None and not replace:
                    raise SharedExists("общее подключение уже есть")
                atomic_write(self._path(key, True), conn.to_dict())
            os.unlink(self._path(key, False))
            _fsync_dir(self.own_dir)
        if tools is not None:
            self.save_tools(key, tools)
            try:
                os.unlink(self.own_dir / TOOLS_DIR / f"{key}.json")
            except FileNotFoundError:
                pass
        return previous

    # --- ключ доступа --------------------------------------------------------------------
    def _apps(self) -> Any:
        """Модуль приложений или None, если он не загрузился (прежние пути он не трогает)."""
        if self._apps_mod is not None:
            return self._apps_mod
        try:
            import direct_apps
        except Exception as error:  # noqa: BLE001 - модуль необязателен
            LOG.warning("модуль приложений недоступен: %s", type(error).__name__)
            return None
        return direct_apps

    def _alive(self, conn: Connection, rejected: str | None) -> bool:
        """Токен не отвергнут сервером и не истекает в ближайшие 60 с."""
        if not conn.access_token or (rejected and conn.access_token == rejected):
            return False
        return conn.expires_at is None or conn.expires_at - self._clock() > EXPIRY_MARGIN_S

    def _usable(self, conn: Connection, rejected: str | None) -> bool:
        """Токен годится; у ключа приложения - ещё и продлевать пока не пора."""
        if not self._alive(conn, rejected):
            return False
        if conn.kind != KIND_APP:
            return True
        return not self._app_due(conn)

    def _app_due(self, conn: Connection) -> bool:
        """Пора ли продлевать долгий ключ приложения (нет модуля - не пора)."""
        apps = self._apps()
        if apps is None:
            return False
        try:
            return bool(apps.needs_refresh(conn, self._clock()))
        except Exception as error:  # noqa: BLE001 - сбой проверки не должен ронять вызов
            LOG.warning("проверка продления не удалась: %s", type(error).__name__)
            return False

    def _refresh(self, conn: Connection) -> Connection:
        refresher = self._refresher
        if refresher is None:
            if conn.kind == KIND_APP:
                apps = self._apps()
                if apps is None:
                    raise NetError("модуль приложений недоступен")
                refresher = apps.refresh
            else:
                import direct_oauth
                refresher = direct_oauth.refresh
        return refresher(conn, self.transport)

    def _mark_expired(self, conn: Connection) -> None:
        """Записывает на диск, что подключение умерло (под уже взятой блокировкой)."""
        conn.state = STATE_EXPIRED
        conn.access_token = ""
        atomic_write(self._path(conn.key, conn.shared), conn.to_dict())

    def access_token(self, key: str, rejected: str | None = None) -> str:
        """Действующий ключ доступа; при необходимости обновляет его (ровно один раз).

        Args:
            key: имя подключения.
            rejected: ключ, который сервис только что отверг (401) - его не вернём.

        Raises:
            NotConnected: подключения нет.
            Expired: подключение умерло (отказ обновления или нет refresh token).
            NetError: сбой сети; файл не менялся.
        """
        conn = self.get(key)
        if conn is None:
            raise NotConnected("подключение не найдено")
        if conn.state == STATE_EXPIRED:
            raise Expired("подключение истекло")
        if self._usable(conn, rejected):
            return conn.access_token
        with self._lock(key, conn.shared):
            conn = self._load(key, conn.shared)  # после блокировки файл перечитываем
            if conn is None:
                raise NotConnected("подключение не найдено")
            if conn.state == STATE_EXPIRED:
                raise Expired("подключение истекло")
            if self._usable(conn, rejected):
                return conn.access_token  # другой процесс уже обновил: сети не нужно
            # У ключа приложения refresh token нет: он продлевается самим собой.
            if not conn.refresh_token and conn.kind != KIND_APP:
                self._mark_expired(conn)
                raise Expired("подключение истекло")
            path = self._path(key, conn.shared)
            # Сервис при обновлении гасит старый refresh token: если новый некуда записать,
            # подключение потеряно. Поэтому место занимаем ДО запроса (И8).
            try:
                size = path.stat().st_size * RESERVE_FACTOR + RESERVE_MIN_BYTES
                reserved = reserve_space(path, size)
            except OSError:
                raise NetError("нет места для сохранения ключа") from None
            try:
                try:
                    fresh = self._refresh(conn)
                except NetError:
                    # Сбой сети ключ не портит: у приложения ещё живой ключ отдаём как есть.
                    if conn.kind == KIND_APP and self._alive(conn, rejected):
                        return conn.access_token
                    raise
                except Exception as error:  # noqa: BLE001
                    from direct_oauth import ClientRejected, TokenRejected
                    if isinstance(error, TokenRejected):
                        if (isinstance(error, ClientRejected) and conn.redirect_uri
                                and conn.kind != KIND_APP):
                            self.drop_client(key, conn.redirect_uri)
                        self._mark_expired(conn)
                        raise Expired("подключение истекло") from None
                    raise NetError("не удалось обновить ключ") from None
                fresh = replace(fresh, shared=conn.shared, state=STATE_ACTIVE,
                                expired_notified=False)
                taken, reserved = reserved, None  # дальше файлом владеет atomic_write
                atomic_write(path, fresh.to_dict(), taken)
            finally:
                if reserved is not None:
                    reserved.release()
            return fresh.access_token

    def claim_expired_notice(self, key: str) -> bool:
        """Истина РОВНО один раз на истечение: можно сообщить человеку; затем всегда ложь."""
        conn = self.get(key)
        if conn is None or conn.state != STATE_EXPIRED or conn.expired_notified:
            return False
        with self._lock(key, conn.shared):
            conn = self._load(key, conn.shared)
            if conn is None or conn.state != STATE_EXPIRED or conn.expired_notified:
                return False
            conn.expired_notified = True
            atomic_write(self._path(key, conn.shared), conn.to_dict())
            return True

    # --- кэш инструментов (без секретов) -------------------------------------------------
    def save_tools(self, key: str, tools: list[dict[str, Any]]) -> None:
        """Сохраняет список инструментов рядом с подключением; нет подключения - ничего."""
        conn = self.get(key)
        if conn is not None:
            payload = {"fetched_at": self._clock(), "tools": tools}
            atomic_write(self._dir(conn.shared) / TOOLS_DIR / f"{key}.json", payload)

    def load_tools(self, key: str) -> list[dict[str, Any]] | None:
        """Кэш инструментов или None."""
        conn = self.get(key)
        if conn is None:
            return None
        data = read_json(self._dir(conn.shared) / TOOLS_DIR / f"{key}.json")
        tools = data.get("tools") if data else None
        return tools if isinstance(tools, list) else None

    def tools_age(self, key: str) -> float | None:
        """Возраст кэша в секундах или None."""
        conn = self.get(key)
        if conn is None:
            return None
        data = read_json(self._dir(conn.shared) / TOOLS_DIR / f"{key}.json")
        stamp = data.get("fetched_at") if data else None
        return self._clock() - stamp if isinstance(stamp, (int, float)) else None

    # --- регистрации клиентов ------------------------------------------------------------
    def _client_path(self, key: str) -> Path:
        return self.shared_dir / CLIENTS_DIR / f"{check_key(key)}.json"

    def load_client(self, key: str, redirect_uri: str) -> dict[str, Any] | None:
        """Регистрация клиента для данного адреса возврата или None."""
        data = read_json(self._client_path(key))
        item = (data or {}).get("registrations", {}).get(redirect_uri)
        return item if isinstance(item, dict) else None

    def drop_client(self, key: str, redirect_uri: str) -> None:
        """Удаляет регистрацию клиента, которую сервис не признаёт: вход зарегистрирует заново."""
        with self._lock(key, True, CLIENT_LOCK):
            path = self._client_path(key)
            data = read_json(path) or {}
            regs = data.get("registrations")
            if not isinstance(regs, dict) or redirect_uri not in regs:
                return
            del regs[redirect_uri]
            atomic_write(path, {"registrations": regs})

    def save_client(self, key: str, redirect_uri: str, registration: dict[str, Any]) -> None:
        """Запоминает регистрацию отдельно на каждый адрес возврата."""
        with self._lock(key, True, CLIENT_LOCK):
            path = self._client_path(key)
            data = read_json(path) or {}
            regs = data.get("registrations")
            regs = regs if isinstance(regs, dict) else {}
            regs[redirect_uri] = registration
            atomic_write(path, {"registrations": regs})
