#!/usr/bin/env python3
"""Тесты direct_bridge: протокол, имена, кэш, обновление, ошибки, утечки ключей."""

from __future__ import annotations

import json
import logging
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))
sys.path.insert(0, str(HERE))
import direct_bridge as br  # noqa: E402
import direct_store as ds  # noqa: E402
import direct_testkit as tk  # noqa: E402

WAIT_S = 10.0
PROC = """
import sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import direct_bridge, direct_testkit
t = direct_testkit.make_transport(int(sys.argv[3]), sys.argv[4])
direct_bridge.run_process(sys.argv[5:], transport=t)
"""


class Pipe:
    """Файлоподобный вывод моста: строки JSON попадают в очередь."""

    def __init__(self) -> None:
        self.lines: queue.Queue[dict[str, Any]] = queue.Queue()
        self.raw: list[str] = []

    def write(self, text: str) -> int:
        for line in text.splitlines():
            self.raw.append(line)
            self.lines.put(json.loads(line))
        return len(text)

    def flush(self) -> None:
        """Ничего: запись сразу в очередь."""


class LogCatcher(logging.Handler):
    """Собирает журнал моста для поиска секретов."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.texts: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.texts.append(record.getMessage())


class Client:
    """Тестовый «харнес»: гонит запросы в мост, ждёт ответы и уведомления."""

    def __init__(self, bridge: br.Bridge, pipe: Pipe) -> None:
        self.bridge, self.pipe = bridge, pipe
        self.inbox: queue.Queue[str] = queue.Queue()
        self.notes: list[dict[str, Any]] = []
        self.replies: dict[Any, dict[str, Any]] = {}
        self.cond = threading.Condition()
        self.next_id = 1
        self.thread = threading.Thread(target=bridge.serve, args=(self._lines(),), daemon=True)
        self.thread.start()
        threading.Thread(target=self._pump, daemon=True).start()

    def _lines(self) -> Any:
        while True:
            line = self.inbox.get()
            if line == "":
                return
            yield line

    def _pump(self) -> None:
        while True:
            msg = self.pipe.lines.get()
            with self.cond:
                if "id" in msg and ("result" in msg or "error" in msg):
                    self.replies[msg["id"]] = msg
                else:
                    self.notes.append(msg)
                self.cond.notify_all()

    def send(self, method: str, params: dict[str, Any] | None = None, notify: bool = False
             ) -> int | None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        rid = None
        if not notify:
            rid = self.next_id
            self.next_id += 1
            msg["id"] = rid
        self.inbox.put(json.dumps(msg))
        return rid

    def wait(self, rid: int, timeout: float = WAIT_S) -> dict[str, Any]:
        end = time.monotonic() + timeout
        with self.cond:
            while rid not in self.replies:
                left = end - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"нет ответа на {rid}")
                self.cond.wait(left)
            return self.replies[rid]

    def ask(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        rid = self.send(method, params)
        assert rid is not None
        return self.wait(rid)

    def wait_note(self, method: str, since: int = 0, timeout: float = WAIT_S) -> int:
        """Ждёт уведомление; возвращает число уведомлений такого вида."""
        end = time.monotonic() + timeout
        with self.cond:
            while True:
                count = sum(1 for n in self.notes if n.get("method") == method)
                if count > since:
                    return count
                left = end - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"нет уведомления {method}")
                self.cond.wait(left)

    def start(self) -> None:
        self.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        self.send("notifications/initialized", notify=True)

    def call(self, name: str, **args: Any) -> dict[str, Any]:
        reply = self.ask("tools/call", {"name": name, "arguments": args})
        return reply

    def close(self) -> None:
        self.inbox.put("")
        self.thread.join(5)


class Base(unittest.TestCase):
    """Сервис, хранилище с подключением и мост с клиентом."""

    sse = False

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.svc = tk.TestService(self.root / "srv").start()
        self.addCleanup(self.svc.stop)
        self.svc.sse = self.sse
        self.t = self.svc.transport()
        self.store = ds.Store(self.root / "ws", self.root / "lab", transport=self.t)
        self.catcher = LogCatcher()
        logging.getLogger().addHandler(self.catcher)
        self.addCleanup(logging.getLogger().removeHandler, self.catcher)
        self.clients: list[Client] = []

    def connect(self, key: str = "testsvc") -> ds.Connection:
        return tk.make_connection(self.svc, self.store, key)

    def bridge(self, poll_s: float = 0.1) -> Client:
        pipe = Pipe()
        client = Client(br.Bridge(self.store, self.t, pipe, poll_s=poll_s), pipe)
        self.clients.append(client)
        self.addCleanup(client.close)
        self.pipe = pipe
        return client

    def ready_bridge(self) -> Client:
        """Подключение есть, мост запущен, список инструментов уже в кэше."""
        self.connect()
        client = self.bridge()
        client.start()
        client.wait_note("notifications/tools/list_changed")
        return client

    def assert_no_secrets(self, *texts: str) -> None:
        self.assertTrue(self.svc.issued)
        blob = "\n".join(texts)
        for secret in self.svc.issued:
            self.assertNotIn(secret, blob)


class ProtocolTests(Base):
    """initialize, ping, неизвестные методы, пустой список."""

    def test_initialize_is_instant_and_offline(self) -> None:
        self.connect()
        self.svc.stop()  # сети нет: ответ всё равно мгновенный
        client = self.bridge()
        began = time.monotonic()
        reply = client.ask("initialize", {"protocolVersion": "2025-03-26"})
        self.assertLess(time.monotonic() - began, 1.0)
        result = reply["result"]
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": True}})
        self.assertEqual(result["protocolVersion"], "2025-03-26")
        self.assertEqual(result["serverInfo"]["name"], "connect")
        reply = client.ask("initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(reply["result"]["protocolVersion"], br.LATEST_PROTOCOL)

    def test_unknown_methods_and_ping(self) -> None:
        client = self.bridge()
        client.start()
        for method in ("server/discover", "resources/list", "prompts/list", "foo"):
            self.assertEqual(client.ask(method)["error"]["code"], -32601, method)
        self.assertEqual(client.ask("ping")["result"], {})
        self.assertEqual(client.ask("tools/list")["result"], {"tools": []})

    def test_garbage_line_does_not_kill_bridge(self) -> None:
        client = self.bridge()
        client.inbox.put("{not json")
        client.inbox.put("[1, 2]")
        self.assertEqual(client.ask("ping")["result"], {})


class ToolsTests(Base):
    """Имена и содержимое инструментов, кэш, уведомления."""

    def test_names_and_fields(self) -> None:
        client = self.ready_bridge()
        tools = {t["name"]: t for t in client.ask("tools/list")["result"]["tools"]}
        self.assertIn("testsvc__echo", tools)
        echo = tools["testsvc__echo"]
        self.assertEqual(echo["annotations"], {"readOnlyHint": True})
        self.assertEqual(echo["inputSchema"]["type"], "object")
        self.assertEqual(echo["outputSchema"], {"type": "object"})
        self.assertEqual(echo["title"], "Echo")
        odd = [n for n in tools if n.startswith("testsvc__write_item_1_")]
        self.assertEqual(len(odd), 1)
        for name in tools:
            self.assertRegex(name, r"^[A-Za-z0-9_-]{1,50}$")

    def test_public_names_unique_and_short(self) -> None:
        used: set[str] = set()
        names = [br.public_name("k", t, used) for t in
                 ["a.b", "a_b", "a b", "a-b", "x" * 80, "x" * 80 + "y", "é", "ё", "", "plain"]]
        self.assertEqual(len(set(names)), len(names))
        for name in names:
            self.assertRegex(name, r"^[A-Za-z0-9_-]{1,50}$")
        self.assertEqual(br.public_name("k", "plain", set()), "k__plain")
        self.assertEqual(br.public_name("k", "plain", {"k__plain"}).startswith("k__plain"), True)
        long = br.public_name("k", "x" * 80, set())
        self.assertEqual(len(long), br.MAX_NAME_LEN)
        self.assertEqual(br.public_name("k", "x" * 80, set()), long)  # стабильно

    def test_list_from_disk_cache_without_network(self) -> None:
        self.connect()
        self.store.save_tools("testsvc", [{"name": "cached", "inputSchema": {"type": "object"}}])
        self.svc.stop()
        client = self.bridge()
        client.start()
        names = [t["name"] for t in client.ask("tools/list")["result"]["tools"]]
        self.assertEqual(names, ["testsvc__cached"])

    def test_list_changed_when_tools_change(self) -> None:
        client = self.ready_bridge()
        count = client.wait_note("notifications/tools/list_changed", 0)
        self.assertEqual(self.store.load_tools("testsvc")[0]["name"], "echo")
        self.svc.tools = self.svc.tools + [{"name": "extra", "inputSchema": {"type": "object"}}]
        # Обновление по таймеру кэша: вызываем напрямую, как делает фон.
        self.assertTrue(client.bridge.refresh_tools("testsvc"))
        self.assertFalse(client.bridge.refresh_tools("testsvc"))
        names = [t["name"] for t in client.ask("tools/list")["result"]["tools"]]
        self.assertIn("testsvc__extra", names)
        self.assertGreaterEqual(count, 1)

    def test_folder_watch_reports_new_and_removed(self) -> None:
        client = self.bridge()
        client.start()
        seen = 0
        self.connect()
        seen = client.wait_note("notifications/tools/list_changed", seen)
        self.store.delete("testsvc")
        client.wait_note("notifications/tools/list_changed", seen)
        self.assertEqual(client.ask("tools/list")["result"]["tools"], [])

    def test_two_connections_and_shared(self) -> None:
        self.connect("alpha")
        tk.make_connection(self.svc, self.store, "beta", shared=True)
        client = self.bridge()
        client.start()
        end = time.monotonic() + WAIT_S
        names: list[str] = []
        while time.monotonic() < end and len(names) < 8:
            names = [t["name"] for t in client.ask("tools/list")["result"]["tools"]]
            time.sleep(0.1)
        self.assertIn("alpha__echo", names)
        self.assertIn("beta__echo", names)
        self.assertEqual(client.call("beta__echo", text="hi")["result"]["content"][0]["text"],
                         "ok:echo:hi")


class CallTests(Base):
    """Вызовы вверх: JSON, SSE, повторы, параллель, отмена."""

    def test_echo(self) -> None:
        client = self.ready_bridge()
        result = client.call("testsvc__echo", text="привет")["result"]
        self.assertEqual(result["content"][0]["text"], "ok:echo:привет")
        self.assertEqual(client.call("testsvc__nothing")["error"]["code"], -32602)

    def test_parallel_calls(self) -> None:
        client = self.ready_bridge()
        began = time.monotonic()
        ids = [client.send("tools/call", {"name": "testsvc__slow", "arguments": {"seconds": 0.6}})
               for _ in range(6)]
        for rid in ids:
            self.assertFalse(client.wait(rid)["result"].get("isError"))
        self.assertLess(time.monotonic() - began, 2.5)  # не по очереди: 6 x 0.6 = 3.6
        for line in self.pipe.raw:
            json.loads(line)  # строки не перемешались

    def test_401_refreshes_once_and_retries_once(self) -> None:
        client = self.ready_bridge()
        before = self.svc.token_requests.count("refresh_token")
        self.svc.expire_all_access_tokens()
        result = client.call("testsvc__echo", text="a")["result"]
        self.assertEqual(result["content"][0]["text"], "ok:echo:a")
        self.assertEqual(self.svc.token_requests.count("refresh_token"), before + 1)
        self.assertEqual(self.svc.unauthorized, 1)

    def test_lost_session_starts_new_one_once(self) -> None:
        client = self.ready_bridge()
        before = sum(1 for m, _ in self.svc.mcp_log if m == "initialize")
        self.svc.sessions.clear()
        result = client.call("testsvc__echo", text="b")["result"]
        self.assertEqual(result["content"][0]["text"], "ok:echo:b")
        self.assertEqual(sum(1 for m, _ in self.svc.mcp_log if m == "initialize"), before + 1)

    def test_mutating_call_not_repeated_on_network_failure(self) -> None:
        client = self.ready_bridge()
        self.svc.drop_calls = {"write.item/1", "echo"}
        name = [t["name"] for t in client.ask("tools/list")["result"]["tools"]
                if "write_item" in t["name"]][0]
        result = client.call(name)["result"]
        self.assertTrue(result["isError"])
        self.assertIn("not repeated", result["content"][0]["text"])
        self.assertEqual(sum(1 for m, n in self.svc.mcp_log if n == "write.item/1"), 1)
        # Читающий вызов повторяется один раз.
        client.call("testsvc__echo", text="x")
        self.assertEqual(sum(1 for m, n in self.svc.mcp_log if m == "tools/call" and n == "echo"),
                         2)

    def test_cancel_goes_downstream_and_no_reply(self) -> None:
        client = self.ready_bridge()
        rid = client.send("tools/call", {"name": "testsvc__slow", "arguments": {"seconds": 3}})
        time.sleep(0.5)
        client.send("notifications/cancelled", {"requestId": rid}, notify=True)
        end = time.monotonic() + WAIT_S
        while not self.svc.cancelled and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(len(self.svc.cancelled), 1)
        time.sleep(0.3)
        self.assertNotIn(rid, client.replies)
        self.assertEqual(client.ask("ping")["result"], {})

    def test_server_request_inside_sse_gets_method_not_found(self) -> None:
        client = self.ready_bridge()
        result = client.call("testsvc__ask_client")["result"]
        self.assertEqual(result["content"][0]["text"], "replies:1")
        reply = self.svc.client_replies[0]
        self.assertEqual((reply["id"], reply["error"]["code"]), ("srv-1", -32601))
        progress = [n for n in client.notes if n.get("method") == "notifications/progress"]
        self.assertTrue(progress)

    def test_expired_message_once_then_short(self) -> None:
        client = self.ready_bridge()
        self.svc.reject_refresh = True
        self.svc.expire_all_access_tokens()
        first = client.call("testsvc__echo")["result"]
        self.assertTrue(first["isError"])
        text = first["content"][0]["text"]
        self.assertIn("ONCE", text)
        self.assertIn("connect-service", text)
        second = client.call("testsvc__echo")["result"]
        third = client.call("testsvc__echo")["result"]
        for later in (second, third):
            self.assertTrue(later["isError"])
            self.assertIn("already been told", later["content"][0]["text"])
            self.assertNotIn("ONCE", later["content"][0]["text"])
        self.assertEqual(self.svc.token_requests.count("refresh_token"), 1)
        self.assertEqual(self.store.get("testsvc").state, "expired")

    def test_removed_connection(self) -> None:
        client = self.ready_bridge()
        self.store.delete("testsvc")
        result = client.call("testsvc__echo")
        self.assertTrue("error" in result or result["result"]["isError"])


class SseCallTests(CallTests):
    """Те же вызовы, когда сервис отвечает потоком SSE."""

    sse = True


class LeakTests(Base):
    """Учебные ключи не попадают в вывод, журнал, ошибки, argv."""

    def test_no_secrets_anywhere_in_process(self) -> None:
        client = self.ready_bridge()
        conn = self.store.get("testsvc")
        self.svc.reject_refresh = True
        self.svc.expire_all_access_tokens()
        outputs = [json.dumps(client.call("testsvc__echo", text="q")) for _ in range(2)]
        outputs += [json.dumps(client.ask("tools/list"))]
        self.svc.stop()
        outputs += [json.dumps(client.call("testsvc__ask_client"))]
        self.assert_no_secrets("\n".join(self.pipe.raw), "\n".join(self.catcher.texts),
                               *outputs)
        self.assertIn(conn.key, "testsvc")

    def test_exception_texts_have_no_secrets(self) -> None:
        conn = self.connect()
        up = br.Upstream(self.store, "testsvc", self.t)
        self.svc.refresh_status = 500
        self.svc.expire_all_access_tokens()
        texts = []
        for _ in range(2):
            try:
                up.rpc("tools/list", {}, 5, 1_000_000)
            except Exception as error:  # noqa: BLE001
                texts.append(f"{type(error).__name__}: {error}")
        self.assertEqual(len(texts), 2)
        self.assert_no_secrets(*texts, repr(conn))

    def test_real_process_stdout_stderr_and_exit(self) -> None:
        self.connect()
        args = [sys.executable, "-c", PROC, str(HERE / "scripts"), str(HERE), str(self.svc.port),
                str(self.svc.ca.cert), "--workspace", str(self.root / "ws"), "--lab",
                str(self.root / "lab")]
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)

        def send(obj: dict[str, Any]) -> None:
            assert proc.stdin
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()

        begun = time.monotonic()
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert proc.stdout
        first = json.loads(proc.stdout.readline())
        self.assertLess(time.monotonic() - begun, 5)
        self.assertEqual(first["id"], 1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        lines = [first]
        names: list[str] = []
        end = time.monotonic() + WAIT_S
        while time.monotonic() < end and "testsvc__echo" not in names:
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            while True:
                msg = json.loads(proc.stdout.readline())
                lines.append(msg)
                if msg.get("id") == 2:
                    names = [t["name"] for t in msg["result"]["tools"]]
                    break
            time.sleep(0.2)
        self.assertIn("testsvc__echo", names)
        self.svc.reject_refresh = True
        self.svc.expire_all_access_tokens()
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "testsvc__echo", "arguments": {}}})
        while True:
            msg = json.loads(proc.stdout.readline())
            lines.append(msg)
            if msg.get("id") == 3:
                self.assertTrue(msg["result"]["isError"])
                break
        assert proc.stdin and proc.stderr
        proc.stdin.close()  # конец stdin = выход
        self.assertEqual(proc.wait(timeout=10), 0)
        out, err = proc.stdout.read(), proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        self.assert_no_secrets(out, err, json.dumps(lines), " ".join(args))
        self.assertNotIn("Traceback", err)

    def test_heavy_modules_not_loaded_without_connections(self) -> None:
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import direct_bridge, "
                "direct_oauth, direct_store; print('ssl' in sys.modules, "
                "'http.client' in sys.modules)")
        out = subprocess.run([sys.executable, "-c", code, str(HERE / "scripts")],
                             capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(out, ["False", "False"])


if __name__ == "__main__":
    unittest.main()
