#!/usr/bin/env python3
"""Страховка Stop-хука: сообщение из Telegram не должно остаться без reply.

Текст, написанный в сессии, оператор не видит: ответ доходит только через инструмент
``reply`` канала. На коротких вопросах модель иногда отвечает одним текстом и заканчивает
ход. Правила в CLAUDE.md этого не исключают (30.11.2026 так пропали 4 ответа подряд, в том
числе «да, на связи» на «ты тут?»), поэтому проверка сделана кодом.

Скрипт получает на stdin JSON Stop-хука и ищет в журнале сессии сообщения из личного чата,
после которых не было успешного ``reply``. Уровней два:

1. Первый конец хода без ``reply``: текст ответа сохраняется в ``state/reply-guard.json``, а
   ход не завершается (``decision: block``), агент получает напоминание.
2. ``reply`` нет и после напоминания: сохранённый текст отправляет сам плагин
   (``POST /hooks/reply``, тот же код, что у инструмента). Не вышло - повтор на следующем
   Stop, в том числе в новой сессии после перезапуска агента.

Об одном сообщении напоминаем один раз, поэтому бесконечного цикла нет и без проверки
``stop_hook_active``. Скрипт молчит, если:
- агент отметил сообщение через ``react``, и ещё работает фоновая задача: ответ будет позже;
- это группа (chat_id != user_id): там агент вправе промолчать;
- сообщение служебное (``source="webhook"``);
- случилась любая ошибка: хук не должен мешать агенту работать.

Чего скрипт не видит: агент отправил через ``reply`` только «делаю», а итог написал в сессии.
По журналу это не отличить от обычной пометки «отправила» после настоящего ответа.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

CHANNEL_TAG_RE = re.compile(r"\s*<channel\b([^>]*)>")
ATTR_RE = re.compile(r'(\w+)="([^"]*)"')
TELEGRAM_SOURCE = 'source="telegram"'
REPLY_SUFFIX = "__reply"
REACT_SUFFIX = "__react"
STATE_FILE = Path("state") / "reply-guard.json"
DISABLE_ENV = "REPLY_GUARD"
DISABLE_VALUE = "off"
# Сколько последних сообщений помнить: хватает, чтобы не напомнить дважды об одном.
MAX_REMEMBERED = 50
# Чат убрали из разрешённых и т.п.: после стольких неудач отправку больше не повторяем.
MAX_ATTEMPTS = 20
# Меньше таймаута Stop-хука (10 с): хук успевает записать итог отправки.
SEND_TIMEOUT_S = 5
STATE_MODE = 0o600
REMINDED, DONE, FAILED = "reminded", "done", "failed"
# Строка журнала без этих подстрок на решение не влияет, её не разбираем (журналы по 10+ МБ).
RELEVANT_MARKERS = ("message_id=", REPLY_SUFFIX, REACT_SUFFIX, '"tool_result"')

REASON = (
    "Ответ не дошёл до оператора: после сообщения из Telegram ({targets}) не было успешного "
    "вызова reply. Текст в сессии оператор не видит. Вызови инструмент reply канала "
    "labops-channel с этим chat_id и отправь готовый ответ. Не выполняй задачу заново и не "
    "упоминай эту проверку."
)


@dataclass
class Pending:
    """Сообщение из личного чата, на которое ещё нет ответа."""

    chat_id: str
    message_id: str
    reacted: bool = False
    # Ключи более ранних сообщений этого чата, на которые тоже не было ответа.
    earlier: set[str] = field(default_factory=set)

    @property
    def key(self) -> str:
        """Ключ сообщения: номера сообщений уникальны только внутри чата."""
        return f"{self.chat_id}:{self.message_id}"


@dataclass
class Entry:
    """Запись на диске о сообщении, о котором уже напомнили."""

    status: str
    chat_id: str
    message_id: str
    transcript: str
    text: str = ""
    attempts: int = 0

    def close(self, status: str) -> None:
        """Закрывает запись и стирает текст: хранить переписку дольше незачем."""
        self.status = status
        self.text = ""


@dataclass
class Transcript:
    """Состояние переписки по мере чтения журнала."""

    pending: dict[str, Pending] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)
    # Вызов reply -> сообщения, которые он закрыл: при ошибке отправки их надо вернуть.
    closed_by: dict[str, list[Pending]] = field(default_factory=dict)

    def on_message(self, text: object) -> None:
        """Запоминает сообщение оператора из личного чата."""
        if not isinstance(text, str):
            return
        tag = CHANNEL_TAG_RE.match(text)
        if tag is None or TELEGRAM_SOURCE not in tag.group(1):
            return
        attrs = dict(ATTR_RE.findall(tag.group(1)))
        chat_id, message_id = attrs.get("chat_id", ""), attrs.get("message_id", "")
        key = f"{chat_id}:{message_id}"
        if not message_id or chat_id != attrs.get("user_id") or key in self.seen:
            return
        self.seen.add(key)
        previous = self.pending.get(chat_id)
        earlier = {previous.key, *previous.earlier} if previous else set()
        self.pending[chat_id] = Pending(chat_id, message_id, earlier=earlier)

    def on_tool_use(self, block: dict[str, object]) -> None:
        """Учитывает вызовы reply и react."""
        name = str(block.get("name") or "")
        args = block.get("input")
        chat_id = str(args.get("chat_id") or "") if isinstance(args, dict) else ""
        targets = [p for p in self.pending.values() if chat_id in ("", p.chat_id)]
        if name.endswith(REPLY_SUFFIX):
            for item in targets:
                del self.pending[item.chat_id]
            self.closed_by[str(block.get("id") or "")] = targets
        elif name.endswith(REACT_SUFFIX):
            for item in targets:
                item.reacted = True

    def on_tool_result(self, block: dict[str, object]) -> None:
        """Возвращает сообщения в ожидание, если reply завершился ошибкой."""
        closed = self.closed_by.pop(str(block.get("tool_use_id") or ""), [])
        if block.get("is_error"):
            for item in closed:
                newer = self.pending.setdefault(item.chat_id, item)
                if newer is not item:
                    newer.earlier |= {item.key, *item.earlier}


def read_records(path: Path) -> Iterator[dict[str, object]]:
    """Читает значимые записи основной ветки журнала (без субагентов)."""
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if not any(marker in line for marker in RELEVANT_MARKERS):
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue  # последняя строка может быть ещё не дописана
            if isinstance(record, dict) and not record.get("isSidechain"):
                yield record


def scan(path: Path) -> dict[str, Pending]:
    """Возвращает сообщения оператора без ответа, по ключу сообщения.

    Сообщение попадает в журнал двумя путями: записью ``user``, если начало ход, и вложением
    ``queued_command``, если пришло посреди хода (таких почти половина).
    """
    state = Transcript()
    for record in read_records(path):
        kind = record.get("type")
        attachment = record.get("attachment")
        if kind == "attachment" and isinstance(attachment, dict):
            if attachment.get("type") == "queued_command":
                state.on_message(attachment.get("prompt"))
            continue
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if kind == "user" and isinstance(content, str):
            state.on_message(content)
        if kind not in ("user", "assistant") or not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if kind == "assistant" and block.get("type") == "tool_use":
                state.on_tool_use(block)
            elif kind == "user" and block.get("type") == "tool_result":
                state.on_tool_result(block)
    return {item.key: item for item in state.pending.values()}


def load_state(path: Path) -> dict[str, Entry]:
    """Читает записи; нет файла или он испорчен - начинаем с пустого списка."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(key): Entry(**value) for key, value in data.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def save_state(path: Path, state: dict[str, Entry]) -> None:
    """Атомарно пишет записи. Неотправленные хранятся все, закрытые - последние."""
    closed = [key for key, entry in state.items() if entry.status != REMINDED]
    dropped = set(closed[:-MAX_REMEMBERED])
    data = {key: asdict(entry) for key, entry in state.items() if key not in dropped}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.touch(mode=STATE_MODE)
    tmp.chmod(STATE_MODE)
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def send_via_plugin(entry: Entry, text: str) -> bool:
    """Отправляет текст через плагин.

    Returns:
        True, если плагин подтвердил отправку.
    """
    port, token = os.environ.get("TELEGRAM_WEBHOOK_PORT"), os.environ.get("TELEGRAM_WEBHOOK_TOKEN")
    if not port or not token:
        sys.stderr.write("reply_guard: no webhook port or token, delivery postponed\n")
        return False
    host = os.environ.get("TELEGRAM_WEBHOOK_HOST") or "127.0.0.1"
    body = {"chat_id": entry.chat_id, "message_id": entry.message_id, "text": text}
    request = Request(
        f"http://{host}:{port}/hooks/reply",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    try:
        # Без прокси из окружения: адрес локальный, а прокси агента ведёт наружу.
        with build_opener(ProxyHandler({})).open(request, timeout=SEND_TIMEOUT_S):
            return True
    except (URLError, OSError) as error:
        sys.stderr.write(f"reply_guard: delivery of {entry.message_id} failed: {error}\n")
        return False


def is_unanswered(key: str, entry: Entry, current: str, pending: dict[str, Pending]) -> bool:
    """Проверяет, что ответа всё ещё нет, по журналу той сессии, где пришло сообщение."""
    if entry.transcript == current:
        # В журнале видно только последнее сообщение чата. Если его вытеснило новое, ответа
        # на старое не было: reply закрыл бы оба.
        newer = next((p for p in pending.values() if p.chat_id == entry.chat_id), None)
        return key in pending or (newer is not None and key in newer.earlier)
    try:
        found = scan(Path(entry.transcript))
    except OSError:
        return True  # журнал удалён: лучше повтор, чем потерянный ответ
    return key in found or any(key in item.earlier for item in found.values())


def deliver(entry: Entry, text: str) -> None:
    """Второй уровень: отправляет сохранённый ответ и отмечает итог."""
    if not text:
        sys.stderr.write(f"reply_guard: no text to deliver for {entry.message_id}\n")
        entry.close(FAILED)
        return
    if send_via_plugin(entry, text):
        sys.stderr.write(f"reply_guard: delivered {entry.message_id} via plugin\n")
        entry.close(DONE)
        return
    entry.text = text
    entry.attempts += 1
    if entry.attempts >= MAX_ATTEMPTS:
        sys.stderr.write(f"reply_guard: giving up on {entry.message_id}\n")
        entry.close(FAILED)


def decide(payload: dict[str, object], workspace: Path) -> dict[str, str] | None:
    """Досылает неотправленные ответы и решает, удержать ли ход.

    Args:
        payload: JSON Stop-хука.
        workspace: Рабочая папка агента, в ней хранится состояние.

    Returns:
        Решение для Claude Code или None, если ход можно завершать.
    """
    transcript = payload.get("transcript_path")
    if not isinstance(transcript, str) or not transcript:
        return None
    text = str(payload.get("last_assistant_message") or "").strip()
    pending = scan(Path(transcript))
    state_path = workspace / STATE_FILE
    state = load_state(state_path)

    for key, entry in state.items():
        if entry.status != REMINDED:
            continue
        if not is_unanswered(key, entry, transcript, pending):
            entry.close(DONE)
            continue
        # Нужен ответ, а не последняя реплика после напоминания («уже отправила»).
        deliver(entry, entry.text or (text if entry.transcript == transcript else ""))
        save_state(state_path, state)  # сразу: иначе сбой ниже повторил бы отправку

    background = bool(payload.get("background_tasks"))
    fresh = [
        item for key, item in pending.items()
        if key not in state and not (background and item.reacted)
    ]
    for item in fresh:
        state[item.key] = Entry(REMINDED, item.chat_id, item.message_id, transcript, text)
    if state:
        # Сначала запись, потом решение: если записать не вышло, ход не держим, иначе
        # напоминание повторялось бы на каждом следующем ходе.
        save_state(state_path, state)
    if not fresh:
        return None
    targets = "; ".join(f"chat_id={i.chat_id}, message_id={i.message_id}" for i in fresh)
    return {"decision": "block", "reason": REASON.format(targets=targets)}


def main() -> int:
    """Точка входа: решение уходит в stdout, ошибки - в stderr, код всегда 0."""
    if os.environ.get(DISABLE_ENV) == DISABLE_VALUE:
        return 0
    try:
        payload = json.load(sys.stdin)
        workspace = Path(os.environ["AGENT_WORKSPACE"])
        decision = decide(payload, workspace) if isinstance(payload, dict) else None
    except Exception as error:  # noqa: BLE001 - хук не должен ломать ход агента
        sys.stderr.write(f"reply_guard: {type(error).__name__}: {error}\n")
        return 0
    if decision is not None:
        sys.stdout.write(json.dumps(decision, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
