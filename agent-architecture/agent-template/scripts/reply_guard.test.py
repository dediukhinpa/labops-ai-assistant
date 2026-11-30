#!/usr/bin/env python3
"""Тесты reply_guard.py: когда ход удерживается, а когда нет."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).with_name("reply_guard.py")
CHAT = "1001"
TOKEN = "test-token"
ANSWER = "Да, на связи"


def tag(message_id: str, source: str = "telegram", chat: str = CHAT, user: str = CHAT) -> str:
    """Собирает сообщение канала в том виде, в каком его видит агент."""
    return (
        f'<channel source="labops-channel" source="{source}" chat_id="{chat}" '
        f'user_id="{user}" ts="2026-11-30T12:09:51Z" message_id="{message_id}">\n'
        "Ты тут?\n</channel>"
    )


def incoming(text: str) -> dict[str, object]:
    """Сообщение, начавшее ход."""
    return {"type": "user", "message": {"content": text}}


def queued(text: str) -> dict[str, object]:
    """Сообщение, пришедшее посреди хода."""
    return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": text}}


def tool(name: str, call_id: str = "t1", chat: str = CHAT) -> dict[str, object]:
    """Вызов инструмента канала."""
    block = {
        "type": "tool_use", "id": call_id, "name": f"mcp__labops-channel__{name}",
        "input": {"chat_id": chat},
    }
    return {"type": "assistant", "message": {"content": [block]}}


def result(call_id: str = "t1", error: bool = False) -> dict[str, object]:
    """Результат вызова инструмента."""
    block = {"type": "tool_result", "tool_use_id": call_id, "is_error": error}
    return {"type": "user", "message": {"content": [block]}}


TEXT: dict[str, object] = {
    "type": "assistant", "message": {"content": [{"type": "text", "text": "Да, на связи"}]},
}


class FakePlugin(HTTPServer):
    """Подставной сервер плагина: запоминает запросы и отвечает заданным кодом."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), FakePluginHandler)
        self.status = 200
        self.received: list[dict[str, str]] = []


class FakePluginHandler(BaseHTTPRequestHandler):
    """Обработчик маршрута /hooks/reply."""

    server: FakePlugin

    def do_POST(self) -> None:  # noqa: N802 - имя задаёт BaseHTTPRequestHandler
        """Принимает запрос, если верны путь и токен."""
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        allowed = self.headers["Authorization"] == f"Bearer {TOKEN}"
        status = self.server.status if allowed and self.path == "/hooks/reply" else 401
        self.server.received.append(body)
        self.send_response(status)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Не пишет запросы в вывод теста."""


class ReplyGuardTest(unittest.TestCase):
    """Скрипт запускается процессом, как из хука."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.plugin = FakePlugin()
        threading.Thread(target=self.plugin.serve_forever, daemon=True).start()
        self.addCleanup(self.plugin.server_close)
        self.addCleanup(self.plugin.shutdown)

    def texts(self) -> list[str]:
        """Тексты, которые скрипт отправил через плагин."""
        return [body["text"] for body in self.plugin.received]

    def run_raw(self, stdin: str, env: dict[str, str] | None = None) -> str:
        done = subprocess.run(
            [sys.executable, str(SCRIPT)], input=stdin, capture_output=True, text=True,
            env={
                **os.environ, "AGENT_WORKSPACE": str(self.ws),
                "TELEGRAM_WEBHOOK_PORT": str(self.plugin.server_port),
                "TELEGRAM_WEBHOOK_HOST": "127.0.0.1", "TELEGRAM_WEBHOOK_TOKEN": TOKEN,
                "http_proxy": "http://127.0.0.1:1", "no_proxy": "", **(env or {}),
            },
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def guard(
        self, *records: dict[str, object], env: dict[str, str] | None = None,
        session: str = "session", **payload: object,
    ) -> str:
        path = self.ws / f"{session}.jsonl"
        lines = [json.dumps(r, ensure_ascii=False) for r in records]
        path.write_text("\n".join(lines) + '\n{"type":"user","message_id=', encoding="utf-8")
        event = {"transcript_path": str(path), "last_assistant_message": ANSWER, **payload}
        return self.run_raw(json.dumps(event), env)

    def test_text_only_answer_is_blocked(self) -> None:
        out = json.loads(self.guard(incoming(tag("7")), TEXT))
        self.assertEqual(out["decision"], "block")
        self.assertIn("message_id=7", out["reason"])
        self.assertIn(f"chat_id={CHAT}", out["reason"])

    def test_reply_lets_turn_end(self) -> None:
        self.assertEqual(self.guard(incoming(tag("7")), tool("reply"), result(), TEXT), "")

    def test_reply_without_result_yet_counts(self) -> None:
        self.assertEqual(self.guard(incoming(tag("7")), tool("reply")), "")

    def test_failed_reply_is_blocked(self) -> None:
        out = self.guard(incoming(tag("7")), tool("reply"), result(error=True), TEXT)
        self.assertIn("message_id=7", out)

    def test_retry_after_failed_reply_counts(self) -> None:
        out = self.guard(
            incoming(tag("7")), tool("reply"), result(error=True), tool("reply", "t2"),
            result("t2"),
        )
        self.assertEqual(out, "")

    def test_message_queued_after_reply_is_blocked(self) -> None:
        out = self.guard(incoming(tag("7")), tool("reply"), result(), queued(tag("8")), TEXT)
        self.assertIn("message_id=8", out)

    def test_one_reply_covers_messages_before_it(self) -> None:
        out = self.guard(incoming(tag("7")), queued(tag("8")), tool("reply"), result())
        self.assertEqual(out, "")

    def test_reply_to_other_chat_does_not_count(self) -> None:
        self.assertIn("block", self.guard(incoming(tag("7")), tool("reply", chat="2002"), result()))

    def test_service_run_and_group_are_ignored(self) -> None:
        self.assertEqual(self.guard(incoming(tag("7", source="webhook")), TEXT), "")
        self.assertEqual(self.guard(incoming(tag("8", chat="-100500")), TEXT), "")

    def test_service_run_does_not_hide_unanswered_message(self) -> None:
        out = self.guard(incoming(tag("7")), TEXT, incoming(tag("8", source="webhook")), TEXT)
        self.assertIn("message_id=7", out)

    def test_quoted_tag_inside_text_is_not_a_message(self) -> None:
        self.assertEqual(self.guard(incoming("Сводка: " + tag("7")), TEXT), "")

    def test_subagent_reply_does_not_count(self) -> None:
        out = self.guard(incoming(tag("7")), {**tool("reply"), "isSidechain": True}, TEXT)
        self.assertIn("block", out)

    def test_second_stop_delivers_saved_answer_once(self) -> None:
        records = (incoming(tag("7")), TEXT)
        self.assertIn("block", self.guard(*records))
        self.assertEqual(self.texts(), [])
        late = {"stop_hook_active": True, "last_assistant_message": "Уже отправила"}
        self.assertEqual(self.guard(*records, **late), "")
        self.assertEqual(
            self.plugin.received, [{"chat_id": CHAT, "message_id": "7", "text": ANSWER}],
        )
        self.assertEqual(self.guard(*records), "")
        self.assertEqual(len(self.plugin.received), 1)

    def test_reply_after_reminder_means_no_delivery(self) -> None:
        self.guard(incoming(tag("7")), TEXT)
        done = (incoming(tag("7")), TEXT, tool("reply"), result())
        self.assertEqual(self.guard(*done, stop_hook_active=True), "")
        self.assertEqual(self.texts(), [])

    def test_failed_delivery_is_retried_in_next_session(self) -> None:
        records = (incoming(tag("7")), TEXT)
        self.guard(*records)
        self.plugin.status = 502
        self.assertEqual(self.guard(*records), "")
        self.plugin.status = 200
        self.guard(TEXT, session="after-restart", last_assistant_message="Другое")
        self.guard(TEXT, session="after-restart", last_assistant_message="Другое")
        self.assertEqual(self.texts(), [ANSWER, ANSWER])

    def test_restart_after_reminder_does_not_lose_answer(self) -> None:
        self.guard(incoming(tag("7")), TEXT)
        self.guard(TEXT, session="after-restart", last_assistant_message="Другое")
        self.assertEqual(self.texts(), [ANSWER])

    def test_new_message_does_not_hide_undelivered_one(self) -> None:
        first = (incoming(tag("7")), TEXT)
        self.guard(*first)
        out = self.guard(*first, queued(tag("8")), TEXT, last_assistant_message="Второй")
        self.assertIn("message_id=8", out)
        self.assertEqual(self.texts(), [ANSWER])
        self.guard(*first, queued(tag("8")), TEXT, last_assistant_message="...")
        self.assertEqual(self.texts(), [ANSWER, "Второй"])

    def test_gives_up_after_many_failures(self) -> None:
        records = (incoming(tag("7")), TEXT)
        self.plugin.status = 403
        for _ in range(25):
            self.guard(*records)
        self.assertEqual(len(self.plugin.received), 20)

    def test_state_is_private_and_answer_is_erased(self) -> None:
        records = (incoming(tag("7")), TEXT)
        state = self.ws / "state" / "reply-guard.json"
        self.guard(*records)
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertIn(ANSWER, state.read_text(encoding="utf-8"))
        self.guard(*records)
        self.assertNotIn(ANSWER, state.read_text(encoding="utf-8"))

    def test_background_work_waits_only_after_react(self) -> None:
        tasks = [{"id": "bg1"}]
        reacted = (incoming(tag("7")), tool("react"), result(), TEXT)
        self.assertEqual(self.guard(*reacted, background_tasks=tasks), "")
        self.assertIn("block", self.guard(*reacted, background_tasks=[]))
        self.assertIn("block", self.guard(incoming(tag("8")), TEXT, background_tasks=tasks))

    def test_errors_never_block(self) -> None:
        self.assertEqual(self.run_raw(""), "")
        self.assertEqual(self.run_raw("[]"), "")
        self.assertEqual(self.run_raw('{"transcript_path": "/nonexistent"}'), "")
        (self.ws / "state").write_text("файл вместо каталога", encoding="utf-8")
        self.assertEqual(self.guard(incoming(tag("7")), TEXT), "")

    def test_stop_hook_prints_only_the_decision(self) -> None:
        template = SCRIPT.parent.parent
        for folder in ("hooks", "scripts"):
            shutil.copytree(template / folder, self.ws / folder)
        transcript = self.ws / "session.jsonl"
        transcript.write_text(json.dumps(incoming(tag("7"))) + "\n", encoding="utf-8")
        event = {"transcript_path": str(transcript), "last_assistant_message": ANSWER}
        env = {
            **os.environ, "AGENT_WORKSPACE": str(self.ws), "AGENT_ID": "test-agent",
            "MEMORY_HOUSEKEEPING_INTERVAL_SEC": "0", "MEMORY_CHECKPOINT_EVERY_N_TURNS": "0",
        }
        env.pop("CLAUDE_SDK_CHILD", None)
        done = subprocess.run(
            ["bash", str(self.ws / "hooks" / "stop-hook.sh")], input=json.dumps(event),
            capture_output=True, text=True, env=env, check=True,
        )
        self.assertEqual(json.loads(done.stdout)["decision"], "block")

    def test_can_be_disabled(self) -> None:
        self.assertEqual(self.guard(incoming(tag("7")), TEXT, env={"REPLY_GUARD": "off"}), "")


if __name__ == "__main__":
    unittest.main()
