#!/usr/bin/env python3
"""Тесты elicitation_hook.py: чат по последнему сообщению, отказ при любой ошибке."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "elicitation_hook.py"
WRAPPER = HERE.parent / "hooks" / "elicitation-hook.sh"
TOKEN = "test-token"
CHAT = "1001"
DECLINE = {"hookSpecificOutput": {"hookEventName": "Elicitation", "action": "decline"}}


def channel(source: str = "telegram", chat: str = CHAT) -> str:
    """Сообщение канала так, как его видит агент."""
    return (f'<channel source="labops-channel" source="{source}" chat_id="{chat}" '
            f'user_id="{chat}" message_id="5">\nпривет\n</channel>')


def user(text: object, **extra: object) -> dict[str, object]:
    """Запись user журнала."""
    return {"type": "user", "message": {"content": text}, **extra}


def queued(text: str) -> dict[str, object]:
    """Сообщение посреди хода."""
    return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": text}}


class Plugin:
    """Поддельный плагин: запоминает запросы, отвечает заданным JSON."""

    def __init__(self, answer: dict[str, object], status: int = 200, delay: float = 0) -> None:
        outer = self
        self.requests: list[tuple[dict[str, object], str | None]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                size = int(self.headers.get("Content-Length", 0))
                outer.requests.append((json.loads(self.rfile.read(size)),
                                       self.headers.get("Authorization")))
                time.sleep(delay)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(answer).encode())

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.transcript = self.dir / "t.jsonl"

    def write(self, records: list[dict[str, object]]) -> None:
        self.transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n")

    def run_hook(self, payload: object, plugin: Plugin | None, wrapper: bool = False,
                 env_extra: dict[str, str] | None = None) -> tuple[int, dict, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TELEGRAM_")}
        if plugin is not None:
            env.update(TELEGRAM_WEBHOOK_PORT=str(plugin.port), TELEGRAM_WEBHOOK_TOKEN=TOKEN)
        env.update(env_extra or {})
        cmd = ["bash", str(WRAPPER)] if wrapper else [sys.executable, str(SCRIPT)]
        data = payload if isinstance(payload, str) else json.dumps(payload)
        proc = subprocess.run(cmd, input=data, capture_output=True, text=True, env=env,
                              timeout=60, check=False)
        out = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc.returncode, out, proc.stderr

    def payload(self, **extra: object) -> dict[str, object]:
        base = {"hook_event_name": "Elicitation", "transcript_path": str(self.transcript),
                "mcp_server_name": "svc", "message": "Подтвердить?", "mode": "form"}
        return {**base, **extra}

    def test_telegram_chat_url_mode(self) -> None:
        self.write([user(channel())])
        plugin = Plugin({"action": "accept", "content": None})
        self.addCleanup(plugin.close)
        rc, out, _ = self.run_hook(self.payload(mode="url", url="https://x.test/a"), plugin)
        body, auth = plugin.requests[0]
        self.assertEqual(rc, 0)
        self.assertEqual(auth, f"Bearer {TOKEN}")
        self.assertIsInstance(body.pop("client_pid"), int)
        self.assertEqual(body, {"chat_id": CHAT, "server": "svc", "mode": "url",
                                "message": "Подтвердить?", "url": "https://x.test/a"})
        self.assertEqual(out["hookSpecificOutput"]["action"], "accept")
        self.assertNotIn("content", out["hookSpecificOutput"])

    def test_form_content_passed_through(self) -> None:
        self.write([queued(channel(chat="77"))])
        plugin = Plugin({"action": "accept", "content": {"name": "x"}})
        self.addCleanup(plugin.close)
        schema = {"type": "object", "properties": {"name": {"type": "string"}}}
        _, out, _ = self.run_hook(self.payload(requested_schema=schema), plugin)
        self.assertEqual(plugin.requests[0][0]["chat_id"], "77")
        self.assertEqual(plugin.requests[0][0]["requested_schema"], schema)
        self.assertEqual(out["hookSpecificOutput"]["content"], {"name": "x"})

    def test_background_turn_declines_without_post(self) -> None:
        for last in (user(channel(source="webhook")), user("Задача с доски: сделай X")):
            self.write([user(channel()), last])
            plugin = Plugin({"action": "accept", "content": {}})
            self.addCleanup(plugin.close)
            rc, out, _ = self.run_hook(self.payload(), plugin)
            self.assertEqual((rc, out), (0, DECLINE))
            self.assertEqual(plugin.requests, [])

    def test_latest_real_message_wins_and_noise_ignored(self) -> None:
        tool_result = user([{"type": "tool_result", "tool_use_id": "t", "content": "ok"}])
        meta = user("<system-reminder>что-то</system-reminder>", isMeta=True)
        reminder = user("<system-reminder>ещё</system-reminder>")
        self.write([user("старое фоновое"), user(channel(chat="42")), tool_result, meta,
                    reminder, {"type": "assistant", "message": {"content": []}}])
        plugin = Plugin({"action": "decline", "content": None})
        self.addCleanup(plugin.close)
        self.run_hook(self.payload(), plugin)
        self.assertEqual(plugin.requests[0][0]["chat_id"], "42")

    def test_errors_decline_with_exit_zero(self) -> None:
        self.write([user(channel())])
        cases = [
            ("no env", self.payload(), None),
            ("bad stdin", "not json", None),
            ("no transcript", {"mode": "form"}, None),
            ("missing file", self.payload(transcript_path=str(self.dir / "nope")), None),
        ]
        for name, payload, plugin in cases:
            rc, out, _ = self.run_hook(payload, plugin)
            self.assertEqual((rc, out), (0, DECLINE), name)
        down = Plugin({}, status=500)
        self.addCleanup(down.close)
        rc, out, _ = self.run_hook(self.payload(), down)
        self.assertEqual((rc, out), (0, DECLINE))
        weird = Plugin({"action": "launch-missiles"})
        self.addCleanup(weird.close)
        self.assertEqual(self.run_hook(self.payload(), weird)[1], DECLINE)

    def test_wrapper(self) -> None:
        self.write([user(channel())])
        ws = self.dir / "ws"
        (ws / "scripts").mkdir(parents=True)
        # Нет скрипта хука -> decline.
        rc, out, _ = self.run_hook(self.payload(), None, wrapper=True,
                                   env_extra={"AGENT_WORKSPACE": str(ws)})
        self.assertEqual((rc, out), (0, DECLINE))
        (ws / "scripts" / "elicitation_hook.py").write_text(SCRIPT.read_text())
        (ws / "scripts" / "reply_guard.py").write_text((HERE / "reply_guard.py").read_text())
        plugin = Plugin({"action": "accept", "content": {"a": 1}})
        self.addCleanup(plugin.close)
        rc, out, _ = self.run_hook(self.payload(), plugin, wrapper=True,
                                   env_extra={"AGENT_WORKSPACE": str(ws)})
        self.assertEqual(rc, 0)
        self.assertEqual(out["hookSpecificOutput"]["content"], {"a": 1})

    def start_wrapper(self, plugin: Plugin, via_sh: bool = False) -> subprocess.Popen[str]:
        ws = self.dir / "ws2"
        (ws / "scripts").mkdir(parents=True)
        (ws / "scripts" / "elicitation_hook.py").write_text(SCRIPT.read_text())
        (ws / "scripts" / "reply_guard.py").write_text((HERE / "reply_guard.py").read_text())
        env = dict(os.environ, AGENT_WORKSPACE=str(ws), TELEGRAM_WEBHOOK_PORT=str(plugin.port),
                   TELEGRAM_WEBHOOK_TOKEN=TOKEN)
        # «; :» не даёт sh заменить себя на bash: так между ними остаётся отдельный процесс.
        cmd = ["sh", "-c", f'bash "{WRAPPER}"; :'] if via_sh else ["bash", str(WRAPPER)]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                env=env)
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(self.payload()))
        proc.stdin.close()
        deadline = time.time() + 15
        while time.time() < deadline and not plugin.requests:
            time.sleep(0.05)
        self.assertTrue(plugin.requests, "хук не дошёл до плагина")
        return proc

    def test_killing_wrapper_kills_python_with_it(self) -> None:
        self.write([user(channel())])
        plugin = Plugin({"action": "accept", "content": None}, delay=30)
        self.addCleanup(plugin.close)
        proc = self.start_wrapper(plugin)
        # pid в запросе - pid python, дочернего процесса обёртки.
        pid = plugin.requests[0][0]["client_pid"]
        self.assertIn(b"elicitation_hook.py", Path(f"/proc/{pid}/cmdline").read_bytes())
        proc.kill()
        proc.wait(timeout=5)
        deadline = time.time() + 6
        while time.time() < deadline and Path(f"/proc/{pid}").exists():
            time.sleep(0.1)
        self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_killing_only_outer_shell_kills_python(self) -> None:
        self.write([user(channel())])
        plugin = Plugin({"action": "accept", "content": None}, delay=30)
        self.addCleanup(plugin.close)
        proc = self.start_wrapper(plugin, via_sh=True)
        pid = plugin.requests[0][0]["client_pid"]
        time.sleep(2)
        self.assertTrue(Path(f"/proc/{pid}").exists(), "хук вышел при живом запустившем sh")
        proc.terminate()
        proc.wait(timeout=5)
        deadline = time.time() + 6
        while time.time() < deadline and Path(f"/proc/{pid}").exists():
            time.sleep(0.1)
        self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_wrapper_declines_when_python_or_log_is_broken(self) -> None:
        ws = self.dir / "ws3"
        (ws / "scripts").mkdir(parents=True)
        (ws / "logs").write_text("не папка")
        (ws / "scripts" / "elicitation_hook.py").write_text("это не python(")
        rc, out, _ = self.run_hook(self.payload(), None, wrapper=True,
                                   env_extra={"AGENT_WORKSPACE": str(ws)})
        self.assertEqual((rc, out), (0, DECLINE))

    def test_python_exits_when_parent_dies(self) -> None:
        self.write([user(channel())])
        plugin = Plugin({"action": "accept", "content": None}, delay=30)
        self.addCleanup(plugin.close)
        launcher = (
            "import subprocess, sys, os\n"
            "p = subprocess.Popen([sys.executable, sys.argv[1]], stdin=subprocess.PIPE,\n"
            "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"p.stdin.write({json.dumps(json.dumps(self.payload()))}.encode())\n"
            "p.stdin.close()\n"
            "print(p.pid, flush=True)\n"
            "import time; time.sleep(60)\n"
        )
        env = dict(os.environ, TELEGRAM_WEBHOOK_PORT=str(plugin.port),
                   TELEGRAM_WEBHOOK_TOKEN=TOKEN)
        parent = subprocess.Popen([sys.executable, "-c", launcher, str(SCRIPT)], env=env,
                                  stdout=subprocess.PIPE, text=True)
        assert parent.stdout is not None
        child = int(parent.stdout.readline())
        deadline = time.time() + 15
        while time.time() < deadline and not plugin.requests:
            time.sleep(0.05)
        self.assertTrue(plugin.requests)
        parent.kill()
        parent.wait(timeout=5)
        deadline = time.time() + 6
        while time.time() < deadline and Path(f"/proc/{child}").exists():
            try:
                if Path(f"/proc/{child}/stat").read_text().split()[2] == "Z":
                    break
            except OSError:
                break
            time.sleep(0.1)
        state = ""
        try:
            state = Path(f"/proc/{child}/stat").read_text().split()[2]
        except OSError:
            pass
        self.assertIn(state, ("", "Z"))


if __name__ == "__main__":
    unittest.main()
