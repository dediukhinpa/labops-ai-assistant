#!/usr/bin/env python3
"""Хук Elicitation: вопрос MCP-сервера к человеку уходит в его Telegram-чат.

Сервис (например, при подключении) может попросить подтверждение, ссылку или форму. Без
хука Claude Code открыл бы окно в tmux, которого никто не видит. Хук находит чат по
последнему настоящему сообщению пользователя в журнале сессии и просит плагин задать вопрос
человеку (``POST /hooks/elicitation``, ответ ``{"action", "content"}``).

Правила:
- последнее настоящее сообщение пришло из Telegram (``<channel ... source="telegram"
  chat_id="...">``) -> вопрос уходит в этот чат;
- иначе ход фоновый (задача с доски, служебный запуск) -> ``decline``, человека не будим;
- любая ошибка -> ``decline`` и код 0: открытое окно никто не увидит, сессия зависла бы.

Вход: JSON хука на stdin. Выход: ``hookSpecificOutput`` с ``action`` в stdout.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))

# Предел ответа плагина 300 с, хук ждёт 310 с, в settings.json - 320 с.
POST_TIMEOUT_S = 310
CHANNEL_MARK = "<channel"
META_PREFIXES = ("<system-reminder", "<command-", "<local-command")
ACTIONS = ("accept", "decline")
DECLINE = {"action": "decline", "content": None}
# Как часто проверять, жив ли родитель (оболочка хука или сам claude).
PARENT_POLL_S = 1.0
PARENT_PID_ENV = "ELICITATION_HOOK_PARENT_PID"


def message_text(content: object) -> str:
    """Текст сообщения пользователя; для tool_result и пустого - пустая строка."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") == "tool_result":
            return ""
        if block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "".join(parts)


def last_user_chat(transcript: Path) -> str:
    """chat_id последнего настоящего сообщения пользователя; пусто, если оно не из Telegram."""
    from reply_guard import ATTR_RE, CHANNEL_TAG_RE, TELEGRAM_SOURCE

    chat = ""
    for record in read_user_records(transcript):
        text = ""
        attachment = record.get("attachment")
        if record.get("type") == "attachment" and isinstance(attachment, dict):
            if attachment.get("type") != "queued_command":
                continue
            text = message_text(attachment.get("prompt"))
        elif record.get("type") == "user" and not record.get("isMeta"):
            message = record.get("message")
            text = message_text(message.get("content") if isinstance(message, dict) else None)
        if not text.strip() or text.lstrip().startswith(META_PREFIXES):
            continue
        tag = CHANNEL_TAG_RE.match(text)
        chat = ""
        if tag is not None and TELEGRAM_SOURCE in tag.group(1):
            chat = dict(ATTR_RE.findall(tag.group(1))).get("chat_id", "")
    return chat


def read_user_records(path: Path) -> list[dict[str, object]]:
    """Все записи основной ветки журнала с сообщениями пользователя."""
    records: list[dict[str, object]] = []
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if '"user"' not in line and "queued_command" not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and not record.get("isSidechain"):
                records.append(record)
    return records


def ask_plugin(body: dict[str, object]) -> dict[str, object]:
    """POST /hooks/elicitation плагина (loopback, Bearer, без прокси)."""
    port, token = os.environ["TELEGRAM_WEBHOOK_PORT"], os.environ["TELEGRAM_WEBHOOK_TOKEN"]
    host = os.environ.get("TELEGRAM_WEBHOOK_HOST") or "127.0.0.1"
    request = Request(
        f"http://{host}:{port}/hooks/elicitation",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    with build_opener(ProxyHandler({})).open(request, timeout=POST_TIMEOUT_S) as response:
        data = json.load(response)
    return data if isinstance(data, dict) else dict(DECLINE)


def decide(payload: dict[str, object]) -> dict[str, object]:
    """Решение по запросу: ответ плагина или decline."""
    transcript = payload.get("transcript_path")
    if not isinstance(transcript, str) or not transcript:
        return dict(DECLINE)
    chat = last_user_chat(Path(transcript))
    if not chat:
        return dict(DECLINE)
    mode = str(payload.get("mode") or "form")
    body: dict[str, object] = {
        "chat_id": chat, "server": str(payload.get("mcp_server_name") or ""),
        "mode": mode, "message": str(payload.get("message") or ""),
        # По pid плагин видит, что хук убит (ход прерван), и снимает вопрос.
        "client_pid": os.getpid(),
    }
    if mode == "url" and payload.get("url"):
        body["url"] = str(payload["url"])
    if isinstance(payload.get("requested_schema"), dict):
        body["requested_schema"] = payload["requested_schema"]
    answer = ask_plugin(body)
    action = answer.get("action")
    content = answer.get("content")
    if action not in ACTIONS:
        return dict(DECLINE)
    if action == "accept":
        return {"action": "accept", "content": content if isinstance(content, dict) else None}
    return dict(DECLINE)


def render(decision: dict[str, object]) -> str:
    """JSON для Claude Code."""
    out: dict[str, object] = {"hookEventName": "Elicitation", "action": decision["action"]}
    if decision.get("content") is not None:
        out["content"] = decision["content"]
    return json.dumps({"hookSpecificOutput": out}, ensure_ascii=False)


def process_alive(pid: int) -> bool:
    """Жив ли процесс (чужой пользователь - тоже жив)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def exit_with_parent() -> None:
    """Выходит, как только умер родитель или тот, кто запустил обёртку (PARENT_PID_ENV).

    Хук не должен жить дольше своего хода: иначе вопрос остаётся открытым и забирает
    сообщения человека.
    """
    parent = os.getppid()
    raw = os.environ.get(PARENT_PID_ENV, "")
    launcher = int(raw) if raw.isdigit() and int(raw) > 1 else None
    while True:
        time.sleep(PARENT_POLL_S)
        if os.getppid() != parent or (launcher is not None and not process_alive(launcher)):
            os._exit(0)


def main() -> int:
    """Точка входа: всегда код 0, любая ошибка -> decline."""
    threading.Thread(target=exit_with_parent, daemon=True).start()
    try:
        payload = json.load(sys.stdin)
        decision = decide(payload) if isinstance(payload, dict) else dict(DECLINE)
    except Exception as error:  # noqa: BLE001 - окно без зрителя хуже отказа
        sys.stderr.write(f"elicitation_hook: {type(error).__name__}\n")
        decision = dict(DECLINE)
    sys.stdout.write(render(decision) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
