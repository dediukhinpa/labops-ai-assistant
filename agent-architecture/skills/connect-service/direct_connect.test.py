#!/usr/bin/env python3
"""Тесты direct_connect.py: выбор пути, полный проход, отказы, отключение, утечки секретов.

Порт, сертификат и страница подменяются объектами в параметрах (``Deps``), сеть - учебным
сервисом из direct_testkit с собственным CA. Настоящий sudo и порт 443 не используются.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))
sys.path.insert(0, str(HERE))

import connect_service as cs  # noqa: E402
import direct_bridge  # noqa: E402
import direct_connect as dc  # noqa: E402
import direct_http  # noqa: E402
import direct_testkit as kit  # noqa: E402
import direct_apps_stub as stub  # noqa: E402
import direct_oauth  # noqa: E402
from direct_store import Connection, Store  # noqa: E402

KEY = "testsvc"
NAME = "Test Service"
CHAT = "4242"
ACCOUNT_URL = "https://chatgpt.com/apps/testsvc/install"
JOIN_S = 15.0


class PortBusy(Exception):
    """Подмена исключения direct_page."""


class NoRight(Exception):
    """Подмена исключения direct_page."""


class FakeListener:
    """Слушающий сокет: помнит, закрыт ли."""

    def __init__(self, port: FakePort) -> None:
        self.port = port
        self.closed = False

    def close(self) -> None:
        """Закрывает и освобождает порт."""
        self.closed = True
        self.port.open.discard(self)


class FakePort:
    """Порт 443: один владелец за раз."""

    def __init__(self) -> None:
        self.open: set[FakeListener] = set()
        self.made: list[FakeListener] = []
        self.fail: Exception | None = None

    def open_port(self) -> FakeListener:
        """Как direct_page.open_port: занят - PortBusy."""
        if self.fail is not None:
            raise self.fail
        if self.open:
            raise PortBusy()
        listener = FakeListener(self)
        self.open.add(listener)
        self.made.append(listener)
        return listener


class FakePage:
    """Страница возврата: запросы приходят из очереди теста."""

    def __init__(self) -> None:
        self.requests: queue.Queue[dict[str, list[str]]] = queue.Queue()
        self.abort = threading.Event()
        self.timeout = threading.Event()
        self.results: list[tuple[bool, bool]] = []
        self.deadlines: list[float] = []  # сколько секунд ожидания передали странице

    def serve_once(self, listener: Any, cert: Any, path: str, handler: Any,
                   deadline: float) -> str:
        """Как direct_page.serve_once: ждёт верного возврата, abort - как SIGTERM."""
        self.deadlines.append(deadline - time.monotonic())
        while True:
            try:
                params = self.requests.get(timeout=0.02)
            except queue.Empty:
                if self.abort.is_set():
                    raise SystemExit(1) from None
                if self.timeout.is_set():
                    return "timeout"
                continue
            done, ok = handler(params)
            self.results.append((done, ok))
            if done:
                return "done"


class FakeChild:
    """Сторож в потоке."""

    def __init__(self, thread: threading.Thread) -> None:
        self.thread = thread
        self.killed = False

    def kill_group(self) -> None:
        """Подмена: просто отмечаем."""
        self.killed = True


class TickClock(cs.Clock):
    """Часы без ожидания: паузы запоминаются."""

    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        """Время."""
        return self.t

    def sleep(self, seconds: float) -> None:
        """Пауза без ожидания."""
        self.sleeps.append(seconds)
        self.t += seconds


class FakeBackend:
    """Прежний бэкенд: ответы задаются тестом."""

    def __init__(self, name: str = "codex", status: str = "found",
                 connected: bool = False, link_status: str = "pending") -> None:
        self.name = name
        self.status = status
        self.connected = connected
        self.link_status = link_status
        self.resolve_error = False
        self.calls: list[str] = []

    def resolve(self, query: str, url: str | None) -> cs.Resolution:
        """Поиск."""
        self.calls.append("resolve")
        if self.resolve_error:
            raise cs.BackendError("бэкенд упал")
        svc = cs.Service("legacy-id", NAME, "dev", "desc", {"app_ids": ["a"]})
        if self.status in ("found", "connected"):
            return cs.Resolution(self.status, svc)
        return cs.Resolution(self.status, None, note="нет")

    def start_link(self, service: cs.Service, url: str | None) -> cs.LinkResult:
        """Ссылка прежнего пути."""
        self.calls.append("start_link")
        if self.link_status == "pending":
            return cs.LinkResult("pending", ACCOUNT_URL)
        return cs.LinkResult(self.link_status, note="нельзя")

    def is_connected(self, service: cs.Service) -> bool:
        """Подключено ли."""
        self.calls.append("is_connected")
        return self.connected

    def other_agents(self, own_id: str) -> list[str]:
        """Общий вход."""
        return []


def make_args(**kw: Any) -> argparse.Namespace:
    """Аргументы link."""
    base = {"name": NAME, "url": None, "chat_id": CHAT, "no_watch": False, "account": False,
            "command": "link"}
    base.update(kw)
    return argparse.Namespace(**base)


class LogCatcher(logging.Handler):
    """Собирает тексты всех записей журнала."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.texts: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Запоминает готовое сообщение."""
        self.texts.append(record.getMessage())


class Env(unittest.TestCase):
    """Каталоги, учебный сервис, подмены порта и страницы."""

    harness = "codex"

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dc-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lab = self.tmp / "lab"
        self.ws = self.lab / "agent"
        self.ws.mkdir(parents=True)
        (self.lab / "other").mkdir()
        (self.lab / "other" / ".claude").mkdir()
        self.svc = kit.TestService(self.tmp / "svc").start()
        self.addCleanup(self.svc.stop)
        self.helper = self.tmp / "helper"
        self.helper.write_text("x")
        self.port = FakePort()
        self.page = FakePage()
        self.clock = TickClock()
        self.threads: list[threading.Thread] = []
        self.thread_errors: list[BaseException] = []
        self.cert_calls: list[bool] = []
        self.alarms: list[str | float] = []  # arm_deadline(секунды) и "disarm" по порядку
        self.deliveries: list[tuple[str, str, bool | None]] = []
        self.delivery_override: Any = None
        env = {"AGENT_WORKSPACE": str(self.ws), "AGENT_ID": "agent",
               "CLAUDE_LAB": str(self.lab)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        spawn = mock.patch.object(cs, "spawn_watcher")
        self.legacy_spawn = spawn.start()
        self.addCleanup(spawn.stop)
        self.catcher = LogCatcher()
        logging.getLogger().addHandler(self.catcher)
        self.addCleanup(logging.getLogger().removeHandler, self.catcher)
        patch_pause = mock.patch.object(dc, "TOOLS_RETRY_PAUSE_S", 0.0)
        patch_pause.start()
        self.addCleanup(patch_pause.stop)
        self.stdout_text: list[str] = []
        self.ctx = self.make_ctx()

    def make_ctx(self, **kw: Any) -> dc.Ctx:
        """Окружение прямого пути с подменами."""
        opts: dict[str, Any] = {
            "workspace": self.ws, "lab": self.lab, "agent_id": "agent",
            "env": {dc.ENV_BRIDGE: "1"}, "helper": self.helper,
            "catalog": [self.svc.entry(KEY)], "transport": self.svc.transport(),
            "clock": self.clock, "spawner": self.thread_spawner, "ready_wait_s": 20.0,
            "tools_budget_s": 20.0, "claude_pause_s": 5.0,
            "terminate": lambda pid: self.page.abort.set()}
        opts.update(kw)
        return dc.Ctx(**opts)

    def deps(self) -> dc.Deps:
        """Подмены порта, сертификата и страницы."""
        def cert(listener: Any, tls_dir: Path, require_hostname: bool = False) -> Any:
            self.cert_calls.append(require_hostname)
            return SimpleNamespace(host="agent.test", cert="c", key="k")
        return dc.Deps(self.port.open_port, cert, self.page.serve_once,
                       self.alarms.append, lambda: self.alarms.append("disarm"), self.harness,
                       self.delivery_override)

    def thread_spawner(self, ctx: dc.Ctx, key: str, chat: str, write_fd: int,
                       log: Path) -> FakeChild:
        """Сторож в потоке вместо отдельного процесса; pipe настоящий."""
        def run() -> None:
            try:
                dc.run_child(ctx, self.deps(), key, chat, write_fd)
            except BaseException as error:  # noqa: BLE001
                self.thread_errors.append(error)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)
        return FakeChild(thread)

    def join_threads(self) -> None:
        """Ждёт конца всех сторожей."""
        for thread in self.threads:
            thread.join(JOIN_S)
            self.assertFalse(thread.is_alive(), "сторож не завершился")

    def link(self, backend: Any = None, ctx: dc.Ctx | None = None, **kw: Any) -> dict[str, Any]:
        """Один вызов link."""
        backend = backend or FakeBackend(self.harness)
        return dc.link(make_args(**kw), backend, cs.legacy_link, ctx or self.ctx)

    def human_returns(self, url: str, **tweak: Any) -> None:
        """Человек нажал «Разрешить»: возврат идёт на страницу."""
        back = self.svc.approve(url)
        params = {k: v for k, v in parse_qs(urlsplit(back).query).items()}
        params.update({k: [v] for k, v in tweak.items()})
        self.page.requests.put(params)

    def inbox(self) -> list[dict[str, Any]]:
        """Файлы очереди codex."""
        folder = self.ws / cs.INBOX_SUBDIR
        if not folder.is_dir():
            return []
        return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))]

    def assert_closed(self) -> None:
        """Порт закрыт, процессов нет, состояния нет."""
        self.join_threads()
        self.assertEqual(self.port.open, set())
        self.assertTrue(all(item.closed for item in self.port.made))
        paths = cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY)
        self.assertFalse(paths.state.exists())
        self.assertFalse(cs.watcher_running(paths.lock))
        self.assertEqual(self.thread_errors, [])

    def leak_scan(self, outputs: list[str], allowed_key: str = KEY) -> None:
        """Учебные ключи и коды не встречаются нигде, кроме файла подключения и регистраций."""
        secrets = [s for s in self.svc.issued if s]
        self.assertTrue(secrets)
        blobs = [(f"вывод {i}", text) for i, text in enumerate(outputs)]
        blobs += [("журнал", "\n".join(self.catcher.texts))]
        allowed = {self.ws / "secrets" / "connect-direct" / f"{allowed_key}.json",
                   self.lab / "shared" / "secrets" / "connect-direct" / f"{allowed_key}.json"}
        for base in (self.ws, self.lab):
            for path in base.rglob("*"):
                if not path.is_file() or path in allowed:
                    continue
                if "clients" in path.parts:
                    continue
                blobs.append((str(path), path.read_text(errors="replace")))
        for where, text in blobs:
            for secret in secrets:
                self.assertNotIn(secret, text, where)


# --- выбор пути ---------------------------------------------------------------------------
class PathChoiceTests(Env):
    def check_account(self, out: dict[str, Any], reason: str) -> None:
        self.assertEqual(out["status"], "pending")
        self.assertEqual(out["url"], ACCOUNT_URL)
        self.assertEqual(out["path"], "account")
        self.assertEqual(out["direct_unavailable"], reason)

    def test_unsupported_not_in_catalog(self) -> None:
        backend = FakeBackend()
        out = self.link(backend, name="Other Thing")
        self.check_account(out, "unsupported")

    def test_unsupported_with_url(self) -> None:
        self.check_account(self.link(url="https://x.example/mcp"), "unsupported")

    def test_unsupported_no_watch(self) -> None:
        out = self.link(no_watch=True)
        self.assertEqual(out["direct_unavailable"], "unsupported")

    def test_off(self) -> None:
        ctx = self.make_ctx(env={dc.ENV_BRIDGE: "1", dc.ENV_SWITCH: "off"})
        self.check_account(self.link(ctx=ctx), "off")

    def test_no_bridge_label(self) -> None:
        self.check_account(self.link(ctx=self.make_ctx(env={})), "no_bridge")

    def test_no_workspace(self) -> None:
        self.check_account(self.link(ctx=self.make_ctx(workspace=None)), "no_bridge")

    def test_no_right_when_helper_missing(self) -> None:
        ctx = self.make_ctx(helper=self.tmp / "absent")
        self.check_account(self.link(ctx=ctx), "no_right")

    def test_requested_account_flag(self) -> None:
        out = self.link(account=True)
        self.check_account(out, "requested")
        self.assertEqual(self.port.made, [])

    def test_busy(self) -> None:
        self.port.open.add(FakeListener(self.port))  # 443 занят кем-то
        self.check_account(self.link(), "busy")
        self.assert_closed_after_busy()

    def assert_closed_after_busy(self) -> None:
        self.join_threads()
        self.assertFalse(cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY).state.exists())

    def test_no_right_from_page(self) -> None:
        self.port.fail = NoRight()
        self.check_account(self.link(), "no_right")

    def test_port_error(self) -> None:
        self.port.fail = RuntimeError("x")
        self.check_account(self.link(), "error")

    def test_cert(self) -> None:
        def broken(listener: Any, tls_dir: Path, require_hostname: bool = False) -> Any:
            raise RuntimeError("acme")
        with mock.patch.object(self, "deps", return_value=dc.Deps(
                self.port.open_port, broken, self.page.serve_once, lambda s: None,
                lambda: None, "codex")):
            out = self.link()
        self.check_account(out, "cert")
        self.assert_closed()

    def test_service_metadata_rejected(self) -> None:
        self.svc.meta_patch = {"issuer": "https://evil.test"}
        out = self.link()
        self.check_account(out, "service")
        self.assert_closed()

    def test_timeout_parent_kills_child(self) -> None:
        procs: list[subprocess.Popen[bytes]] = []

        def silent(ctx: dc.Ctx, key: str, chat: str, write_fd: int, log: Path) -> dc.ChildProc:
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                    start_new_session=True, pass_fds=(write_fd,),
                                    stdin=subprocess.DEVNULL)
            os.close(write_fd)
            procs.append(proc)
            return dc.ChildProc(proc)

        ctx = self.make_ctx(spawner=silent, ready_wait_s=0.5)
        out = self.link(ctx=ctx)
        self.check_account(out, "timeout")
        self.assertIsNotNone(procs[0].poll(), "процесс должен быть убит")
        with self.assertRaises(ProcessLookupError):
            os.killpg(procs[0].pid, 0)

    def test_child_dies_without_report(self) -> None:
        def dying(ctx: dc.Ctx, key: str, chat: str, write_fd: int, log: Path) -> FakeChild:
            os.close(write_fd)
            return FakeChild(threading.Thread())

        ctx = self.make_ctx(spawner=dying)
        self.check_account(self.link(ctx=ctx), "error")

    def test_spawn_failure(self) -> None:
        def broken(ctx: dc.Ctx, key: str, chat: str, write_fd: int, log: Path) -> Any:
            os.close(write_fd)
            raise OSError("no fork")

        self.check_account(self.link(ctx=self.make_ctx(spawner=broken)), "error")

    def test_bad_ready_url_rejected(self) -> None:
        def liar(ctx: dc.Ctx, key: str, chat: str, write_fd: int, log: Path) -> FakeChild:
            os.write(write_fd, json.dumps(
                {"ok": True, "url": "https://evil.example/x", "started": 1}).encode() + b"\n")
            os.close(write_fd)
            return FakeChild(threading.Thread())

        self.check_account(self.link(ctx=self.make_ctx(spawner=liar)), "error")

    def test_legacy_connected_no_direct_field(self) -> None:
        backend = FakeBackend(status="connected")
        out = self.link(backend)
        self.assertEqual(out["status"], "connected")
        self.assertEqual(out["path"], "account")
        self.assertNotIn("direct_unavailable", out)
        self.assertEqual(self.port.made, [])

    def test_codex_found_but_installed_means_connected(self) -> None:
        backend = FakeBackend("codex", "found", connected=True)
        out = self.link(backend)
        self.assertEqual((out["status"], out["path"]), ("connected", "account"))
        self.assertNotIn("start_link", backend.calls)

    def test_legacy_failure_does_not_block_direct(self) -> None:
        backend = FakeBackend()
        backend.resolve_error = True
        out = self.link(backend)
        self.assertEqual((out["status"], out["path"]), ("pending", "direct"))
        self.page.requests.put({"state": ["nope"]})
        self.page.timeout.set()
        self.join_threads()

    def test_active_direct_connected_without_asking_backend(self) -> None:
        kit.make_connection(self.svc, Store(self.ws, self.lab), KEY)
        backend = FakeBackend()
        out = self.link(backend)
        self.assertEqual((out["status"], out["path"]), ("connected", "direct"))
        self.assertFalse(out["shared_login"])
        self.assertEqual(backend.calls, [])

    def test_shared_active_direct_counts(self) -> None:
        kit.make_connection(self.svc, Store(self.ws, self.lab), KEY, shared=True)
        out = self.link()
        self.assertEqual((out["status"], out["path"]), ("connected", "direct"))

    def test_busy_and_legacy_unavailable_gives_note(self) -> None:
        self.port.open.add(FakeListener(self.port))
        backend = FakeBackend(link_status="unavailable")
        out = self.link(backend)
        self.assertEqual(out["status"], "unavailable")
        self.assertEqual(out["direct_unavailable"], "busy")
        self.assertIn("позже", out["note"])

    def test_busy_and_legacy_raises_gives_note(self) -> None:
        self.port.open.add(FakeListener(self.port))
        backend = FakeBackend()
        backend.resolve_error = True
        out = self.link(backend)
        self.assertEqual((out["status"], out["direct_unavailable"]), ("unavailable", "busy"))
        self.assertIn("позже", out["note"])

    def test_non_busy_legacy_error_propagates(self) -> None:
        self.port.fail = NoRight()
        backend = FakeBackend()
        backend.resolve_error = True
        with self.assertRaises(cs.BackendError):
            self.link(backend)

    def test_exact_name_and_alias_only(self) -> None:
        entry = self.svc.entry(KEY)
        entry["aliases"] = ["тестовый сервис"]
        ctx = self.make_ctx(catalog=[entry])
        self.assertIsNotNone(dc.find_entry("test-service", ctx))
        self.assertIsNotNone(dc.find_entry("Тестовый Сервис", ctx))
        self.assertIsNone(dc.find_entry("Test", ctx))
        self.assertIsNone(dc.find_entry("", ctx))

    def test_similar_result_has_no_path_fields(self) -> None:
        out = self.link(FakeBackend(status="not_found"), name="Other Thing")
        self.assertNotIn("path", out)
        self.assertNotIn("direct_unavailable", out)


# --- полный проход ------------------------------------------------------------------------
class FullPassTests(Env):
    def test_codex_full_pass_to_inbox_file(self) -> None:
        outputs: list[str] = []
        out = self.link()
        # В ссылке для человека client_id открыт по замыслу OAuth: остальной вывод проверяем.
        outputs.append(json.dumps({**out, "url": None}))
        self.assertEqual((out["status"], out["path"], out["watching"]), ("pending", "direct", True))
        self.assertFalse(out["shared_login"])
        self.assertEqual(out["other_agents"], [])
        self.assertTrue(out["url"].startswith("https://mcp.test/authorize"))
        self.assertNotIn("direct_unavailable", out)
        self.assertEqual(self.cert_calls, [False])
        self.assertEqual(len(self.port.open), 1)  # порт открыт, пока ждём человека
        state = json.loads(cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY).state.read_text())
        self.assertEqual(state["url"], out["url"])
        self.assertEqual(state["chats"], [CHAT])
        mode = cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY).state.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        self.human_returns(out["url"])
        self.assert_closed()
        files = self.inbox()
        self.assertEqual(len(files), 1)
        item = files[0]
        self.assertEqual(item["chat_id"], CHAT)
        self.assertTrue(item["refresh_tools"])
        self.assertIn("is now connected", item["text"])
        self.assertIn(f"{KEY}__", item["text"])
        conn = Store(self.ws, self.lab).get(KEY)
        self.assertEqual((conn.state, conn.shared), ("active", False))
        self.assertIsNotNone(Store(self.ws, self.lab).load_tools(KEY))
        self.assertEqual(self.port.made[0].closed, True)
        mode = (self.ws / "secrets" / "connect-direct" / f"{KEY}.json").stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        outputs.append(json.dumps(item))
        self.leak_scan(outputs)

    def test_redirect_uri_uses_certificate_host(self) -> None:
        out = self.link()
        query = parse_qs(urlsplit(out["url"]).query)
        self.assertEqual(query["redirect_uri"], ["https://agent.test/connect/callback"])
        self.assertEqual(query["resource"], [self.svc.resource])
        self.page.timeout.set()
        self.join_threads()

    def test_require_hostname_passed_from_catalog(self) -> None:
        entry = self.svc.entry(KEY)
        entry["direct"]["needs_hostname"] = True
        out = self.link(ctx=self.make_ctx(catalog=[entry]))
        self.assertEqual(out["path"], "direct")
        self.assertEqual(self.cert_calls, [True])
        self.page.timeout.set()
        self.join_threads()

    def test_claude_full_pass_no_panel_commands_and_pause(self) -> None:
        self.harness = "claude"
        posted: list[tuple[str, str]] = []
        pane = mock.Mock()
        inner = cs.ClaudeDelivery(pane, self.clock, lambda t, c: posted.append((t, c)) or True)
        self.delivery_override = dc.ClaudeDirectDelivery(inner, 5.0, self.clock)
        out = self.link(FakeBackend("claude"))
        self.human_returns(out["url"])
        self.assert_closed()
        self.assertEqual(len(posted), 1)
        text, chat = posted[0]
        self.assertEqual(chat, CHAT)
        self.assertIn("is now connected", text)
        self.assertIn(f"{KEY}__", text)
        self.assertNotIn("NOT refreshed", text)
        self.assertIn(5.0, self.clock.sleeps)
        pane.send_line.assert_not_called()
        pane.clean_idle.assert_not_called()

    def test_port_is_closed_before_result_delivery(self) -> None:
        seen: list[int] = []

        class Spy:
            def send(inner, outcome: str, service: Any, chat: str, **kw: Any) -> bool:
                seen.append(len(self.port.open))
                return True

        self.delivery_override = Spy()
        out = self.link()
        self.human_returns(out["url"])
        self.join_threads()
        self.assertEqual(seen, [0])

    def test_decline(self) -> None:
        out = self.link()
        back = self.svc.approve(out["url"])
        state = parse_qs(urlsplit(back).query)["state"][0]
        self.page.requests.put({"error": ["access_denied"], "state": [state],
                                "iss": [self.svc.issuer]})
        self.assert_closed()
        self.assertEqual(len(self.inbox()), 1)
        text = self.inbox()[0]["text"]
        self.assertIn("declined", text)
        self.assertFalse(self.inbox()[0]["refresh_tools"])
        self.assertIsNone(Store(self.ws, self.lab).get(KEY))

    def test_foreign_state_and_noise_keep_waiting(self) -> None:
        out = self.link()
        self.page.requests.put({"state": ["alien"], "code": ["x"]})
        self.page.requests.put({})
        self.page.requests.put({"state": ["a"], "state2": ["b"]})
        time.sleep(0.3)
        self.assertEqual(len(self.port.open), 1)
        self.assertEqual(self.inbox(), [])
        self.assertTrue(all(r == (False, False) for r in self.page.results))
        self.human_returns(out["url"])
        self.assert_closed()
        self.assertIn("is now connected", self.inbox()[0]["text"])

    def test_correct_state_but_bad_callback_ends_with_error(self) -> None:
        out = self.link()
        self.human_returns(out["url"], iss="https://evil.test")
        self.assert_closed()
        self.assertIn("could not be confirmed", self.inbox()[0]["text"])
        self.assertIsNone(Store(self.ws, self.lab).get(KEY))

    def test_exchange_failure_no_key_no_file(self) -> None:
        self.svc.reject_refresh = True
        out = self.link()
        with mock.patch.object(dc.direct_oauth, "exchange", side_effect=direct_http.NetError("x")):
            self.human_returns(out["url"])
            self.assert_closed()
        self.assertIn("could not be confirmed", self.inbox()[0]["text"])
        self.assertIsNone(Store(self.ws, self.lab).get(KEY))
        self.assertEqual(self.svc.revoked, [])

    def test_stale_state_of_killed_watcher_is_dropped(self) -> None:
        """Пока новый сторож готовится, ссылки и pid убитого предшественника уже нет."""
        paths = cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY)
        paths.state.parent.mkdir(parents=True, exist_ok=True)
        cs.write_state(paths.state, {"url": "https://dead.test/x", "chats": ["1"],
                                     "started": 1.0, "pid": 999999, "path": "direct"})
        seen: list[dict[str, Any]] = []
        real = dc.prepare

        def spy(*args: Any) -> Any:
            seen.append(cs.read_state(paths.state))
            return real(*args)

        with mock.patch.object(dc, "prepare", spy):
            out = self.link()
        self.assertEqual(out["path"], "direct")
        self.assertEqual(seen, [{}])

    def test_unverified_key_never_touches_disk(self) -> None:
        """Пока новый ключ не проверен, его нет ни в одном файле агента и роя."""
        out, leaked = self.link(), []
        real = direct_bridge.Bridge.refresh_tools

        def spy(bridge: Any, key: str) -> bool:
            token = bridge.store.access_token(key).encode()
            for root in (self.ws, self.lab):
                leaked.extend(p for p in root.rglob("*") if p.is_file()
                              and token in p.read_bytes())
            return bool(real(bridge, key))

        with mock.patch.object(direct_bridge.Bridge, "refresh_tools", spy):
            self.human_returns(out["url"])
            self.assert_closed()
        self.assertEqual(leaked, [])
        self.assertIsNotNone(Store(self.ws, self.lab).get(KEY))

    def test_tools_list_failure_revokes_and_deletes(self) -> None:
        out = self.link()
        with mock.patch.object(direct_bridge.Bridge, "refresh_tools",
                               side_effect=direct_bridge.UpstreamError("x")) as refresh:
            self.human_returns(out["url"])
            self.assert_closed()
        self.assertEqual(refresh.call_count, dc.TOOLS_ATTEMPTS)
        self.assertGreaterEqual(len(self.svc.revoked), 1)
        self.assertIsNone(Store(self.ws, self.lab).get(KEY))
        item = self.inbox()[0]
        self.assertFalse(item["refresh_tools"])
        self.assertIn("could not be confirmed", item["text"])
        self.leak_scan([json.dumps(item)])

    def test_tools_list_retries_then_succeeds(self) -> None:
        out = self.link()
        real = direct_bridge.Bridge.refresh_tools
        calls = {"n": 0}

        def flaky(bridge: Any, key: str) -> bool:
            calls["n"] += 1
            if calls["n"] < 3:
                raise direct_bridge.UpstreamError("x")
            return real(bridge, key)

        with mock.patch.object(direct_bridge.Bridge, "refresh_tools", flaky):
            self.human_returns(out["url"])
            self.assert_closed()
        self.assertEqual(calls["n"], 3)
        self.assertIsNotNone(Store(self.ws, self.lab).get(KEY))

    def test_tools_budget_is_bounded(self) -> None:
        out = self.link()
        ctx_budget = 0.3
        self.ctx.tools_budget_s = ctx_budget

        def hang(bridge: Any, key: str) -> bool:
            time.sleep(5)
            return True

        with mock.patch.object(direct_bridge.Bridge, "refresh_tools", hang):
            started = time.monotonic()
            self.human_returns(out["url"])
            self.assert_closed()
        self.assertLess(time.monotonic() - started, 4.0)
        self.assertIsNone(Store(self.ws, self.lab).get(KEY))
        self.assertGreaterEqual(len(self.svc.revoked), 1)

    def test_failure_keeps_old_expired_record(self) -> None:
        store = Store(self.ws, self.lab)
        kit.make_connection(self.svc, store, KEY)
        conn = store.get(KEY)
        conn.state, conn.access_token = "expired", ""
        store.save(conn)
        before = (self.ws / "secrets" / "connect-direct" / f"{KEY}.json").read_bytes()
        out = self.link()
        self.assertEqual(out["path"], "direct")  # истёкшее не считается подключением
        with mock.patch.object(direct_bridge.Bridge, "refresh_tools",
                               side_effect=direct_bridge.UpstreamError("x")):
            self.human_returns(out["url"])
            self.assert_closed()
        after = (self.ws / "secrets" / "connect-direct" / f"{KEY}.json").read_bytes()
        self.assertEqual(before, after)

    def test_expired_shared_replaced_in_shared(self) -> None:
        store = Store(self.ws, self.lab)
        kit.make_connection(self.svc, store, KEY, shared=True)
        conn = store.get(KEY)
        conn.state, conn.access_token = "expired", ""
        store.save(conn, shared=True)
        out = self.link()
        self.assertEqual(out["path"], "direct")
        self.human_returns(out["url"])
        self.assert_closed()
        fresh = store.get(KEY)
        self.assertEqual((fresh.state, fresh.shared), ("active", True))
        self.assertFalse((self.ws / "secrets" / "connect-direct" / f"{KEY}.json").exists())

    def test_new_connection_goes_to_own_folder(self) -> None:
        out = self.link()
        self.human_returns(out["url"])
        self.assert_closed()
        self.assertTrue((self.ws / "secrets" / "connect-direct" / f"{KEY}.json").exists())
        self.assertFalse((self.lab / "shared" / "secrets" / "connect-direct"
                          / f"{KEY}.json").exists())

    def test_timeout_outcome_texts(self) -> None:
        out = self.link()
        self.assertEqual(out["path"], "direct")
        self.page.timeout.set()
        self.assert_closed()
        text = self.inbox()[0]["text"]
        self.assertIn("did not finish within 30 minutes", text)
        self.assertIn("--account", text)
        self.assertIn("ChatGPT", text)
        self.assertIn("Do NOT send a second link", text)

    def test_deadlines_are_passed_as_documented(self) -> None:
        """Предел ожидания 30 минут, аварийный SIGALRM - на 120 с позже; подготовка - 60 с (Т2, Т6)."""
        self.assertEqual(dc.READY_WAIT_S, 60.0)
        self.assertEqual(dc.Ctx.from_env().ready_wait_s, 60.0)
        out = self.link()
        self.human_returns(out["url"])
        self.assert_closed()
        self.assertEqual(len(self.page.deadlines), 1)
        self.assertAlmostEqual(self.page.deadlines[0], 30 * 60, delta=5)
        # подготовка (ready_wait_s=20 в тесте) + 120; снять; ожидание 1800 + 120; снять
        self.assertEqual(self.alarms, [20.0 + 120.0, "disarm", 1800.0 + 120.0, "disarm"])

    def test_timeout_forgets_registration_so_next_link_registers_again(self) -> None:
        """После тишины регистрация клиента забывается: следующая ссылка зарегистрирует заново (И3)."""
        store = Store(self.ws, self.lab)
        out = self.link()
        redirect = "https://agent.test" + dc.CALLBACK_PATH
        self.assertIsNotNone(store.load_client(KEY, redirect))
        self.page.timeout.set()
        self.assert_closed()
        self.assertIsNone(store.load_client(KEY, redirect))
        self.assertIsNotNone(out)

    def test_done_keeps_registration(self) -> None:
        store = Store(self.ws, self.lab)
        out = self.link()
        self.human_returns(out["url"])
        self.assert_closed()
        self.assertIsNotNone(store.load_client(KEY, "https://agent.test" + dc.CALLBACK_PATH))

    def test_second_link_same_service_same_url_both_chats_notified(self) -> None:
        first = self.link()
        second = self.link(chat_id="777")
        self.assertEqual(first["url"], second["url"])
        self.assertEqual(len(self.port.made), 1)
        self.assertEqual(len(self.threads), 1)
        state = json.loads(cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY).state.read_text())
        self.assertEqual(state["chats"], [CHAT, "777"])
        self.human_returns(first["url"])
        self.assert_closed()
        files = self.inbox()
        self.assertEqual(sorted(f["chat_id"] for f in files), ["4242", "777"])
        self.assertEqual(sum(1 for f in files if f["refresh_tools"]), 1)

    def test_other_service_while_waiting_goes_account(self) -> None:
        first = self.link()
        other = kit.TestService(self.tmp / "svc2", host="other.test").start()
        self.addCleanup(other.stop)
        entry = other.entry("othersvc")
        entry["name"] = "Other Service"
        ctx = self.make_ctx(catalog=[self.svc.entry(KEY), entry],
                            transport=self.svc.transport())
        out = self.link(ctx=ctx, name="Other Service")
        self.assertEqual((out["path"], out["direct_unavailable"]), ("account", "busy"))
        self.assertEqual(len(self.port.made), 1)
        self.human_returns(first["url"])
        self.assert_closed()

    def test_sigterm_closes_port_and_removes_state_without_message(self) -> None:
        self.link()
        self.page.abort.set()
        self.join_threads()
        self.assertEqual(self.port.open, set())
        self.assertFalse(cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY).state.exists())
        self.assertEqual(self.inbox(), [])

    def test_account_flag_stops_live_direct_watcher_quietly(self) -> None:
        first = self.link()
        self.assertEqual(first["path"], "direct")
        out = self.link(account=True)
        self.assertEqual((out["path"], out["direct_unavailable"]), ("account", "requested"))
        self.assertEqual(out["url"], ACCOUNT_URL)
        # Ответ вернулся только после остановки прямого сторожа: двух живых ссылок нет.
        paths = cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY)
        self.assertFalse(cs.watcher_running(paths.lock))
        self.assertEqual(self.port.open, set())
        self.join_threads()
        self.assertEqual(self.inbox(), [])  # без сообщения в чат
        self.assertFalse(cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY).state.exists())

    def test_account_flag_when_already_connected_direct(self) -> None:
        kit.make_connection(self.svc, Store(self.ws, self.lab), KEY)
        out = self.link(account=True)
        self.assertEqual((out["status"], out["path"]), ("connected", "direct"))

    def test_account_flag_when_connected_by_account(self) -> None:
        out = self.link(FakeBackend(status="connected"), account=True)
        self.assertEqual((out["status"], out["path"]), ("connected", "account"))
        self.assertNotIn("direct_unavailable", out)

    def test_real_watcher_state_pid_used_for_termination(self) -> None:
        self.link()
        paths = cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY)
        killed: list[int] = []
        ctx = self.make_ctx(terminate=lambda pid: (killed.append(pid), self.page.abort.set()))
        dc.stop_watcher(dc.make_plan(NAME, None, True, False, ctx), ctx)
        self.assertEqual(killed, [os.getpid()])
        self.join_threads()
        self.assertFalse(paths.state.exists())


class RealPageTests(Env):
    """Настоящая direct_page.serve_once на 127.0.0.1:0 с учебным сертификатом."""

    def setUp(self) -> None:
        super().setUp()
        import socket
        import ssl
        import direct_page
        self.page_mod = direct_page
        self.ssl = ssl
        cert, key = self.svc.ca.issue(["callback.test"], prefix="cb")
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.addCleanup(self.listener.close)
        self.cb_port = self.listener.getsockname()[1]
        self.cert = SimpleNamespace(host=f"127.0.0.1:{self.cb_port}", cert=cert, key=key)
        self.client_ctx = ssl.create_default_context(cafile=str(self.svc.ca.cert))

    def deps(self) -> dc.Deps:
        return dc.Deps(lambda: self.listener, lambda *a, **k: self.cert,
                       self.page_mod.serve_once, lambda s: None, lambda: None, "codex")

    def get(self, url: str) -> tuple[int, bytes]:
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(url, context=self.client_ctx, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def test_full_pass_over_real_https_page(self) -> None:
        out = self.link()
        self.assertEqual(out["path"], "direct")
        base = f"https://127.0.0.1:{self.cb_port}"
        self.assertEqual(self.get(base + "/connect/callback?state=alien&code=zzz")[0], 404)
        self.assertEqual(self.get(base + "/other")[0], 404)
        self.assertEqual(self.get(self.svc.approve(out["url"]))[0], 200)
        self.join_threads()
        self.assertEqual(self.thread_errors, [])
        self.assertEqual(len(self.inbox()), 1)
        self.assertIn("is now connected", self.inbox()[0]["text"])
        self.assertIsNotNone(Store(self.ws, self.lab).get(KEY))
        self.assertEqual(self.listener.fileno(), -1)  # порт закрыт
        with self.assertRaises(OSError):
            import socket
            socket.create_connection(("127.0.0.1", self.cb_port), timeout=2)
        self.leak_scan([json.dumps({**out, "url": None}), json.dumps(self.inbox())])


# --- тексты итога -------------------------------------------------------------------------
class TextTests(unittest.TestCase):
    def service(self, harness: str) -> cs.Service:
        return cs.Service("notion", "Notion", ref={
            "direct": True, "key": "notion",
            "fallback": cs.DIRECT_FALLBACK_NAMES[harness]})

    def test_connected_has_tool_hint(self) -> None:
        for harness in ("codex", "claude"):
            text = cs.agent_text("connected", self.service(harness), True)
            self.assertIn("notion__", text)
            self.assertIn("connect", text)

    def test_timeout_and_error_offer_fallback_per_harness(self) -> None:
        for harness, name in (("codex", "ChatGPT"), ("claude", "claude.ai")):
            for outcome in ("timeout", "error"):
                text = cs.agent_text(outcome, self.service(harness), False)
                self.assertIn(name, text, (harness, outcome))
                self.assertIn("--account", text)
                self.assertIn("Do NOT send a second link", text)
                self.assertNotIn("https://", text)

    def test_declined_is_short_and_not_pushy(self) -> None:
        text = cs.agent_text("declined", self.service("claude"), False)
        self.assertIn("declined", text)
        self.assertIn("Do not offer another way", text)
        self.assertNotIn("--account", text)
        self.assertLess(len(text), 400)

    def test_plain_service_texts_unchanged(self) -> None:
        plain = cs.Service("x", "X")
        text = cs.agent_text("timeout", plain, False)
        self.assertNotIn("--account", text)
        self.assertIn("did not finish connecting", text)

    def test_delivery_wrapper_choice(self) -> None:
        ctx = dc.Ctx(workspace=Path("/nonexistent-ws"), lab=Path("/nonexistent-lab"))
        with mock.patch.object(cs, "build_delivery", return_value="inner"):
            self.assertEqual(dc.build_direct_delivery(ctx, dc.Deps(
                None, None, None, None, None, "codex")), "inner")
            wrapped = dc.build_direct_delivery(ctx, dc.Deps(
                None, None, None, None, None, "claude"))
        self.assertIsInstance(wrapped, dc.ClaudeDirectDelivery)


# --- find / status ------------------------------------------------------------------------
class OverlayTests(Env):
    def find_args(self, command: str) -> argparse.Namespace:
        return make_args(command=command)

    def test_active_direct_connected_for_find_and_status(self) -> None:
        kit.make_connection(self.svc, Store(self.ws, self.lab), KEY)
        for command in ("find", "status"):
            backend = FakeBackend()
            out = dc.overlay(self.find_args(command), backend,
                             cs.legacy_find if command == "find" else cs.legacy_status, self.ctx)
            self.assertEqual((out["status"], out["path"]), ("connected", "direct"))
            self.assertEqual(backend.calls, [])

    def test_expired_is_not_connected_with_note(self) -> None:
        store = Store(self.ws, self.lab)
        kit.make_connection(self.svc, store, KEY)
        conn = store.get(KEY)
        conn.state, conn.access_token = "expired", ""
        store.save(conn)
        for command, legacy in (("find", cs.legacy_find), ("status", cs.legacy_status)):
            out = dc.overlay(self.find_args(command), FakeBackend(), legacy, self.ctx)
            self.assertEqual(out["status"], "not_connected")
            self.assertIn("истёк", out["note"])

    def test_expired_but_legacy_connected(self) -> None:
        store = Store(self.ws, self.lab)
        kit.make_connection(self.svc, store, KEY)
        conn = store.get(KEY)
        conn.state, conn.access_token = "expired", ""
        store.save(conn)
        backend = FakeBackend(status="connected")
        out = dc.overlay(self.find_args("status"), backend, cs.legacy_status, self.ctx)
        self.assertEqual(out["status"], "connected")

    def test_expired_and_backend_raises(self) -> None:
        store = Store(self.ws, self.lab)
        kit.make_connection(self.svc, store, KEY)
        conn = store.get(KEY)
        conn.state, conn.access_token = "expired", ""
        store.save(conn)
        backend = FakeBackend()
        backend.resolve_error = True
        out = dc.overlay(self.find_args("find"), backend, cs.legacy_find, self.ctx)
        self.assertEqual(out["status"], "not_connected")

    def test_no_direct_connection_equals_legacy(self) -> None:
        out = dc.overlay(self.find_args("find"), FakeBackend(), cs.legacy_find, self.ctx)
        self.assertEqual(out["status"], "found")
        self.assertNotIn("path", out)

    def test_conditions_not_met_equals_legacy(self) -> None:
        kit.make_connection(self.svc, Store(self.ws, self.lab), KEY)
        ctx = self.make_ctx(env={})  # нет метки моста
        out = dc.overlay(self.find_args("status"), FakeBackend(), cs.legacy_status, ctx)
        self.assertEqual(out["status"], "not_connected")
        self.assertNotIn("note", out)


# --- direct-status, disconnect, share ------------------------------------------------------
class CommandTests(Env):
    def run_cmd(self, command: str, name: str = NAME, ctx: dc.Ctx | None = None) -> Any:
        args = argparse.Namespace(command=command, name=name)
        return dc.run_command(args, ctx or self.ctx)

    def connect(self, shared: bool = False) -> Store:
        store = Store(self.ws, self.lab)
        kit.make_connection(self.svc, store, KEY, shared=shared)
        return store

    def test_direct_status_right_values(self) -> None:
        cases = [(0, "ok"), (1, "missing"), (255, "missing")]
        for code, want in cases:
            ctx = self.make_ctx(right_runner=lambda *a, **k: SimpleNamespace(returncode=code))
            self.assertEqual(self.run_cmd("direct-status", ctx=ctx)["right"], want)

        def slow(*a: Any, **k: Any) -> Any:
            raise subprocess.TimeoutExpired("sudo", 5)

        self.assertEqual(self.run_cmd("direct-status", ctx=self.make_ctx(right_runner=slow))
                         ["right"], "unknown")
        ctx = self.make_ctx(helper=self.tmp / "absent", right_runner=slow)
        self.assertEqual(self.run_cmd("direct-status", ctx=ctx)["right"], "missing")

        def no_sudo(*a: Any, **k: Any) -> Any:
            raise FileNotFoundError("sudo")

        self.assertEqual(self.run_cmd("direct-status", ctx=self.make_ctx(right_runner=no_sudo))
                         ["right"], "missing")

    def test_direct_status_call_is_sudo_n_check(self) -> None:
        seen: list[Any] = []

        def runner(cmd: list[str], **kw: Any) -> Any:
            seen.append((cmd, kw))
            return SimpleNamespace(returncode=0)

        self.run_cmd("direct-status", ctx=self.make_ctx(right_runner=runner))
        # -k: пароль, введённый минуту назад, не должен давать ложное «право есть» (М5)
        self.assertEqual(seen[0][0], ["sudo", "-k", "-n", str(self.helper), "check"])
        self.assertLessEqual(seen[0][1]["timeout"], 5)

    def test_direct_status_as_root_is_unknown_not_ok(self) -> None:
        """От root sudo проходит всегда: «ok» было бы ложью, запуск помощника не делаем (М5)."""
        called: list[Any] = []

        def runner(*a: Any, **k: Any) -> Any:
            called.append(a)
            return SimpleNamespace(returncode=0)

        ctx = self.make_ctx(right_runner=runner, euid=lambda: 0)
        self.assertEqual(self.run_cmd("direct-status", ctx=ctx)["right"], "unknown")
        self.assertEqual(called, [])

    def test_direct_status_no_network_and_lists(self) -> None:
        self.connect()
        broken = direct_http.Transport(resolver=mock.Mock(side_effect=AssertionError("сеть")))
        ctx = self.make_ctx(transport=broken, right_runner=lambda *a, **k: SimpleNamespace(
            returncode=0))
        out = self.run_cmd("direct-status", ctx=ctx)
        self.assertEqual(out["connections"], [{"key": KEY, "name": NAME, "state": "active",
                                               "shared": False}])
        self.assertEqual((out["enabled"], out["bridge"]), (True, True))
        off = self.make_ctx(env={dc.ENV_SWITCH: "off"}, right_runner=lambda *a, **k:
                            SimpleNamespace(returncode=0))
        out = self.run_cmd("direct-status", ctx=off)
        self.assertEqual((out["enabled"], out["bridge"]), (False, False))

    def test_disconnect_own(self) -> None:
        store = self.connect()
        out = self.run_cmd("disconnect")
        self.assertEqual(out, {"status": "disconnected", "service": out["service"],
                               "revoked": True, "scope": "own", "still_shared": False,
                               "affects": []})
        self.assertIsNone(store.get(KEY))
        self.assertGreaterEqual(len(self.svc.revoked), 1)
        self.assertFalse((self.ws / "secrets" / "connect-direct" / "tools" / f"{KEY}.json")
                         .exists())

    def test_disconnect_shared_names_affected_agents(self) -> None:
        store = self.connect(shared=True)
        out = self.run_cmd("disconnect")
        self.assertEqual((out["scope"], out["affects"], out["still_shared"]),
                         ("shared", ["other"], False))
        self.assertIsNone(store.get(KEY))

    def test_disconnect_own_while_shared_remains(self) -> None:
        store = self.connect()
        kit.make_connection(self.svc, store, KEY, shared=True)
        out = self.run_cmd("disconnect")
        self.assertEqual((out["scope"], out["still_shared"]), ("own", True))
        self.assertEqual(store.get(KEY).shared, True)

    def test_disconnect_revoke_failure_still_deletes_key(self) -> None:
        store = self.connect()
        broken = direct_http.Transport(resolver=lambda h, p: (_ for _ in ()).throw(
            OSError("dns")))
        out = self.run_cmd("disconnect", ctx=self.make_ctx(transport=broken))
        self.assertEqual((out["status"], out["revoked"]), ("disconnected", False))
        self.assertIn("note", out)
        self.assertIsNone(store.get(KEY))

    def test_disconnect_legacy_only_calls_nothing(self) -> None:
        out = self.run_cmd("disconnect")
        self.assertEqual(out["status"], "not_direct")
        self.assertIn("ChatGPT", out["note"])
        self.assertEqual(self.svc.revoked, [])
        self.assertEqual(self.run_cmd("disconnect", name="Unknown")["status"], "not_direct")

    def test_remove_and_refresh_do_not_race(self) -> None:
        store = self.connect()
        lock_path = self.ws / "secrets" / "connect-direct" / "locks" / f"{KEY}.lock"
        seen: list[bool] = []

        def before(conn: Any) -> bool:
            fd = os.open(lock_path, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append(False)
            except BlockingIOError:
                seen.append(True)
            finally:
                os.close(fd)
            return True

        self.assertIsNotNone(store.remove(KEY, before))
        self.assertEqual(seen, [True])
        self.assertIsNone(store.remove(KEY))

    def test_share_moves_to_shared_and_reports_agents(self) -> None:
        store = self.connect()
        with mock.patch.dict(os.environ, {"LABOPS_HARNESS": "codex"}):
            out = self.run_cmd("share")
        self.assertEqual(out["status"], "shared")
        self.assertEqual(out["other_agents"], ["other"])
        self.assertIn("перезапуска", out["note"])
        self.assertTrue(store.get(KEY).shared)
        with mock.patch.dict(os.environ, {"LABOPS_HARNESS": "claude"}):
            again = self.run_cmd("share")
        self.assertEqual(again["status"], "already_shared")

    def test_share_without_direct_connection(self) -> None:
        self.assertEqual(self.run_cmd("share")["status"], "not_direct")

    def test_off_switch_blocks_share_but_not_disconnect_or_status(self) -> None:
        """Выключатель не оставляет выданный ключ жить: отключить и посмотреть можно (И5)."""
        store = self.connect()
        off = self.make_ctx(env={dc.ENV_SWITCH: "off"}, right_runner=lambda *a, **k:
                            SimpleNamespace(returncode=0))
        self.assertEqual(self.run_cmd("share", ctx=off)["status"], "not_direct")
        self.assertFalse(store.get(KEY).shared)
        status = self.run_cmd("direct-status", ctx=off)
        self.assertEqual([c["key"] for c in status["connections"]], [KEY])
        out = self.run_cmd("disconnect", ctx=off)
        self.assertEqual((out["status"], out["revoked"]), ("disconnected", True))
        self.assertIsNone(store.get(KEY))
        self.assertGreaterEqual(len(self.svc.revoked), 1)

    def other_agent_shares(self) -> Store:
        """Общее подключение другого агента (свой токен), плюс своё у этого агента."""
        store = self.connect(shared=True)
        self.shared_token = store.get(KEY).refresh_token
        self.svc.revoked.clear()
        kit.make_connection(self.svc, store, KEY, shared=False)
        return store

    def test_share_over_existing_shared_asks_first(self) -> None:
        """Чужое общее подключение молча не заменяется, ключ не отзывается (И4)."""
        store = self.other_agent_shares()
        out = self.run_cmd("share")
        self.assertEqual(out["status"], "shared_exists")
        self.assertIn("--replace", out["note"])
        self.assertNotIn("revoked_previous", out)
        self.assertEqual(self.svc.revoked, [])
        self.assertEqual(store.get(KEY).shared, False)  # своё осталось своим
        self.assertEqual(store._load(KEY, True).refresh_token, self.shared_token)

    def test_disconnect_own_expired_keeps_live_shared(self) -> None:
        """Н1: у других агентов доступ остаётся, в ответе это видно."""
        store = self.other_agent_shares()
        own = store.owned(KEY)
        own.state = "expired"
        store.save(own)
        out = self.run_cmd("disconnect")
        self.assertEqual((out["scope"], out["still_shared"], out["affects"]), ("own", True, []))
        self.assertEqual(store.get(KEY).refresh_token, self.shared_token)

    def test_login_never_overwrites_live_shared(self) -> None:
        """Н2: пока человек входил, другой агент поделился своим - его запись не трогаем."""
        for own_before in (True, False):
            store = self.other_agent_shares()
            own = store.owned(KEY)
            if own_before:
                own.state = "expired"
                store.save(own)
            else:
                store.delete(KEY)
            fresh = kit.make_connection(self.svc, Store(self.tmp / "other", self.tmp / "ol"), KEY)
            self.assertEqual(dc.complete_login(self.ctx, store, fresh), "connected")
            self.assertEqual(store._load(KEY, True).refresh_token, self.shared_token)
            self.assertEqual(store._load(KEY, False).refresh_token, fresh.refresh_token)
            store.delete(KEY)
            store.delete(KEY)

    def test_login_renews_expired_shared(self) -> None:
        store = self.connect(shared=True)
        old = store.owned(KEY)
        old.state = "expired"
        store.save(old, shared=True)
        fresh = kit.make_connection(self.svc, Store(self.tmp / "other", self.tmp / "ol"), KEY)
        self.assertEqual(dc.complete_login(self.ctx, store, fresh), "connected")
        self.assertEqual(store._load(KEY, True).refresh_token, fresh.refresh_token)
        self.assertIsNone(store._load(KEY, False))

    def test_share_replace_revokes_previous_shared_key(self) -> None:
        """С --replace общее заменено, прежний ключ отозван у сервиса (И4)."""
        store = self.other_agent_shares()
        args = argparse.Namespace(command="share", name=NAME, replace=True)
        with mock.patch.object(dc.direct_oauth, "revoke", wraps=dc.direct_oauth.revoke) as spy:
            out = dc.run_command(args, self.ctx)
        self.assertEqual((out["status"], out["revoked_previous"]), ("shared", True))
        self.assertEqual([c.args[0].refresh_token for c in spy.call_args_list],
                         [self.shared_token])
        self.assertTrue(store.get(KEY).shared)
        self.assertNotEqual(store.get(KEY).refresh_token, self.shared_token)

    def test_share_replace_without_existing_shared_has_no_revoked_field(self) -> None:
        self.connect()
        args = argparse.Namespace(command="share", name=NAME, replace=True)
        out = dc.run_command(args, self.ctx)
        self.assertEqual(out["status"], "shared")
        self.assertNotIn("revoked_previous", out)


# --- безопасность вывода ------------------------------------------------------------------
class OutputTests(Env):
    def test_emit_keeps_direct_url_intact(self) -> None:
        out = self.link()
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            cs.emit(out)
        self.assertEqual(json.loads(buf.getvalue())["url"], out["url"])
        self.assertGreater(len(out["url"]), 100)
        self.page.timeout.set()
        self.join_threads()

    def test_ready_line_rejects_foreign_host_and_scheme(self) -> None:
        plan = dc.make_plan(NAME, None, False, False, self.ctx)
        for url in ("http://mcp.test/a", "https://evil.test/a", "https://mcp.test@evil.test/a",
                    "https://mcp.test/a b", ""):
            line = json.dumps({"ok": True, "url": url, "started": 1})
            self.assertIsNone(dc.parse_ready(line, plan), url)
        good = json.dumps({"ok": True, "url": "https://mcp.test/authorize?x=1", "started": 1})
        self.assertIsNotNone(dc.parse_ready(good, plan))
        self.assertIsNone(dc.parse_ready("not json", plan))
        self.assertEqual(dc.parse_ready('{"ok": false, "reason": "weird"}', plan),
                         {"reason": "error"})

    def test_child_exits_when_parent_pipe_closed(self) -> None:
        read_fd, write_fd = os.pipe()
        os.close(read_fd)  # родитель ушёл
        errors: list[BaseException] = []

        def run() -> None:
            try:
                dc.run_child(self.ctx, self.deps(), KEY, CHAT, write_fd)
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(JOIN_S)
        self.assertFalse(thread.is_alive(), "ребёнок завис без родителя")
        self.assertEqual(errors, [])
        self.assertEqual(self.port.open, set())
        self.assertFalse(cs.StatePaths.of(self.ws, dc.SLUG_PREFIX + KEY).state.exists())


# --- сервисы «через своё приложение человека» -----------------------------------------------
APP_KEY = "instasvc"
APP_NAME = "Insta Test"
APP_ID = "1234567890"
APP_SECRET = "AbCdEf0123456789AbCdEf0123456789"   # учебный секрет приложения: нигде не светится
BAD_SECRET = "ZzZzZz0123456789ZzZzZz0123456789"


def make_app_conn(apps: stub.StubApps, **extra: Any) -> Connection:
    """Долгий ключ приложения (учебный) без обращения к сети."""
    now = time.time()
    fields: dict[str, Any] = dict(
        key=APP_KEY, issuer=apps.app.authorize_url, resource=apps.app.api_base,
        address=apps.app.api_base, hosts=list(apps.app.hosts),
        token_endpoint=apps.app.refresh_url, client_id=APP_ID,
        client_secret=APP_SECRET, access_token=apps.new_secret("tok"), kind="app",
        flavor="meta_instagram", expires_at=now + 60 * 86400.0, created_at=now)
    fields.update(extra)
    return Connection(**fields)


class FormPage(FakePage):
    """Страница возврата с формой: запоминает FormRoute, который ей передали."""

    def __init__(self) -> None:
        super().__init__()
        self.form: Any = None
        self.form_arg_seen = False
        self.started = threading.Event()

    def serve_once(self, listener: Any, cert: Any, path: str, handler: Any, deadline: float,
                   form: Any = None) -> str:
        """Как direct_page.serve_once с необязательной формой."""
        self.form = form
        self.form_arg_seen = form is not None
        self.started.set()
        return super().serve_once(listener, cert, path, handler, deadline)


class AppEnv(Env):
    """Окружение с заглушкой direct_apps и хостом agent.test."""

    def setUp(self) -> None:
        super().setUp()
        self.apps = stub.StubApps()
        self.page = FormPage()
        self.ctx = self.make_app_ctx()
        self.app_store = self.apps.AppStore(self.ws)

    def make_app_ctx(self, **kw: Any) -> dc.Ctx:
        """Окружение: каталог пуст, приложение одно, хост agent.test."""
        opts: dict[str, Any] = {"apps": self.apps, "app_list": [self.apps.app],
                                "host_finder": lambda: "agent.test", "catalog": []}
        opts.update(kw)
        return self.make_ctx(**opts)

    def app_link(self, **kw: Any) -> dict[str, Any]:
        """link приложения; сервис в прежнем бэкенде не нужен."""
        kw.setdefault("name", APP_NAME)
        kw.setdefault("app_ready", False)
        return dc.link(make_args(**kw), FakeBackend(self.harness), cs.legacy_link, self.ctx)

    def enter_form(self, form: Any, secret: str = APP_SECRET, app_id: str = APP_ID) -> Any:
        """Человек заполнил форму: ответ ``submit`` (адрес «Разрешить» или None)."""
        return form.submit({"client_id": [app_id], "client_secret": [secret]})

    def go_ready(self) -> dict[str, Any]:
        """Шаги сделаны: link с --app-ready, ждём пока страница откроется."""
        self.app_link()
        out = self.app_link(app_ready=True)
        self.assertTrue(self.page.started.wait(JOIN_S))
        return out

    def human_allows(self, url: str) -> None:
        """Человек нажал «Разрешить»: возврат со state из ссылки и кодом."""
        state = parse_qs(urlsplit(url).query)["state"][0]
        self.page.requests.put({"code": ["code-" + "x" * 8], "state": [state]})

    def scan(self, outputs: list[str]) -> None:
        """Учебные секреты не встречаются в выводах, журнале и файлах рабочих папок."""
        secrets = [*self.apps.issued, APP_SECRET, BAD_SECRET]
        blobs = [*outputs, "\n".join(self.catcher.texts)]
        for base in (self.ws, self.lab):
            for path in base.rglob("*"):
                if path.is_file() and path.parent.name != "connect-direct":
                    blobs.append(path.read_text(errors="replace"))
        for text in blobs:
            for secret in secrets:
                self.assertNotIn(secret, text)


class AppSetupTests(AppEnv):
    def test_no_app_gives_setup_without_port(self) -> None:
        out = self.app_link()
        self.assertEqual((out["status"], out["path"], out["watching"], out["url"]),
                         ("app_setup", "app", False, None))
        self.assertEqual(out["redirect_uri"], "https://agent.test/connect/callback")
        self.assertIn(out["redirect_uri"], out["steps"][0])
        self.assertTrue(out["limits"] and out["if_stuck"] and out["done"])
        self.assertEqual(out["service"]["name"], APP_NAME)
        self.assertEqual(self.port.made, [])      # порт не открывался
        self.assertEqual(self.threads, [])        # сторож не запускался
        rec = self.app_store.get(APP_KEY)
        self.assertEqual((rec.redirect_uri, rec.ready), (out["redirect_uri"], False))

    def test_remembered_host_is_reused_even_if_finder_changes(self) -> None:
        first = self.app_link()
        self.ctx = self.make_app_ctx(host_finder=lambda: "other.test")
        again = self.app_link()
        self.assertEqual(again["redirect_uri"], first["redirect_uri"])

    def test_app_ready_without_any_record_is_still_setup(self) -> None:
        out = self.app_link(app_ready=True)
        self.assertEqual(out["status"], "app_setup")
        self.assertEqual(self.port.made, [])

    def test_alias_finds_the_service(self) -> None:
        out = self.app_link(name="инста тест")
        self.assertEqual(out["status"], "app_setup")

    def test_unavailable_reasons_give_other_way(self) -> None:
        cases = {
            "no_bridge": self.make_app_ctx(env={}),
            "off": self.make_app_ctx(env={dc.ENV_BRIDGE: "1", dc.ENV_SWITCH: "off"}),
            "no_right": self.make_app_ctx(helper=self.tmp / "missing"),
        }
        for reason, ctx in cases.items():
            self.ctx = ctx
            out = self.app_link()
            self.assertEqual((out["status"], out["url"], out["direct_unavailable"]),
                             ("other_way", None, reason))
            self.assertFalse(out["watching"])
        self.assertEqual(self.port.made, [])
        self.assertIsNone(self.app_store.get(APP_KEY))

    def test_account_flag_and_no_watch_are_other_way(self) -> None:
        self.assertEqual(self.app_link(account=True)["direct_unavailable"], "requested")
        self.assertEqual(self.app_link(no_watch=True)["direct_unavailable"], "unsupported")

    def test_host_lookup_failure_is_other_way(self) -> None:
        def boom() -> str:
            raise RuntimeError("нет имени")
        self.ctx = self.make_app_ctx(host_finder=boom)
        out = self.app_link()
        self.assertEqual((out["status"], out["direct_unavailable"]), ("other_way", "error"))

    def test_url_flag_skips_app(self) -> None:
        plan = dc.make_plan(APP_NAME, "https://x.test/mcp", False, False, self.ctx)
        self.assertIsNone(plan.app)


class AppFlowTests(AppEnv):
    def test_full_pass_form_then_allow_then_connected(self) -> None:
        outputs: list[str] = []
        self.app_link()
        out = self.go_ready()
        outputs.append(json.dumps(out))
        self.assertEqual((out["status"], out["path"], out["watching"]), ("pending", "app", True))
        parts = urlsplit(out["url"])
        self.assertEqual((parts.scheme, parts.hostname), ("https", "agent.test"))
        self.assertTrue(parts.path.startswith("/connect/app/"))
        self.assertGreaterEqual(len(parts.path.rsplit("/", 1)[1]), 22)   # >= 128 бит
        self.assertNotIn("direct_unavailable", out)
        form = self.page.form
        self.assertEqual(form.path, parts.path)
        self.assertIn(b"agent.test", form.page(False))
        # Неверный вид: форма с ошибкой, ничего не сохранено.
        self.assertIsNone(self.enter_form(form, secret="короткий"))
        self.assertIsNone(self.enter_form(form, app_id="abc"))
        self.assertFalse(self.app_store.get(APP_KEY).ready)
        allow = self.enter_form(form)
        self.assertTrue(self.app_store.get(APP_KEY).ready)
        self.assertTrue(dc.url_allowed(allow, self.apps.app.hosts))
        self.human_allows(allow)
        self.assert_closed()
        conn = Store(self.ws, self.lab).get(APP_KEY)
        self.assertEqual((conn.kind, conn.flavor, conn.state, conn.shared),
                         ("app", "meta_instagram", "active", False))
        self.assertEqual([t["name"] for t in Store(self.ws, self.lab).load_tools(APP_KEY)],
                         ["profile", "recent_media"])
        self.assertEqual([c[0] for c in self.apps.calls], ["profile"])   # одна проверка
        mode = (self.ws / "secrets" / "connect-direct" / f"{APP_KEY}.json").stat().st_mode
        self.assertEqual(mode & 0o777, 0o600)
        item = self.inbox()[0]
        self.assertIn("is now connected", item["text"])
        self.assertIn(f"{APP_KEY}__", item["text"])
        outputs.append(json.dumps(item))
        self.scan(outputs)

    def test_second_link_with_saved_app_goes_straight_to_allow(self) -> None:
        self.app_link()
        rec = self.app_store.get(APP_KEY)
        self.app_store.save_creds(APP_KEY, APP_ID, APP_SECRET)
        out = self.app_link()
        self.assertTrue(self.page.started.wait(JOIN_S))
        self.assertEqual((out["status"], out["path"]), ("pending", "app"))
        self.assertTrue(dc.url_allowed(out["url"], self.apps.app.hosts))
        query = parse_qs(urlsplit(out["url"]).query)
        self.assertEqual((query["client_id"], query["redirect_uri"]),
                         ([APP_ID], [rec.redirect_uri]))
        self.assertNotIn(APP_SECRET, out["url"])
        self.assertIsNone(self.page.form)          # форма только в режиме ввода
        self.assertFalse(self.page.form_arg_seen)
        self.human_allows(out["url"])
        self.assert_closed()
        self.assertEqual(Store(self.ws, self.lab).get(APP_KEY).state, "active")

    def test_connected_app_answers_connected_without_port(self) -> None:
        Store(self.ws, self.lab).save(make_app_conn(self.apps))
        out = self.app_link()
        self.assertEqual((out["status"], out["path"], out["watching"]),
                         ("connected", "app", False))
        self.assertEqual(self.port.made, [])

    def test_host_changed_gives_other_way_and_closes_port(self) -> None:
        self.app_link()
        def cert(listener: Any, tls_dir: Path, require_hostname: bool = False) -> Any:
            return SimpleNamespace(host="new.test", cert="c", key="k")
        deps = self.deps
        self.deps = lambda: dc.Deps(self.port.open_port, cert, self.page.serve_once,
                                    self.alarms.append, lambda: self.alarms.append("disarm"),
                                    self.harness, self.delivery_override)
        out = self.app_link(app_ready=True)
        self.deps = deps
        self.assertEqual((out["status"], out["direct_unavailable"], out["url"]),
                         ("other_way", "host_changed", None))
        self.assert_closed()

    def test_busy_port_gives_other_way(self) -> None:
        self.app_link()
        self.port.fail = PortBusy()
        out = self.app_link(app_ready=True)
        self.assertEqual((out["status"], out["direct_unavailable"]), ("other_way", "busy"))

    def test_foreign_state_is_ignored_and_wait_continues(self) -> None:
        out = self.go_ready()
        allow = self.enter_form(self.page.form)
        self.page.requests.put({"code": ["c"], "state": ["not-ours"]})
        self.human_allows(allow)
        self.assert_closed()
        self.assertEqual(Store(self.ws, self.lab).get(APP_KEY).state, "active")
        self.assertEqual(out["status"], "pending")

    def test_declined_keeps_app_and_does_not_connect(self) -> None:
        self.go_ready()
        allow = self.enter_form(self.page.form)
        state = parse_qs(urlsplit(allow).query)["state"][0]
        self.page.requests.put({"error": ["access_denied"], "state": [state]})
        self.assert_closed()
        self.assertIsNone(Store(self.ws, self.lab).get(APP_KEY))
        self.assertTrue(self.app_store.get(APP_KEY).ready)
        self.assertIn("declined", self.inbox()[0]["text"])

    def test_rejected_exchange_resets_credentials_and_says_check_secret(self) -> None:
        self.go_ready()
        allow = self.enter_form(self.page.form, secret=BAD_SECRET)
        self.apps.exchange_error = stub.rejected()
        self.human_allows(allow)
        self.assert_closed()
        rec = self.app_store.get(APP_KEY)
        self.assertEqual((rec.ready, rec.redirect_uri),
                         (False, "https://agent.test/connect/callback"))
        self.assertIsNone(Store(self.ws, self.lab).get(APP_KEY))
        text = self.inbox()[0]["text"]
        self.assertIn("app secret", text)
        self.assertNotIn("--account", text)
        self.assertEqual(self.app_link()["status"], "app_setup")   # новая попытка - заново
        self.scan([text])

    def test_network_failure_on_exchange_keeps_credentials(self) -> None:
        self.go_ready()
        allow = self.enter_form(self.page.form)
        self.apps.exchange_error = stub.net_error()
        self.human_allows(allow)
        self.assert_closed()
        self.assertTrue(self.app_store.get(APP_KEY).ready)
        self.assertIsNone(Store(self.ws, self.lab).get(APP_KEY))

    def test_profile_check_failure_saves_nothing(self) -> None:
        self.go_ready()
        allow = self.enter_form(self.page.form)
        self.apps.call_script = [{"isError": True, "content": [{"type": "text", "text": "x"}]}]
        self.human_allows(allow)
        self.assert_closed()
        self.assertIsNone(Store(self.ws, self.lab).get(APP_KEY))
        self.assertIn("did not work out", self.inbox()[0]["text"])

    def test_timeout_keeps_saved_app(self) -> None:
        self.go_ready()
        self.enter_form(self.page.form)
        self.page.timeout.set()
        self.assert_closed()
        self.assertTrue(self.app_store.get(APP_KEY).ready)
        self.assertIn("did not finish", self.inbox()[0]["text"])

    def test_form_only_when_not_ready_and_submit_failure_is_error_form(self) -> None:
        self.go_ready()
        with mock.patch.object(self.apps, "authorize_url", side_effect=RuntimeError("x")):
            self.assertIsNone(self.enter_form(self.page.form))
        self.page.abort.set()
        self.join_threads()

    def test_ready_line_for_app_checks_form_host(self) -> None:
        plan = dc.make_plan(APP_NAME, None, False, False, self.ctx)
        plan.form_host = "agent.test"
        good = json.dumps({"ok": True, "url": "https://agent.test/connect/app/" + "t" * 32,
                           "started": 1.0})
        self.assertIsNotNone(dc.parse_ready(good, plan))
        for url in ("https://evil.test/connect/app/abc", "http://agent.test/connect/app/abc",
                    "https://agent.test/other", "https://agent.test/connect/app/a?x=1"):
            bad = json.dumps({"ok": True, "url": url, "started": 1.0})
            self.assertIsNone(dc.parse_ready(bad, plan), url)
        self.assertEqual(dc.parse_ready(json.dumps({"ok": False, "reason": "host_changed"}),
                                        plan), {"reason": "host_changed"})
        plan.form_host = ""
        allow = json.dumps({"ok": True, "url": "https://agent.test/connect/app/x", "started": 1})
        self.assertIsNone(dc.parse_ready(allow, plan))   # режим «Разрешить»: только домены сервиса

    def test_unknown_reason_for_ordinary_service_does_not_accept_host_changed(self) -> None:
        plan = dc.make_plan(NAME, None, False, False, self.make_ctx())
        self.assertEqual(dc.parse_ready(json.dumps({"ok": False, "reason": "host_changed"}),
                                        plan), {"reason": "error"})


class AppCommandTests(AppEnv):
    def run_cmd(self, command: str, name: str = APP_NAME, **kw: Any) -> Any:
        args = argparse.Namespace(command=command, name=name, **kw)
        return dc.run_command(args, self.ctx)

    def connect_app(self) -> Store:
        store = Store(self.ws, self.lab)
        store.save(make_app_conn(self.apps))
        store.save_tools(APP_KEY, self.apps.tools("meta_instagram"))
        return store

    def test_disconnect_app_removes_key_and_explains(self) -> None:
        store = self.connect_app()
        self.app_store.begin(APP_KEY, "https://agent.test/connect/callback")
        out = self.run_cmd("disconnect")
        self.assertEqual((out["status"], out["revoked"], out["scope"]),
                         ("disconnected", False, "own"))
        self.assertIn("Instagram", out["note"])
        self.assertNotIn("app_forgotten", out)
        self.assertIsNone(store.get(APP_KEY))
        self.assertIsNone(store.load_tools(APP_KEY))
        self.assertIsNotNone(self.app_store.get(APP_KEY))     # приложение остаётся

    def test_disconnect_threads_note(self) -> None:
        store = self.connect_app()
        conn = store.get(APP_KEY)
        conn.flavor = "meta_threads"
        store.save(conn)
        self.assertIn("веб-сайтов", self.run_cmd("disconnect")["note"])

    def test_disconnect_app_flag_forgets_application_too(self) -> None:
        self.connect_app()
        self.app_store.begin(APP_KEY, "https://agent.test/connect/callback")
        out = self.run_cmd("disconnect", app=True)
        self.assertIs(out["app_forgotten"], True)
        self.assertIsNone(self.app_store.get(APP_KEY))

    def test_disconnect_app_flag_without_connection(self) -> None:
        self.app_store.begin(APP_KEY, "https://agent.test/connect/callback")
        out = self.run_cmd("disconnect", app=True)
        self.assertEqual(out["status"], "app_forgotten")
        self.assertIsNone(self.app_store.get(APP_KEY))
        self.assertEqual(self.run_cmd("disconnect", app=True)["status"], "not_direct")
        self.assertEqual(self.run_cmd("disconnect")["status"], "not_direct")

    def test_revoke_is_never_called_for_app(self) -> None:
        self.connect_app()
        with mock.patch.object(direct_oauth, "revoke", side_effect=AssertionError("отзыв")):
            self.assertEqual(self.run_cmd("disconnect")["status"], "disconnected")

    def test_share_of_app_connection_is_refused(self) -> None:
        store = self.connect_app()
        out = self.run_cmd("share")
        self.assertEqual(out["status"], "not_direct")
        self.assertFalse(store.has_shared(APP_KEY))

    def test_direct_status_lists_kind_and_apps_without_secrets(self) -> None:
        self.connect_app()
        self.app_store.begin(APP_KEY, "https://agent.test/connect/callback")
        self.app_store.save_creds(APP_KEY, APP_ID, APP_SECRET)
        ctx = self.make_app_ctx(right_runner=lambda *a, **k: SimpleNamespace(returncode=0))
        out = dc.run_command(argparse.Namespace(command="direct-status"), ctx)
        self.assertEqual(out["connections"], [{"key": APP_KEY, "name": APP_NAME,
                                               "state": "active", "shared": False,
                                               "kind": "app"}])
        self.assertEqual(out["apps"], [{"key": APP_KEY, "ready": True}])
        text = json.dumps(out)
        self.assertNotIn(APP_SECRET, text)
        self.assertNotIn(APP_ID, text)

    def test_direct_status_without_apps_lists_nothing_and_ordinary_items_unchanged(self) -> None:
        ctx = self.make_app_ctx(app_list=[], catalog=[self.svc.entry(KEY)])
        kit.make_connection(self.svc, Store(self.ws, self.lab), KEY)
        out = dc.run_command(argparse.Namespace(command="direct-status"), ctx)
        self.assertEqual(out["apps"], [])
        self.assertEqual(out["connections"], [{"key": KEY, "name": NAME, "state": "active",
                                               "shared": False}])

    def test_find_and_status_overlay(self) -> None:
        args = argparse.Namespace(name=APP_NAME, url=None)
        legacy = mock.Mock(return_value={"status": "not_found"})
        out = dc.overlay(args, FakeBackend(), legacy, self.ctx)
        self.assertEqual((out["status"], out["path"]), ("not_connected", "app"))
        self.connect_app()
        out = dc.overlay(args, FakeBackend(), legacy, self.ctx)
        self.assertEqual((out["status"], out["path"]), ("connected", "app"))

    def test_expired_app_connection_is_not_connected(self) -> None:
        store = self.connect_app()
        conn = store.get(APP_KEY)
        conn.state, conn.access_token = "expired", ""
        store.save(conn)
        legacy = mock.Mock(return_value={"status": "not_found"})
        out = dc.overlay(argparse.Namespace(name=APP_NAME, url=None), FakeBackend(), legacy,
                         self.ctx)
        self.assertEqual(out["status"], "not_connected")


class AppDoesNotBreakOthersTests(Env):
    """Приложения не мешают прежним путям: сбой модуля, одинаковые имена, пустой список."""

    def test_broken_apps_module_keeps_ordinary_link_working(self) -> None:
        apps = stub.StubApps()
        apps.broken = True
        ctx = self.make_ctx(apps=apps)
        out = self.link(ctx=ctx)
        self.assertEqual((out["status"], out["path"]), ("pending", "direct"))
        self.page.abort.set()
        self.join_threads()

    def test_missing_module_keeps_ordinary_link_working(self) -> None:
        with mock.patch.dict(sys.modules, {"direct_apps": None}):
            out = self.link()
            self.assertEqual((out["status"], out["path"]), ("pending", "direct"))
            plan = dc.make_plan("Instagram", None, False, False, self.ctx)
            self.assertIsNone(plan.app)
            self.assertEqual(plan.reason, dc.R_UNSUPPORTED)
        self.page.abort.set()
        self.join_threads()

    def test_catalog_entry_wins_over_app_with_same_name(self) -> None:
        apps = stub.StubApps(stub.StubApp(name=NAME, aliases=()))
        ctx = self.make_ctx(apps=apps, app_list=[apps.app])
        plan = dc.make_plan(NAME, None, False, False, ctx)
        self.assertIsNone(plan.app)
        self.assertIsNotNone(plan.svc)

    def test_ordinary_unknown_name_without_apps_equals_legacy(self) -> None:
        ctx = self.make_ctx(apps=stub.StubApps(), app_list=[])
        out = self.link(backend=FakeBackend(status="not_found"), ctx=ctx, name="Whoop")
        self.assertEqual(out["status"], "not_found")
        self.assertNotIn("direct_unavailable", out)


class SubprocessSmokeTests(unittest.TestCase):
    def test_parser_knows_new_commands(self) -> None:
        parser = cs.build_parser()
        self.assertTrue(parser.parse_args(["link", "X", "--chat-id", "1", "--account"]).account)
        self.assertEqual(parser.parse_args(["disconnect", "X"]).command, "disconnect")
        self.assertEqual(parser.parse_args(["share", "X"]).command, "share")
        self.assertFalse(parser.parse_args(["share", "X"]).replace)
        self.assertTrue(parser.parse_args(["share", "X", "--replace"]).replace)
        with self.assertRaises(SystemExit):  # --replace есть только у share (И4)
            parser.parse_args(["disconnect", "X", "--replace"])
        self.assertEqual(parser.parse_args(["direct-status"]).command, "direct-status")
        ns = parser.parse_args(["watch-direct", "--key", "k", "--chat-id", "1", "--ready-fd", "5"])
        self.assertEqual(ns.ready_fd, 5)

    def test_direct_status_runs_without_harness_or_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"PATH": os.environ["PATH"], "HOME": tmp, "AGENT_WORKSPACE": tmp + "/ws",
                   "CLAUDE_LAB": tmp + "/lab", "LABOPS_DIRECT_CONNECT": "off"}
            proc = subprocess.run(
                [sys.executable, str(HERE / "scripts" / "connect_service.py"), "direct-status"],
                env=env, capture_output=True, text=True, timeout=30, check=False,
                stdin=subprocess.DEVNULL)
            data = json.loads(proc.stdout)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(data["enabled"])
            self.assertEqual(data["connections"], [])


if __name__ == "__main__":
    unittest.main()
