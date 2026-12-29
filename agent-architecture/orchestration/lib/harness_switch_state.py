#!/usr/bin/env python3
"""Запись о переводе агента на Codex и возврат папки агента по этой записи.

Перевод запоминает, что он создал и изменил в рабочей папке, возврат убирает и возвращает ровно
это. Всё, что человек или агент поправил после перевода, не удаляется.

- ``snapshot`` — до перевода: опись папки и побайтные копии файлов, которые перевод может менять;
- ``seal`` — после перевода: что создано и изменено;
- ``restore`` — возврат. Коды выхода: 0 — готово, 1 — ошибка или запись испорчена, 3 — записи нет
  или она не запечатана (в обоих случаях ничего не меняется).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

logger = logging.getLogger("harness_switch_state")

RECORD_NAME = "record.json"
COPIES_NAME = "copies"
RECORD_VERSION = 1
EXIT_OK, EXIT_ERROR, EXIT_NO_RECORD = 0, 1, 3
DIR_MODE, SECRET_MODE = 0o700, 0o600
CHUNK = 1 << 20
# Каталоги в корне папки агента, которые в опись не входят: там рантайм и переписка.
SKIP_TOP = frozenset({"state", "logs", "labops-tg-plugin", "chats"})
# Каталоги, пропускаемые на любой глубине.
SKIP_ANY = frozenset({"node_modules", ".git", "__pycache__"})
ASSEMBLED = "AGENTS.md"
IDENTITY = "AGENTS.src.md"
IDENTITY_SAVED = "AGENTS.src.codex-{stamp}.md"
# Файлы, которые перевод может изменить: с них снимаются побайтные копии.
TRACKED = (
    "core/AGENTS.md",
    "core/USER.md",
    "core/rules.md",
    "tools/TOOLS.md",
    "secrets/pii-proxy.env",
    "scripts/codex_workspace.py",
    IDENTITY,
    ASSEMBLED,
)

Entry = dict[str, object]


class RecordError(Exception):
    """Запись о переводе испорчена."""


def sha256_of(path: Path) -> str:
    """Посчитать sha256 файла.

    Args:
        path: Файл.

    Returns:
        Шестнадцатеричная строка.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def describe(path: Path) -> Entry | None:
    """Описать объект файловой системы, не переходя по ссылкам.

    Args:
        path: Путь.

    Returns:
        Описание или None, если объекта нет.
    """
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return {"type": "link", "target": os.readlink(path)}
    if stat.S_ISDIR(info.st_mode):
        return {"type": "dir", "mode": mode}
    if stat.S_ISREG(info.st_mode):
        return {"type": "file", "sha256": sha256_of(path), "mode": mode}
    return {"type": "other"}


def same(left: Entry | None, right: Entry | None) -> bool:
    """Совпадают ли два описания по содержимому (права не сравниваются).

    Args:
        left: Первое описание.
        right: Второе описание.

    Returns:
        True, если тип и содержимое (или цель ссылки) одинаковы.
    """
    if left is None or right is None:
        return left is None and right is None
    keys = ("type", "sha256", "target")
    return all(left.get(key) == right.get(key) for key in keys)


def scan(workspace: Path) -> dict[str, Entry]:
    """Составить опись рабочей папки.

    Args:
        workspace: Папка агента.

    Returns:
        Относительный путь -> описание.
    """
    entries: dict[str, Entry] = {}

    def fail(error: OSError) -> None:
        raise error

    for current, dirs, files in os.walk(workspace, followlinks=False, onerror=fail):
        base = Path(current)
        top = base == workspace
        dirs[:] = [
            name for name in dirs
            if name not in SKIP_ANY and not (top and name in SKIP_TOP)
        ]
        for name in [*dirs, *files]:
            path = base / name
            entry = describe(path)
            if entry is not None:
                entries[path.relative_to(workspace).as_posix()] = entry
    return entries


def write_atomic(path: Path, data: bytes, mode: int) -> None:
    """Записать файл через временный и rename.

    Args:
        path: Куда писать.
        data: Содержимое.
        mode: Права.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_record(state_dir: Path, record: dict[str, object]) -> None:
    """Атомарно записать record.json.

    Args:
        state_dir: Каталог записи.
        record: Содержимое.
    """
    data = json.dumps(record, ensure_ascii=False, indent=1).encode("utf-8")
    write_atomic(state_dir / RECORD_NAME, data, SECRET_MODE)


def check_entry(entry: object) -> None:
    """Проверить структуру одного описания.

    Args:
        entry: Значение из записи.

    Raises:
        RecordError: Описание неполное или неизвестного типа.
    """
    required = {"file": ("sha256", "mode"), "link": ("target",), "dir": ("mode",), "other": ()}
    if not isinstance(entry, dict) or entry.get("type") not in required:
        raise RecordError("неверное описание объекта")
    if any(key not in entry for key in required[str(entry["type"])]):
        raise RecordError("неполное описание объекта")


def check_rel(rel: str) -> None:
    """Убедиться, что путь из записи не выходит за пределы папки агента.

    Args:
        rel: Относительный путь.

    Raises:
        RecordError: Путь абсолютный или содержит «..».
    """
    pure = PurePosixPath(rel)
    if not rel or pure.is_absolute() or ".." in pure.parts:
        raise RecordError(f"недопустимый путь: {rel!r}")


def read_record(state_dir: Path) -> dict | None:
    """Прочитать и целиком проверить запись до любых изменений.

    Args:
        state_dir: Каталог записи.

    Returns:
        Запись или None, если её нет.

    Raises:
        RecordError: Запись не читается или копии не сходятся с описью.
    """
    path = state_dir / RECORD_NAME
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["version"] != RECORD_VERSION or not isinstance(record["sealed"], bool):
            raise RecordError("неизвестный формат записи")
        for rel, entry in record["entries"].items():
            check_rel(rel)
            check_entry(entry)
            if rel in TRACKED and entry["type"] == "file":
                if sha256_of(state_dir / COPIES_NAME / rel) != entry["sha256"]:
                    raise RecordError(f"копия не совпадает с описью: {rel}")
        if record["sealed"]:
            for rel, entry in record["created"].items():
                check_rel(rel)
                check_entry(entry)
            for rel, entry in record["after"].items():
                check_rel(rel)
                if entry is not None:
                    check_entry(entry)
            if set(record["after"]) != set(TRACKED):
                raise RecordError("неполный список изменяемых файлов")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise RecordError(f"запись не читается: {exc}") from exc
    return record


def snapshot(workspace: Path, state_dir: Path) -> int:
    """Снять опись и копии до перевода, заменив прежнюю запись.

    Args:
        workspace: Папка агента.
        state_dir: Каталог записи.

    Returns:
        Код выхода.
    """
    state_dir.parent.mkdir(parents=True, exist_ok=True)
    fresh = Path(tempfile.mkdtemp(prefix=f"{state_dir.name}.new-", dir=state_dir.parent))
    try:
        entries = scan(workspace)
        for rel in TRACKED:
            if entries.get(rel, {}).get("type") == "file":
                write_atomic(fresh / COPIES_NAME / rel, (workspace / rel).read_bytes(), SECRET_MODE)
        for path in fresh.rglob("*"):
            if path.is_dir():
                path.chmod(DIR_MODE)
        write_record(fresh, {"version": RECORD_VERSION, "sealed": False, "entries": entries})
        # Прежнюю запись убираем только когда новая готова целиком.
        old = state_dir.with_name(f"{state_dir.name}.old-{os.getpid()}")
        if state_dir.exists():
            state_dir.rename(old)
        fresh.rename(state_dir)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)
    return EXIT_OK


def seal(workspace: Path, state_dir: Path) -> int:
    """Записать, что перевод создал и изменил.

    Args:
        workspace: Папка агента.
        state_dir: Каталог записи.

    Returns:
        Код выхода.
    """
    record = read_record(state_dir)
    if record is None:
        logger.error("нет записи о переводе: %s", state_dir)
        return EXIT_NO_RECORD
    if record["sealed"]:
        # Повторная запечатка записала бы память, накопленную агентом, как созданное переводом.
        logger.error("запись уже запечатана: %s", state_dir)
        return EXIT_ERROR
    current = scan(workspace)
    record["created"] = {
        rel: entry for rel, entry in current.items() if rel not in record["entries"]
    }
    record["after"] = {rel: describe(workspace / rel) for rel in TRACKED}
    record["sealed"] = True
    write_record(state_dir, record)
    return EXIT_OK


def unique(path: Path) -> Path:
    """Свободное имя: к занятому добавляется номер.

    Args:
        path: Желаемый путь.

    Returns:
        Путь, которого ещё нет.
    """
    candidate, number = path, 1
    while os.path.lexists(candidate):
        candidate = path.with_name(f"{path.stem}.{number}{path.suffix}")
        number += 1
    return candidate


class Restorer:
    """Возврат папки агента по запечатанной записи."""

    def __init__(self, workspace: Path, state_dir: Path, aside: Path, record: dict) -> None:
        """Запомнить пути и запись.

        Args:
            workspace: Папка агента.
            state_dir: Каталог записи.
            aside: Куда откладывать убранное.
            record: Проверенная запись.
        """
        self.workspace = workspace
        self.state_dir = state_dir
        self.aside = aside
        self.before: dict[str, Entry] = record["entries"]
        self.after: dict[str, Entry | None] = record["after"]
        self.created: dict[str, Entry] = record["created"]

    def report(self, event: str, rel: str) -> None:
        """Напечатать событие.

        Args:
            event: removed, restored, kept, edited или saved.
            rel: Относительный путь.
        """
        sys.stdout.write(f"{event}\t{rel}\n")

    def behind_link(self, rel: str) -> bool:
        """Подменён ли какой-то из родительских каталогов ссылкой.

        Args:
            rel: Относительный путь.

        Returns:
            True, если трогать путь нельзя.
        """
        parents = PurePosixPath(rel).parents
        return any((self.workspace / parent).is_symlink() for parent in parents if parent.parts)

    def set_aside(self, rel: str, keep: bool) -> None:
        """Отложить объект в aside.

        Args:
            rel: Относительный путь.
            keep: True — оставить на месте и положить в aside копию.
        """
        source = self.workspace / rel
        target = unique(self.aside / rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not keep:
            shutil.move(source, target)
        elif source.is_symlink() or source.is_file():
            shutil.copy2(source, target, follow_symlinks=False)

    def reinstate(self, rel: str) -> str:
        """Привести путь к состоянию до перевода.

        Args:
            rel: Относительный путь из TRACKED.

        Returns:
            Событие: restored или removed.
        """
        path = self.workspace / rel
        entry = self.before.get(rel)
        if entry is None:
            self.set_aside(rel, keep=False)
            return "removed"
        if os.path.lexists(path):
            self.set_aside(rel, keep=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        if entry["type"] == "link":
            tmp = path.with_name(f".{path.name}.link-{os.getpid()}")
            os.symlink(str(entry["target"]), tmp)
            os.replace(tmp, path)
        else:
            data = (self.state_dir / COPIES_NAME / rel).read_bytes()
            write_atomic(path, data, int(str(entry["mode"])))
        return "restored"

    def save_identity(self) -> None:
        """Сохранить рядом правки AGENTS.src.md, сделанные на Codex."""
        name = IDENTITY_SAVED.format(stamp=time.strftime("%Y%m%d-%H%M%S"))
        target = unique(self.workspace / name)
        shutil.copy2(self.workspace / IDENTITY, target)
        self.report("saved", target.relative_to(self.workspace).as_posix())

    def tracked(self, rel: str) -> None:
        """Вернуть один файл, с которого снималась копия.

        Args:
            rel: Относительный путь.
        """
        before = self.before.get(rel)
        after = self.after[rel]
        current = describe(self.workspace / rel)
        if self.behind_link(rel):
            return
        if rel in (ASSEMBLED, IDENTITY):
            if same(current, before):
                return
            if rel == IDENTITY and current is not None and not same(current, after):
                self.save_identity()
            self.report(self.reinstate(rel), rel)
            return
        # Созданное переводом разбирается вместе со всем созданным.
        if before is None or same(before, after) or same(current, before):
            return
        if same(current, after):
            self.report(self.reinstate(rel), rel)
        else:
            self.report("edited", rel)

    def remove_created(self) -> None:
        """Убрать созданное переводом и с тех пор не изменённое."""
        dirs: list[str] = []
        for rel, entry in sorted(self.created.items()):
            if rel in (ASSEMBLED, IDENTITY) or self.behind_link(rel):
                continue
            current = describe(self.workspace / rel)
            if current is None:
                continue
            if entry["type"] == "dir":
                dirs.append(rel)
            elif same(current, entry):
                self.set_aside(rel, keep=False)
                self.report("removed", rel)
            else:
                self.report("kept", rel)
        for rel in sorted(dirs, key=lambda item: item.count("/"), reverse=True):
            path = self.workspace / rel
            if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
                path.rmdir()
                self.report("removed", rel)

    def run(self) -> None:
        """Выполнить возврат и убрать запись в aside."""
        for rel in TRACKED:
            self.tracked(rel)
        self.remove_created()
        shutil.move(self.state_dir, unique(self.aside / self.state_dir.name))


def restore(workspace: Path, state_dir: Path, aside: Path) -> int:
    """Вернуть папку агента к состоянию до перевода.

    Args:
        workspace: Папка агента.
        state_dir: Каталог записи.
        aside: Куда откладывать убранное.

    Returns:
        Код выхода.
    """
    record = read_record(state_dir)
    if record is None or not record["sealed"]:
        logger.info("записи о переводе нет или она не запечатана: %s", state_dir)
        return EXIT_NO_RECORD
    aside.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    aside.chmod(DIR_MODE)
    Restorer(workspace, state_dir, aside, record).run()
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI.

    Args:
        argv: Аргументы (по умолчанию sys.argv).

    Returns:
        Код выхода.
    """
    logging.basicConfig(level=logging.INFO, format="switch-state: %(message)s", stream=sys.stderr)
    parser = argparse.ArgumentParser(description="Запись о переводе агента на Codex и возврат")
    parser.add_argument("command", choices=("snapshot", "seal", "restore"))
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--aside", type=Path)
    args = parser.parse_args(argv)
    if args.command == "restore" and args.aside is None:
        parser.error("restore: нужен --aside")
    if not args.workspace.is_dir():
        logger.error("нет папки агента: %s", args.workspace)
        return EXIT_ERROR
    try:
        if args.command == "snapshot":
            return snapshot(args.workspace, args.state_dir)
        if args.command == "seal":
            return seal(args.workspace, args.state_dir)
        return restore(args.workspace, args.state_dir, args.aside)
    except (RecordError, OSError) as exc:
        logger.error("%s", exc)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
