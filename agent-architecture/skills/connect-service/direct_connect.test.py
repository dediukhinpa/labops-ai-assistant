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
from direct_store import Store  # noqa: E402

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
