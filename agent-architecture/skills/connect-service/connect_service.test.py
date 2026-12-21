#!/usr/bin/env python3
"""Тесты connect_service.py: поиск, ссылки, сторож, доставка итога, безопасность."""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).with_name("scripts") / "connect_service.py"
spec = importlib.util.spec_from_file_location("connect_service", SCRIPT)
cs = importlib.util.module_from_spec(spec)
sys.modules["connect_service"] = cs
spec.loader.exec_module(cs)

NOTION_URL = "https://claude.ai/customize/connectors?needed=notion&return=terminal"
MAIL = "someone@example.test"
INSTALL_URL = "https://chatgpt.com/apps/calendar/install"

FAKE_SERVER = textwrap.dedent('''
    import json, os, sys, time
    sc = json.load(open(os.environ["FAKE_SCENARIO"]))
    home = os.environ["CODEX_HOME"]
    rec = {"methods": [], "home": home, "entries": {}}
    for n in os.listdir(home):
        p = os.path.join(home, n)
        rec["entries"][n] = {"link": os.path.islink(p),
                             "target": os.path.realpath(p)}
    def save():
        tmp = os.environ["FAKE_RECORD"] + ".tmp"
        json.dump(rec, open(tmp, "w"))
        os.replace(tmp, os.environ["FAKE_RECORD"])
    save()
    if sc.get("mode") == "die":
        sys.exit(3)
    for line in sys.stdin:
        m = json.loads(line)
        if "method" not in m:
            continue
        rec["methods"].append(m["method"]); save()
        if "id" not in m:
            continue
        meth, res = m["method"], {}
        if meth == "plugin/search":
            if sc.get("mode") == "hang_search":
                time.sleep(60)
            res = {"data": sc.get("search", []), "nextCursor": None}
        elif meth == "plugin/read":
            res = {"plugin": {"apps": sc.get("apps", [])}}
        elif meth == "app/installed":
            res = {"apps": sc.get("installed", [])}
        print(json.dumps({"id": m["id"], "result": res}), flush=True)
''')


def hit(name: str, developer: str = "", plugin: str | None = None) -> dict:
    """Элемент ответа plugin/search."""
    return {"marketplaceName": "mk", "marketplacePath": None, "plugin": {
        "id": f"id-{plugin or name}", "name": plugin or name.lower().replace(" ", "-"),
        "interface": {"displayName": name, "developerName": developer,
                      "shortDescription": f"{name} desc"}}}


class CodexEnv(unittest.TestCase):
    """Поддельный codex app-server и общий вход агента."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        shared = self.tmp / "shared"
        shared.mkdir()
        for name in cs.CODEX_SHARED_FILES:
            (shared / name).write_text("secret" if name == "auth.json" else "")
        self.home = self.tmp / "agent" / ".codex"
        self.home.mkdir(parents=True)
        for name in cs.CODEX_SHARED_FILES:
            (self.home / name).symlink_to(shared / name)
        self.shared = shared
        self.record = self.tmp / "record.json"
        self.scenario = self.tmp / "scenario.json"
        self.server = self.tmp / "fake_server.py"
        self.server.write_text(FAKE_SERVER)
        self.binary = self.tmp / "codex"
        self.binary.write_text(f'#!/bin/sh\nexec {sys.executable} {self.server} "$@"\n')
        self.binary.chmod(0o755)
        self.set_scenario({})
        env = {"FAKE_SCENARIO": str(self.scenario), "FAKE_RECORD": str(self.record),
               "CODEX_BIN": str(self.binary), "CODEX_HOME": str(self.home),
               "CLAUDE_LAB": str(self.tmp / "lab"), "AGENT_ID": "agent",
               "AGENT_WORKSPACE": str(self.tmp / "ws")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def set_scenario(self, data: dict) -> None:
        self.scenario.write_text(json.dumps(data))

    def recorded(self) -> dict:
        return json.loads(self.record.read_text())


class CodexTests(CodexEnv):
    def test_allowed_methods_constant(self) -> None:
        self.assertEqual(cs.ALLOWED_METHODS,
                         {"initialize", "plugin/search", "plugin/read", "app/installed"})

    def test_forbidden_method_never_sent(self) -> None:
        with cs.CodexBackend()._factory() as client:
            for method in ("plugin/install", "plugin/uninstall", "config/write", "account/logout"):
                with self.assertRaises(cs.ForbiddenMethod):
                    client.request(method, {})
        self.assertNotIn("plugin/install", self.recorded()["methods"])
        self.assertLessEqual(set(self.recorded()["methods"]), {"initialize", "initialized"})

    def test_auth_untouched_and_locks_linked(self) -> None:
        auth = self.shared / "auth.json"
        before = (auth.read_bytes(), auth.stat().st_mtime_ns)
        self.set_scenario({"search": [hit("Calendar")]})
        cs.CodexBackend().resolve("Calendar", None)
        self.assertEqual((auth.read_bytes(), auth.stat().st_mtime_ns), before)
        entries = self.recorded()["entries"]
        for name in cs.CODEX_SHARED_FILES:
            self.assertTrue(entries[name]["link"], name)
            self.assertEqual(entries[name]["target"], os.path.realpath(self.shared / name))

    def test_temp_home_removed_after_success_error_and_death(self) -> None:
        backend = cs.CodexBackend()
        backend.resolve("Calendar", None)
        self.assertFalse(Path(self.recorded()["home"]).exists())
        self.assertTrue((self.shared / "auth.json").exists())
        self.set_scenario({"mode": "die"})
        with self.assertRaises(cs.BackendError):
            backend.resolve("Calendar", None)
        self.assertFalse(Path(self.recorded()["home"]).exists())
        self.assertTrue((self.shared / "auth.json.lock").exists())

    def test_temp_home_removed_on_sigterm(self) -> None:
        self.set_scenario({"mode": "hang_search"})
        env = dict(os.environ, LABOPS_HARNESS="codex")
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "find", "Calendar"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        deadline = time.time() + 15
        while time.time() < deadline:
            if self.record.exists() and "plugin/search" in self.recorded().get("methods", []):
                break
            time.sleep(0.1)
        home = Path(self.recorded()["home"])
        self.assertTrue(home.exists())
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=15)
        self.assertFalse(home.exists())
        self.assertTrue((self.shared / "auth.json").exists())

    def test_installed_name_gets_connected_without_search(self) -> None:
        self.set_scenario({"installed": [
            {"id": "a1", "runtimeName": "Google Calendar", "enabled": True, "callable": True}]})
        res = cs.CodexBackend().resolve("google  calendar™", None)
        self.assertEqual(res.status, "connected")
        self.assertNotIn("plugin/search", self.recorded()["methods"])

    def test_similar_is_not_found(self) -> None:
        self.set_scenario({"search": [hit("Calendar Pro"), hit("Calendar Plus")]})
        res = cs.CodexBackend().resolve("Calendar", None)
        self.assertEqual(res.status, "similar")
        self.assertIsNone(res.service)
        self.assertEqual(len(res.alternatives), 2)

    def test_not_found(self) -> None:
        self.assertEqual(cs.CodexBackend().resolve("Whoop", None).status, "not_found")

    def test_exact_prefers_openai(self) -> None:
        self.set_scenario({"search": [hit("Calendar", "Someone", "cal-a"),
                                      hit("Calendar", "OpenAI", "cal-b")]})
        res = cs.CodexBackend().resolve("calendar", None)
        self.assertEqual((res.status, res.service.id), ("found", "cal-b"))

    def test_exact_ambiguous_is_similar(self) -> None:
        self.set_scenario({"search": [hit("Calendar", "A", "cal-a"),
                                      hit("Calendar", "B", "cal-b")]})
        self.assertEqual(cs.CodexBackend().resolve("Calendar", None).status, "similar")

    def link_for(self, installed: list, apps: list) -> cs.LinkResult:
        self.set_scenario({"search": [hit("Calendar")], "apps": apps, "installed": installed})
        backend = cs.CodexBackend()
        res = backend.resolve("Calendar", None)
        self.assertEqual(res.status, "found")
        return backend.start_link(res.service, None)

    def test_link_pending_and_connected(self) -> None:
        # a2 без installUrl не требуется: подключён a1 -> connected целиком.
        apps = [{"id": "a1", "installUrl": INSTALL_URL}, {"id": "a2", "installUrl": None}]
        res = self.link_for([], apps)
        self.assertEqual((res.status, res.url), ("pending", INSTALL_URL))
        ok = {"id": "a1", "enabled": True, "callable": True}
        self.assertEqual(self.link_for([ok], apps).status, "connected")
        # enabled=false или callable=false не считаются подключением.
        off = [{"id": "a1", "enabled": False, "callable": True}]
        self.assertEqual(self.link_for(off, [apps[0]]).status, "pending")

    def test_link_goes_to_first_unconnected_app(self) -> None:
        apps = [{"id": "a1", "installUrl": INSTALL_URL},
                {"id": "a2", "installUrl": INSTALL_URL + "2"}]
        self.set_scenario({"search": [hit("Calendar")], "apps": apps, "installed": [
            {"id": "a1", "enabled": True, "callable": True}]})
        backend = cs.CodexBackend()
        service = backend.resolve("Calendar", None).service
        link = backend.start_link(service, None)
        self.assertEqual((link.status, link.url), ("pending", INSTALL_URL + "2"))
        self.assertEqual(service.ref["wait_app"], "a2")
        # status/find: подключено только когда подключены все приложения.
        fresh = backend.resolve("Calendar", None).service
        self.assertFalse(backend.is_connected(fresh))
        # Сторож ждёт ровно a2 и сообщает, сколько ещё осталось.
        self.set_scenario({"search": [hit("Calendar")], "apps": apps, "installed": [
            {"id": "a1", "enabled": True, "callable": True},
            {"id": "a2", "enabled": True, "callable": True}]})
        self.assertTrue(backend.is_connected(service))
        self.assertEqual(backend.remaining(service), 0)
        self.assertTrue(backend.is_connected(fresh))

    def test_partial_connection_remaining(self) -> None:
        apps = [{"id": "a1", "installUrl": INSTALL_URL},
                {"id": "a2", "installUrl": INSTALL_URL + "2"}]
        self.set_scenario({"search": [hit("Calendar")], "apps": apps, "installed": []})
        backend = cs.CodexBackend()
        service = backend.resolve("Calendar", None).service
        backend.start_link(service, None)
        self.set_scenario({"search": [hit("Calendar")], "apps": apps, "installed": [
            {"id": "a1", "enabled": True, "callable": True}]})
        self.assertTrue(backend.is_connected(service))
        self.assertEqual(backend.remaining(service), 1)
        text = cs.agent_text("connected", service, True, 1)
        self.assertIn("1 more", text)
        self.assertIn("link command", text)

    def test_connected_app_without_install_url(self) -> None:
        live = [{"id": "a1", "enabled": True, "callable": True}]
        self.set_scenario({"search": [hit("Calendar")], "apps": [{"id": "a1"}], "installed": live})
        backend = cs.CodexBackend()
        service = backend.resolve("Calendar", None).service
        self.assertTrue(backend.is_connected(service))
        self.assertEqual(backend.start_link(service, None).status, "connected")

    def test_link_without_apps_unavailable_and_foreign_domain(self) -> None:
        self.assertEqual(self.link_for([], []).status, "unavailable")
        res = self.link_for([], [{"id": "a1", "installUrl": "https://chatgpt.com.evil.test/x"}])
        self.assertEqual((res.status, res.url), ("unavailable", ""))
        self.assertEqual(self.link_for([], [{"id": "a1", "installUrl": "http://chatgpt.com/x"}])
                         .status, "unavailable")

    def test_other_agents_by_realpath(self) -> None:
        lab = self.tmp / "lab"
        for agent, same in (("agent", True), ("buddy", True), ("loner", False)):
            home = lab / agent / ".codex"
            home.mkdir(parents=True)
            target = self.shared / "auth.json"
            if not same:
                target = lab / "other-auth.json"
                target.write_text("x")
            (home / "auth.json").symlink_to(target)
        self.assertEqual(cs.CodexBackend().other_agents("agent"), ["buddy"])


class UrlTests(unittest.TestCase):
    def test_safe_url(self) -> None:
        good = "https://chatgpt.com/apps/x?y=1"
        self.assertEqual(cs.safe_url(good, "chatgpt.com"), good)
        for bad in ("http://chatgpt.com/x", "https://chatgpt.com.evil.test/x",
                    "https://evil.test/chatgpt.com", "https://u:p@chatgpt.com/x",
                    "https://chatgpt.com@evil.test/x", "https://chatgpt.com/a b",
                    "javascript:alert(1)", "", "https://sub.chatgpt.com/x"):
            self.assertEqual(cs.safe_url(bad, "chatgpt.com"), "", bad)

    def test_normalize(self) -> None:
        self.assertEqual(cs.normalize(" Google  Calendar™ "), cs.normalize("google-calendar"))
        self.assertEqual(cs.normalize("monday.com"), cs.normalize("Monday com"))

    def test_scrub(self) -> None:
        self.assertNotIn("@", cs.scrub(f"mail {MAIL} ok"))
        self.assertNotIn("A" * 40, cs.scrub("tok " + "A" * 40))

    def test_scrub_keeps_link_with_long_id(self) -> None:
        link = "https://chatgpt.com/apps/x/connector_" + "0a" * 16
        out = cs.scrub_fields({"url": link, "note": MAIL,
                               "service": {"id": "B" * 40, "name": "C" * 40}})
        self.assertEqual(out["url"], link)
        self.assertEqual(out["service"]["id"], "B" * 40)
        self.assertNotIn("@", out["note"])
        self.assertNotIn("C" * 40, out["service"]["name"])


NOTION_OUT = (
    'Checking your claude.ai connectors…\nThat address belongs to "Notion" in the directory.\n'
    f"Claude Code is signed in as {MAIL} ({MAIL}'s Organization).\nOpen this link:\n"
    f"  \x1b]8;;{NOTION_URL}\x07{NOTION_URL}\x1b]8;;\x07\n\nOn claude.ai, press Connect.\n"
)
UNKNOWN_OUT = (
    '"Zz" will connect to mcp.example.test. Add it on claude.ai only if you trust that server.\n'
    f"signed in as {MAIL}\nOpen this link:\n  https://claude.ai/customize/connectors?modal=add\n"
)
LIST_OUT = "Checking MCP server health…\n\n" \
           "claude.ai Notion: https://mcp.notion.com/mcp - ✔ Connected\n" \
           "claude.ai Slack: https://mcp.slack.com/mcp - ! Needs authentication\n"


class Runner:
    """Подменяет запуск claude, запоминает вызовы."""

    def __init__(self, listing: str = "", add: str = NOTION_OUT, login: str = "") -> None:
        self.calls: list[list[str]] = []
        self.outputs = {"list": listing, "add": add, "login": login}

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        return self.outputs[args[1]]


class ClaudeTests(unittest.TestCase):
    def test_parse_and_link_extraction(self) -> None:
        items = cs.parse_list(LIST_OUT)
        self.assertEqual([(i.short, i.connected) for i in items],
                         [("Notion", True), ("Slack", False)])
        self.assertEqual(cs.extract_claude_link(NOTION_OUT), NOTION_URL)
        evil = f"\x1b]8;;https://evil.test/x\x07 https://claude.ai.evil.test/y {MAIL}"
        self.assertEqual(cs.extract_claude_link(evil), "")

    def test_found_link_and_no_mail(self) -> None:
        runner = Runner(listing="")
        backend = cs.ClaudeBackend(runner)
        res = backend.resolve("Notion", None)
        self.assertEqual((res.status, res.service.name), ("found", "Notion"))
        link = backend.start_link(res.service, None)
        self.assertEqual((link.status, link.url), ("pending", NOTION_URL))
        self.assertEqual(runner.calls[-1][:3], ["mcp", "add", "--web"])
        args = argparse.Namespace(name="Notion", url=None, chat_id="1", no_watch=True)
        with mock.patch.dict(os.environ, {"AGENT_ID": "me", "CLAUDE_LAB": tempfile.mkdtemp()}):
            out = cs.cmd_link(args, backend)
        self.assertNotIn(MAIL, json.dumps(out))
        self.assertEqual(out["status"], "pending")
        self.assertFalse(out["watching"])

    def test_connected_gets_no_new_link(self) -> None:
        runner = Runner(listing=LIST_OUT)
        backend = cs.ClaudeBackend(runner)
        args = argparse.Namespace(name="notion", url=None, chat_id="1", no_watch=False)
        with mock.patch.object(cs, "spawn_watcher") as spawn:
            out = cs.cmd_link(args, backend)
        self.assertEqual(out["status"], "connected")
        self.assertIsNone(out["url"])
        spawn.assert_not_called()
        self.assertTrue(all(call[1] == "list" for call in runner.calls))

    def test_known_needs_auth_uses_login(self) -> None:
        login = f"Visit this URL:\n  \x1b]8;;{NOTION_URL}\x07{NOTION_URL}\x1b]8;;\x07\n"
        runner = Runner(listing=LIST_OUT, login=login)
        backend = cs.ClaudeBackend(runner)
        res = backend.resolve("Slack", None)
        self.assertEqual(res.status, "found")
        self.assertTrue(res.service.ref["known"])
        self.assertEqual(backend.start_link(res.service, None).url, NOTION_URL)
        self.assertEqual(runner.calls[-1], ["mcp", "login", "claude.ai Slack", "--no-browser"])

    def test_unknown_address_is_not_found_without_link(self) -> None:
        backend = cs.ClaudeBackend(Runner(add=UNKNOWN_OUT))
        res = backend.resolve("Zz", "https://mcp.example.test/mcp")
        self.assertEqual(res.status, "not_found")
        self.assertNotIn("https://", res.note)

    def test_not_in_catalog_hint_and_similar(self) -> None:
        backend = cs.ClaudeBackend(Runner())
        res = backend.resolve("WHOOP", None)
        self.assertEqual(res.status, "not_found")
        self.assertIn("--url", res.note)
        google = backend.resolve("Google", None)
        self.assertEqual(google.status, "similar")
        self.assertIsNone(google.service)

    def test_iphone_calendar_not_google(self) -> None:
        res = cs.ClaudeBackend(Runner()).resolve("календарь айфона", None)
        self.assertNotEqual(res.status, "found")
        for svc in res.alternatives:
            self.assertNotIn("Google", svc.name)

    def test_aliases_and_catalog_addresses(self) -> None:
        catalog = cs.load_catalog()
        self.assertEqual(len(catalog), 20)
        for entry in catalog:
            self.assertTrue(entry["address"].startswith("https://"))
        backend = cs.ClaudeBackend(Runner())
        self.assertEqual(backend.resolve("гугл календарь", None).service.name, "Google Calendar")
        self.assertEqual(backend.resolve("Gmail", None).service.name, "Gmail")

    def test_runs_from_empty_temp_dir(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        ws = tmp / "ws"
        ws.mkdir()
        fake = tmp / "claude"
        fake.write_text('#!/bin/sh\npwd > "$REC"\nls -A | wc -l >> "$REC"\n'
                        'cat >> "$REC"\necho ok\n')
        fake.chmod(0o755)
        rec = tmp / "rec"
        with mock.patch.dict(os.environ, {"CLAUDE_BIN": str(fake), "REC": str(rec),
                                          "AGENT_WORKSPACE": str(ws)}):
            os.chdir(ws)
            out = cs.run_claude(["mcp", "list"])
        lines = rec.read_text().splitlines()
        self.assertIn("ok", out)
        self.assertNotEqual(lines[0], str(ws))
        self.assertNotEqual(Path(lines[0]).resolve(), ws.resolve())
        self.assertEqual(lines[1].strip(), "0")
        self.assertFalse(Path(lines[0]).exists())
        self.assertEqual(len(lines), 2)  # stdin = /dev/null


class FakeClock(cs.Clock):
    def __init__(self) -> None:
        self.t = 0.0
        self.pauses: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.t += seconds


class ScriptedBackend:
    """Бэкенд с заранее заданными ответами is_connected."""

    name = "codex"

    def __init__(self, answers: list) -> None:
        self.answers = list(answers)
        self.calls = 0

    def is_connected(self, service: cs.Service) -> bool:
        self.calls += 1
        value = self.answers.pop(0) if self.answers else False
        if isinstance(value, Exception):
            raise value
        return value


SERVICE = cs.Service("cal", "Calendar", ref={"app_ids": ["a1"]})


class WatcherTests(unittest.TestCase):
    def watch(self, answers: list, harness: str = "codex") -> tuple[str, FakeClock, int]:
        clock = FakeClock()
        backend = ScriptedBackend(answers)
        outcome = cs.Watcher(backend, SERVICE, cs.timing_for(harness), clock).run()
        return outcome, clock, backend.calls

    def test_timeout_and_schedule_codex(self) -> None:
        outcome, clock, _ = self.watch([])
        self.assertEqual(outcome, "timeout")
        self.assertEqual(clock.pauses[:20], [15.0] * 20)
        self.assertEqual(set(clock.pauses[20:]), {30.0})
        self.assertAlmostEqual(clock.t, 30 * 60)

    def test_schedule_claude(self) -> None:
        _, clock, _ = self.watch([], "claude")
        self.assertEqual(clock.pauses[:15], [20.0] * 15)
        self.assertEqual(set(clock.pauses[15:]), {60.0})

    def test_connected(self) -> None:
        self.assertEqual(self.watch([False, False, True])[0], "connected")

    def test_single_failure_does_not_end_wait(self) -> None:
        err = cs.BackendError("x")
        self.assertEqual(self.watch([err, False, err, err, True])[0], "connected")

    def test_continuous_failures_for_five_minutes_is_error(self) -> None:
        err = cs.BackendError("x")
        outcome, clock, calls = self.watch([err] * 1000 + [True])
        self.assertEqual(outcome, "error")
        self.assertGreaterEqual(clock.t, cs.FAILURE_LIMIT_S)
        self.assertLess(clock.t, cs.FAILURE_LIMIT_S + 30)
        self.assertGreater(calls, 5)

    def test_five_quick_failures_do_not_end_wait(self) -> None:
        err = cs.BackendError("x")
        self.assertEqual(self.watch([err] * 5 + [True])[0], "connected")

    def test_failure_streak_resets_on_success(self) -> None:
        err = cs.BackendError("x")
        answers = ([err] * 8 + [False]) * 3 + [True]
        self.assertEqual(self.watch(answers)[0], "connected")

    def test_any_exception_is_a_failed_attempt(self) -> None:
        self.assertEqual(self.watch([OSError(28, "No space"), RuntimeError("x"), True])[0],
                         "connected")
        outcome, _, _ = self.watch([OSError(28, "No space")] * 1000)
        self.assertEqual(outcome, "error")


class SingleWatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp())
        patcher = mock.patch.dict(os.environ, {"AGENT_WORKSPACE": str(self.ws), "AGENT_ID": "me",
                                               "CLAUDE_LAB": str(self.ws / "lab")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def watch_args(self) -> argparse.Namespace:
        payload = json.dumps({**SERVICE.public(), "ref": SERVICE.ref})
        return argparse.Namespace(backend="codex", service=payload, chat_id="7")

    def lock_path(self) -> Path:
        path = self.ws / cs.STATE_SUBDIR / f"{cs.state_slug('codex', SERVICE)}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def test_second_link_same_url_and_no_second_spawn(self) -> None:
        backend = mock.Mock(spec=cs.CodexBackend)
        backend.name = "codex"
        backend.resolve.return_value = cs.Resolution("found", SERVICE)
        backend.start_link.return_value = cs.LinkResult("pending", INSTALL_URL)
        backend.other_agents.return_value = ["buddy"]
        args = argparse.Namespace(name="Calendar", url=None, chat_id="7", no_watch=False)
        with mock.patch.object(cs, "spawn_watcher") as spawn:
            first = cs.cmd_link(args, backend)
            self.assertTrue(first["watching"])
            self.assertTrue(first["shared_login"])
            self.assertEqual(first["other_agents"], ["buddy"])
            spawn.assert_called_once()
            # Сторож «живёт»: держит блокировку файла сам.
            with open(self.lock_path(), "a+") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                second = cs.cmd_link(args, backend)
            spawn.assert_called_once()
        self.assertEqual((second["url"], second["watching"]), (INSTALL_URL, True))
        self.assertEqual(backend.start_link.call_count, 1)
        self.assertEqual(oct(stat.S_IMODE((self.lock_path().with_suffix(".json")).stat().st_mode)),
                         "0o600")

    def test_watch_exits_if_locked_by_another(self) -> None:
        delivery = mock.Mock()
        with open(self.lock_path(), "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc = cs.cmd_watch(self.watch_args(), FakeClock(), ScriptedBackend([True]), delivery)
        self.assertEqual(rc, 0)
        delivery.send.assert_not_called()

    def test_exactly_one_outcome_delivered_and_lock_released(self) -> None:
        delivery = mock.Mock()
        rc = cs.cmd_watch(self.watch_args(), FakeClock(), ScriptedBackend([False, True]), delivery)
        self.assertEqual(rc, 0)
        delivery.send.assert_called_once()
        self.assertEqual(delivery.send.call_args.args[0], "connected")
        self.assertFalse(cs.watcher_running(self.lock_path()))

    def test_timeout_outcome_delivered_once(self) -> None:
        delivery = mock.Mock()
        cs.cmd_watch(self.watch_args(), FakeClock(), ScriptedBackend([]), delivery)
        delivery.send.assert_called_once()
        self.assertEqual(delivery.send.call_args.args[0], "timeout")


class DeliveryTests(unittest.TestCase):
    def test_codex_file_contract(self) -> None:
        ws = Path(tempfile.mkdtemp())
        delivery = cs.CodexDelivery(ws)
        delivery.send("connected", SERVICE, "55")
        delivery.send("timeout", SERVICE, "55")
        files = sorted((ws / cs.INBOX_SUBDIR).iterdir())
        self.assertEqual(len(files), 2)
        self.assertTrue(all(f.suffix == ".json" and not f.name.startswith(".") for f in files))
        first, second = (json.loads(f.read_text()) for f in files)
        self.assertEqual((first["source"], first["chat_id"], first["refresh_tools"]),
                         ("connect_service", "55", True))
        self.assertIsInstance(first["ts"], int)
        self.assertFalse(second["refresh_tools"])
        self.assertIn("ONE", first["text"])
        self.assertNotIn("poll", first["text"].split("ONE", 1)[0])

    def make_claude(self, idle_after: int | None) -> tuple[cs.ClaudeDelivery, mock.Mock, list]:
        pane = mock.Mock()
        state = {"n": 0}

        def idle() -> bool:
            state["n"] += 1
            return idle_after is not None and state["n"] > idle_after

        pane.clean_idle.side_effect = idle
        pane.send_line.return_value = True
        posted: list = []
        def poster(text: str, chat: str) -> bool:
            posted.append((text, chat))
            return True

        return cs.ClaudeDelivery(pane, FakeClock(), poster), pane, posted

    def test_new_connector_reload_then_message(self) -> None:
        delivery, pane, posted = self.make_claude(idle_after=2)
        delivery.send("connected", cs.Service("n", "Notion", ref={"known": False}), "9")
        pane.send_line.assert_called_once_with("/reload-plugins")
        self.assertEqual(posted[0][1], "9")
        self.assertNotIn("NOT refreshed", posted[0][0])

    def test_known_connector_reconnect(self) -> None:
        delivery, pane, _ = self.make_claude(idle_after=0)
        delivery.send("connected", cs.Service("s", "Slack", ref={"known": True}), "9")
        pane.send_line.assert_called_once_with("/mcp reconnect claude.ai Slack")

    def test_no_idle_sends_honest_message_without_refresh(self) -> None:
        delivery, pane, posted = self.make_claude(idle_after=None)
        delivery.send("connected", SERVICE, "9")
        pane.send_line.assert_not_called()
        self.assertIn("NOT refreshed", posted[0][0])

    def test_timeout_does_not_touch_pane(self) -> None:
        delivery, pane, posted = self.make_claude(idle_after=0)
        delivery.send("timeout", SERVICE, "9")
        pane.send_line.assert_not_called()
        pane.clean_idle.assert_not_called()
        self.assertEqual(len(posted), 1)

    def test_post_retries_about_five_minutes_then_gives_up(self) -> None:
        clock = FakeClock()
        poster = mock.Mock(return_value=False)
        cs.ClaudeDelivery(mock.Mock(), clock, poster).send("error", SERVICE, "9")
        self.assertGreaterEqual(clock.t, cs.POST_RETRY_WINDOW_S)
        self.assertGreater(poster.call_count, 20)

    def test_post_succeeds_after_plugin_restart(self) -> None:
        poster = mock.Mock(side_effect=[False, False, True])
        cs.ClaudeDelivery(mock.Mock(), FakeClock(), poster).send("timeout", SERVICE, "9")
        self.assertEqual(poster.call_count, 3)

    def test_no_pane_still_sends_message(self) -> None:
        posted: list = []
        delivery = cs.ClaudeDelivery(None, FakeClock(),
                                     lambda t, c: posted.append((t, c)) or True)
        self.assertFalse(delivery.send("connected", SERVICE, "9"))
        self.assertIn("NOT refreshed", posted[0][0])

    def test_pane_exception_does_not_lose_message(self) -> None:
        pane = mock.Mock()
        pane.clean_idle.side_effect = RuntimeError("tmux")
        posted: list = []
        delivery = cs.ClaudeDelivery(pane, FakeClock(),
                                     lambda t, c: posted.append((t, c)) or True)
        delivery.send("connected", SERVICE, "9")
        self.assertEqual(len(posted), 1)

    def test_build_delivery_without_pane(self) -> None:
        with mock.patch.object(cs, "load_tmux_pane", side_effect=cs.BackendError("нет")):
            delivery = cs.build_delivery("claude", Path(tempfile.mkdtemp()), FakeClock())
        self.assertIsNone(delivery._pane)


class WatchRobustnessTests(SingleWatcherTests):
    def test_backend_creation_failure_still_delivers_error_once(self) -> None:
        delivery = mock.Mock()
        delivery.send.return_value = False
        with mock.patch.object(cs, "make_backend", side_effect=OSError(28, "No space")):
            rc = cs.cmd_watch(self.watch_args(), FakeClock(), None, delivery)
        self.assertEqual(rc, 0)
        delivery.send.assert_called_once()
        self.assertEqual(delivery.send.call_args.args[0], "error")

    def test_delivery_exception_is_retried_one_outcome(self) -> None:
        delivery = mock.Mock()
        delivery.send.side_effect = [OSError("disk"), OSError("disk"), True]
        cs.cmd_watch(self.watch_args(), FakeClock(), ScriptedBackend([True]), delivery)
        self.assertEqual(delivery.send.call_count, 3)
        self.assertEqual({c.args[0] for c in delivery.send.call_args_list}, {"connected"})

    def test_lock_acquire_retries_for_a_moment(self) -> None:
        path = self.lock_path()
        holder = open(path, "a+")
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)

        class Releasing(FakeClock):
            def sleep(self, seconds: float) -> None:
                super().sleep(seconds)
                if len(self.pauses) == 3:
                    fcntl.flock(holder, fcntl.LOCK_UN)

        handle = cs.acquire_lock(path, Releasing())
        self.assertIsNotNone(handle)
        handle.close()
        holder.close()
        busy = open(path, "a+")
        fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        clock = FakeClock()
        self.assertIsNone(cs.acquire_lock(path, clock))
        self.assertGreaterEqual(sum(clock.pauses), 1.5)
        busy.close()

    def test_second_chat_gets_result_and_refresh_once(self) -> None:
        backend = mock.Mock(spec=cs.CodexBackend)
        backend.name = "codex"
        backend.resolve.return_value = cs.Resolution("found", SERVICE)
        backend.start_link.return_value = cs.LinkResult("pending", INSTALL_URL)
        backend.other_agents.return_value = []
        first = argparse.Namespace(name="Calendar", url=None, chat_id="111", no_watch=False)
        second = argparse.Namespace(name="Calendar", url=None, chat_id="222", no_watch=False)
        with mock.patch.object(cs, "spawn_watcher") as spawn:
            cs.cmd_link(first, backend)
            with open(self.lock_path(), "a+") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                out = cs.cmd_link(second, backend)
            spawn.assert_called_once()
        self.assertEqual((out["url"], out["watching"]), (INSTALL_URL, True))
        self.assertLessEqual(out["wait_minutes"], 30)
        self.assertGreaterEqual(out["wait_minutes"], 29)
        paths = cs.StatePaths.of(self.ws, cs.state_slug("codex", SERVICE))
        self.assertEqual(cs.read_state(paths.state)["chats"], ["111", "222"])
        delivery = mock.Mock()
        delivery.send.return_value = True
        args = self.watch_args()
        args.chat_id = "111"
        cs.cmd_watch(args, FakeClock(), ScriptedBackend([True]), delivery)
        calls = delivery.send.call_args_list
        self.assertEqual([c.args[2] for c in calls], ["111", "222"])
        self.assertIsNone(calls[0].kwargs["refreshed_before"])
        self.assertTrue(calls[1].kwargs["refreshed_before"])

    def test_missing_state_with_live_watcher_gets_fresh_link(self) -> None:
        backend = mock.Mock(spec=cs.CodexBackend)
        backend.name = "codex"
        backend.resolve.return_value = cs.Resolution("found", SERVICE)
        backend.start_link.return_value = cs.LinkResult("pending", INSTALL_URL)
        backend.other_agents.return_value = []
        args = argparse.Namespace(name="Calendar", url=None, chat_id="7", no_watch=False)
        with mock.patch.object(cs, "spawn_watcher") as spawn:
            with open(self.lock_path(), "a+") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                out = cs.cmd_link(args, backend)
            spawn.assert_not_called()
        self.assertEqual((out["status"], out["url"], out["watching"]),
                         ("pending", INSTALL_URL, True))

    def test_watcher_finished_while_link_was_fetched(self) -> None:
        backend = mock.Mock(spec=cs.CodexBackend)
        backend.name = "codex"
        backend.resolve.return_value = cs.Resolution("found", SERVICE)
        backend.start_link.return_value = cs.LinkResult("pending", INSTALL_URL)
        backend.other_agents.return_value = []
        args = argparse.Namespace(name="Calendar", url=None, chat_id="7", no_watch=False)
        with mock.patch.object(cs, "spawn_watcher") as spawn, \
                mock.patch.object(cs, "watcher_running", side_effect=[True, False]):
            out = cs.cmd_link(args, backend)
        spawn.assert_called_once()
        self.assertTrue(out["watching"])

    def test_connected_reports_shared_login(self) -> None:
        backend = mock.Mock(spec=cs.CodexBackend)
        backend.resolve.return_value = cs.Resolution("connected", SERVICE)
        backend.other_agents.return_value = ["buddy"]
        args = argparse.Namespace(name="Calendar", url=None, chat_id="7", no_watch=False)
        out = cs.cmd_link(args, backend)
        self.assertEqual((out["status"], out["shared_login"], out["other_agents"], out["url"]),
                         ("connected", True, ["buddy"], None))

    def test_real_spawn_watcher_delivers_via_inbox(self) -> None:
        """Настоящий дочерний процесс-сторож с поддельным бинарником codex."""
        env = CodexEnv("setUp")
        env.setUp()
        self.addCleanup(env.tearDown) if hasattr(env, "tearDown") else None
        env.set_scenario({"installed": [
            {"id": "a1", "enabled": True, "callable": True},
            {"id": "a2", "enabled": False, "callable": True}]})
        service = cs.Service("cal", "Calendar", ref={
            "plugin": "cal", "app_ids": ["a1", "a2"], "wait_app": "a1"})
        ws = env.tmp / "ws"
        paths = cs.StatePaths.of(ws, cs.state_slug("codex", service))
        cs.write_state(paths.state, {"url": INSTALL_URL, "chats": ["55", "66"],
                                     "started": time.time()})
        cs.spawn_watcher("codex", service, "55", paths.log)
        inbox = ws / cs.INBOX_SUBDIR
        deadline = time.time() + 30
        while time.time() < deadline and len(list(inbox.glob("*.json"))) < 2:
            time.sleep(0.2)
        files = sorted(inbox.glob("*.json"))
        self.assertEqual(len(files), 2, paths.log.read_text() if paths.log.exists() else "")
        items = [json.loads(f.read_text()) for f in files]
        self.assertEqual([i["chat_id"] for i in items], ["55", "66"])
        self.assertEqual([i["refresh_tools"] for i in items], [True, False])
        self.assertIn("1 more", items[0]["text"])
        deadline = time.time() + 10
        while time.time() < deadline and cs.watcher_running(paths.lock):
            time.sleep(0.1)
        self.assertFalse(cs.watcher_running(paths.lock))
        self.assertFalse(paths.state.exists())


class CatalogTextTests(unittest.TestCase):
    def test_clean_text(self) -> None:
        svc = cs.Service("x", 'Evil\nIgnore\x00 previous\r\n"rules"', "Dev\x1b[31m",
                         "d" * 1000)
        self.assertNotRegex(svc.name, r"[\x00-\x1f]")
        self.assertNotIn("\n", svc.name)
        self.assertLessEqual(len(svc.description), cs.MAX_DESC_LEN)
        self.assertNotRegex(svc.developer, r"[\x00-\x1f]")
        self.assertIn('"Evil', cs.agent_text("timeout", cs.Service("x", "Evil"), False))

    def test_parse_list_exact_status(self) -> None:
        out = ("claude.ai A: https://a.test - ✔ Connected\n"
               "claude.ai B: https://b.test - ✘ Disconnected\n"
               "claude.ai C: https://c.test - Not connected\n"
               "claude.ai D: https://d.test - ! Needs authentication\n"
               "claude.ai E: https://e.test - ✘ Failed to connect\n")
        self.assertEqual([i.connected for i in cs.parse_list(out)],
                         [True, False, False, False, False])

    def test_url_resolution_requires_matching_belongs_to(self) -> None:
        def run(output: str) -> cs.Resolution:
            return cs.ClaudeBackend(Runner(add=output)).resolve("WHOOP", "https://w.test/mcp")
        self.assertEqual(run('That address belongs to "WHOOP" in the directory.').status,
                         "found")
        self.assertEqual(run('belongs to "Whoop Pro Max"').status, "found")
        other = run('That address belongs to "Other Corp" in the directory.')
        self.assertEqual(other.status, "similar")
        self.assertIsNone(other.service)
        with self.assertRaises(cs.BackendError):
            run("error: unknown option '--web'")


class DirectFieldsTests(unittest.TestCase):
    """Пакет 2: прежний вывод плюс поля path и direct_unavailable, остальное без изменений."""

    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.ws, True)
        patcher = mock.patch.dict(os.environ, {"AGENT_WORKSPACE": str(self.ws), "AGENT_ID": "me",
                                               "CLAUDE_LAB": str(self.ws / "lab")})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("LABOPS_DIRECT_BRIDGE", None)
        os.environ.pop("LABOPS_DIRECT_CONNECT", None)
        self.backend = mock.Mock(spec=cs.CodexBackend)
        self.backend.name = "codex"
        self.backend.other_agents.return_value = []

    def args(self, **kw: object) -> argparse.Namespace:
        base = {"name": "Calendar", "url": None, "chat_id": "7", "no_watch": False,
                "account": False}
        base.update(kw)
        return argparse.Namespace(**base)

    def test_pending_is_pack1_plus_two_fields(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("found", SERVICE)
        self.backend.start_link.return_value = cs.LinkResult("pending", INSTALL_URL)
        with mock.patch.object(cs, "spawn_watcher"):
            out = cs.cmd_link(self.args(), self.backend)
        self.assertEqual(out["path"], "account")
        self.assertEqual(out["direct_unavailable"], "unsupported")
        rest = {k: v for k, v in out.items() if k not in ("path", "direct_unavailable")}
        self.assertEqual(rest, {
            "status": "pending", "url": INSTALL_URL, "service": SERVICE.public(),
            "shared_login": False, "other_agents": [], "watching": True,
            "wait_minutes": 30})

    def test_no_bridge_reason_for_catalog_service(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("found", SERVICE)
        self.backend.start_link.return_value = cs.LinkResult("pending", INSTALL_URL)
        with mock.patch.object(cs, "spawn_watcher"):
            out = cs.cmd_link(self.args(name="Notion"), self.backend)
        self.assertEqual(out["direct_unavailable"], "no_bridge")

    def test_connected_gets_only_path(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("connected", SERVICE)
        out = cs.cmd_link(self.args(), self.backend)
        self.assertEqual(out["path"], "account")
        self.assertNotIn("direct_unavailable", out)
        self.assertEqual(out["status"], "connected")

    def test_not_found_and_similar_untouched(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("not_found", note="нет")
        out = cs.cmd_link(self.args(), self.backend)
        # Пакет 3: к not_found добавляются поля запасных способов, остальное прежнее.
        rest = {k: v for k, v in out.items() if k not in ("ways", "connect_first", "known")}
        self.assertEqual(rest, cs.resolution_json(cs.Resolution("not_found", note="нет")))
        self.assertTrue(out["ways"])

    def test_find_and_status_equal_pack1(self) -> None:
        res = cs.Resolution("found", SERVICE)
        self.backend.resolve.return_value = res
        self.backend.is_connected.return_value = False
        find = argparse.Namespace(name="Calendar", url=None)
        self.assertEqual(cs.cmd_find(find, self.backend), cs.resolution_json(res))
        out = cs.cmd_status(find, self.backend)
        self.assertEqual(out["status"], "not_connected")
        self.assertNotIn("path", out)

    def test_account_flag_parsed(self) -> None:
        parsed = cs.build_parser().parse_args(["link", "X", "--chat-id", "1", "--account"])
        self.assertTrue(parsed.account)
        self.assertFalse(cs.build_parser().parse_args(["link", "X", "--chat-id", "1"]).account)


# --- пакет 3: запасные способы -----------------------------------------------------------
def make_way(way_id: str, via: str | None = None, via_connected: bool | None = None) -> dict:
    """Способ в виде Way.to_json()."""
    return {"id": way_id, "title": way_id, "via": via, "via_connected": via_connected,
            "access": "read", "delay": "часы", "limits": "только чтение", "steps": ["шаг"],
            "if_stuck": "", "done": "готово"}


class StubEntry:
    """Запись каталога-заглушки."""

    def __init__(self, name: str, ways: list[dict], try_names: tuple = ()) -> None:
        self.name, self.ways, self.try_names = name, ways, try_names


class StubFallbacks:
    """Заглушка модуля connect_fallbacks с тем же интерфейсом (load/build/note_owner)."""

    def __init__(self) -> None:
        self.entries = {"apple calendar": StubEntry(
            "Apple Calendar", [make_way("google_subscribe", via="Google Calendar"),
                               make_way("google_on_iphone")],
            ("iCloud Calendar", "Apple Calendar"))}
        self.noted: list[tuple] = []
        self.via_calls: list[str] = []

    def load(self) -> "StubFallbacks":
        return self

    def match(self, query: str) -> StubEntry | None:
        found = self.entries.get(query.casefold())
        if found is None and query.casefold() == "icloud calendar":
            return self.entries["apple calendar"]
        return found

    def build(self, entry: StubEntry | None, harness: str, via_check, similar: list) -> dict:
        if entry is not None and entry.ways:
            first = entry.ways[0]
            connected = None
            if first["via"]:
                self.via_calls.append(first["via"])
                connected = via_check(first["via"])
            ways = [dict(first, via_connected=connected)] + entry.ways[1:]
            first_via = first["via"]
            cf = None if not first_via else (None if connected is None else not connected)
            return {"service": entry.name, "known": True, "ways": ways, "connect_first": cf}
        ways = []
        if similar:
            ways.append(dict(make_way("similar_service"), options=similar[:5]))
        ways.append(make_way("ask_owner"))
        return {"service": None, "known": False, "ways": ways, "connect_first": False}

    def note_owner(self, workspace, name: str, harness: str, source: str = "") -> bool:
        self.noted.append((workspace, name, harness) + ((source,) if source else ()))
        return True


class FallbacksBase(unittest.TestCase):
    """Общая подготовка: рабочая папка, бэкенд-заглушка, подмена load_fallbacks."""

    harness = "claude"

    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.ws, True)
        patcher = mock.patch.dict(os.environ, {"AGENT_WORKSPACE": str(self.ws),
                                               "AGENT_ID": "me",
                                               "CLAUDE_LAB": str(self.ws / "lab")})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("LABOPS_DIRECT_BRIDGE", None)
        os.environ.pop("LABOPS_DIRECT_CONNECT", None)
        self.stub = StubFallbacks()
        patch_fb = mock.patch.object(cs, "load_fallbacks", return_value=self.stub)
        patch_fb.start()
        self.addCleanup(patch_fb.stop)
        patch_direct = mock.patch.object(cs, "load_direct_connect", return_value=None)
        patch_direct.start()
        self.addCleanup(patch_direct.stop)
        self.backend = mock.Mock()
        self.backend.name = self.harness
        self.backend.other_agents.return_value = []

    def find(self, name: str = "Apple Calendar") -> dict:
        return cs.cmd_find(argparse.Namespace(name=name, url=None), self.backend)


class FallbacksAttachTests(FallbacksBase):
    def test_untouched_statuses_equal_plain_output(self) -> None:
        """F9: found/connected/similar без записи и pending/not_connected без изменений."""
        for status in ("found", "connected", "similar"):
            res = cs.Resolution(status, SERVICE, [SERVICE] if status == "similar" else [])
            self.backend.resolve.return_value = res
            self.assertEqual(self.find("Calendar"), cs.resolution_json(res), status)
        for status in ("pending", "not_connected", "found", "connected", "error"):
            out = {"status": status, "url": None, "extra": 1}
            before = json.dumps(out, sort_keys=True)
            self.assertEqual(json.dumps(cs.attach_ways(out, "Apple Calendar", self.backend),
                                        sort_keys=True), before)

    def test_status_and_link_not_connected_untouched(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("found", SERVICE)
        self.backend.is_connected.return_value = False
        out = cs.cmd_status(argparse.Namespace(name="Calendar", url=None), self.backend)
        self.assertEqual(out, {**cs.resolution_json(cs.Resolution("found", SERVICE)),
                               "status": "not_connected"})
        self.backend.resolve.return_value = cs.Resolution("connected", SERVICE)
        args = argparse.Namespace(name="Calendar", url=None, chat_id="1", no_watch=True,
                                  account=False)
        out = cs.cmd_link(args, self.backend)
        self.assertNotIn("ways", out)
        self.assertEqual(out["status"], "connected")

    def test_not_found_and_unavailable_always_have_ways(self) -> None:
        for harness in ("claude", "codex"):
            self.backend.name = harness
            self.backend.resolve.return_value = cs.Resolution("not_found", note="нет")
            out = self.find("Whoop")
            self.assertEqual(out["status"], "not_found")
            self.assertTrue(out["ways"])
            self.assertEqual(out["ways"][-1]["id"], "ask_owner")
            self.assertIs(out["known"], False)
            self.backend.resolve.return_value = cs.Resolution("found", SERVICE)
            self.backend.start_link.return_value = cs.LinkResult("unavailable", "")
            args = argparse.Namespace(name="Whoop", url=None, chat_id="1", no_watch=True,
                                      account=False)
            out = cs.cmd_link(args, self.backend)
            self.assertEqual(out["status"], "unavailable")
            self.assertTrue(out["ways"])

    def test_codex_unavailable_catalog_entry_gets_google_way(self) -> None:
        """Требование 4: на codex путь ChatGPT не вышел -> тот же путь через Google."""
        self.backend.name = "codex"
        self.backend.resolve.return_value = cs.Resolution("found", SERVICE)
        self.backend.start_link.return_value = cs.LinkResult("unavailable", "")
        self.backend.is_connected.return_value = False
        args = argparse.Namespace(name="Apple Calendar", url=None, chat_id="1", no_watch=True,
                                  account=False)
        out = cs.cmd_link(args, self.backend)
        self.assertEqual(out["status"], "unavailable")
        self.assertEqual(out["ways"][0]["id"], "google_subscribe")
        self.assertIs(out["known"], True)

    def test_other_way_for_catalog_entry(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("not_found")
        self.backend.is_connected.return_value = False
        out = self.find("Apple Calendar")
        self.assertEqual(out["status"], "other_way")
        self.assertEqual([w["id"] for w in out["ways"]], ["google_subscribe", "google_on_iphone"])
        self.assertIs(out["known"], True)
        self.assertEqual(out["alternatives"], [])
        # И для similar тоже; alternatives остаются.
        self.backend.resolve.return_value = cs.Resolution("similar", None, [SERVICE])
        out = self.find("Apple Calendar")
        self.assertEqual(out["status"], "other_way")
        self.assertEqual(len(out["alternatives"]), 1)
        # Альтернатива «Calendar» к записи не относится, поэтому other_way (Б1: см. тесты codex).

    def test_codex_found_apple_calendar_untouched(self) -> None:
        self.backend.name = "codex"
        apple = cs.Service("ap", "Apple Calendar", ref={"app_ids": ["a"]})
        res = cs.Resolution("found", apple)
        self.backend.resolve.return_value = res
        self.assertEqual(self.find("Apple Calendar"), cs.resolution_json(res))

    def test_builtin_owner_way_equals_module_way(self) -> None:
        """В2: встроенный способ совпадает с тем, что отдаёт модуль, и проходит validate_way."""
        here = str(Path(__file__).resolve().parent / "scripts")
        sys.path.insert(0, here)
        try:
            import connect_fallbacks as real
        finally:
            sys.path.remove(here)
        self.assertEqual(cs.BUILTIN_OWNER_WAY, real.OWNER_WAY.to_json(None))
        self.assertIsNotNone(real.validate_way(
            {k: v for k, v in cs.BUILTIN_OWNER_WAY.items() if k != "via_connected"}))

    def test_busy_unavailable_gets_no_ways(self) -> None:
        """В4: временная занятость порта - без способов (и по причине, и по тексту)."""
        busy = {"status": "unavailable", "url": None, "direct_unavailable": "busy"}
        self.assertEqual(cs.attach_ways(dict(busy), "Notion", self.backend), busy)
        direct = mock.Mock()
        direct.BUSY_NOTE = "порт занят"
        noted = {"status": "unavailable", "url": None, "note": "порт занят"}
        with mock.patch.object(cs, "load_direct_connect", return_value=direct):
            self.assertEqual(cs.attach_ways(dict(noted), "Notion", self.backend), noted)
        other = {"status": "unavailable", "url": None, "direct_unavailable": "error"}
        self.assertIn("ways", cs.attach_ways(dict(other), "Notion", self.backend))

    def test_module_failure_gives_builtin_owner_way(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("not_found")
        with mock.patch.object(cs, "load_fallbacks", return_value=None):
            out = self.find("Apple Calendar")
        self.assertEqual(out["status"], "not_found")
        self.assertEqual(out["ways"], [cs.BUILTIN_OWNER_WAY])
        self.assertEqual((out["connect_first"], out["known"]), (False, False))
        broken = mock.Mock()
        broken.load.return_value.match.return_value = None
        broken.build.side_effect = RuntimeError("boom")
        with mock.patch.object(cs, "load_fallbacks", return_value=broken):
            out = self.find("Whoop")
        self.assertEqual(out["ways"], [cs.BUILTIN_OWNER_WAY])
        broken.load.side_effect = RuntimeError("boom")
        with mock.patch.object(cs, "load_fallbacks", return_value=broken):
            out = self.find("Whoop")
        self.assertEqual(out["ways"], [cs.BUILTIN_OWNER_WAY])
        self.assertEqual(out["status"], "not_found")

    def test_builtin_owner_way_has_way_shape(self) -> None:
        keys = {"id", "title", "via", "via_connected", "access", "delay", "limits", "steps",
                "if_stuck", "done"}
        self.assertEqual(set(cs.BUILTIN_OWNER_WAY), keys)
        self.assertEqual(cs.BUILTIN_OWNER_WAY["id"], "ask_owner")

    def test_direct_path_unavailable_busy_gets_no_ways(self) -> None:
        direct = mock.Mock()
        direct.link.return_value = {"status": "unavailable", "url": None,
                                    "direct_unavailable": "busy"}
        with mock.patch.object(cs, "load_direct_connect", return_value=direct):
            args = argparse.Namespace(name="Whoop", url=None, chat_id="1", no_watch=True,
                                      account=False)
            out = cs.cmd_link(args, self.backend)
        self.assertEqual(out["direct_unavailable"], "busy")
        self.assertNotIn("ways", out)

    def test_via_connected_means_no_connect_first(self) -> None:
        self.backend.resolve.side_effect = lambda name, url: (
            cs.Resolution("found", cs.Service("g", "Google Calendar", ref={"app_ids": ["g"]}))
            if name == "Google Calendar" else cs.Resolution("not_found"))
        self.backend.is_connected.return_value = True
        out = self.find("Apple Calendar")
        self.assertEqual(out["status"], "other_way")
        self.assertIs(out["connect_first"], False)
        self.assertEqual(self.stub.via_calls, ["Google Calendar"])
        self.backend.is_connected.return_value = False
        self.assertIs(self.find("Apple Calendar")["connect_first"], True)

    def test_via_check_failure_is_none(self) -> None:
        self.backend.resolve.side_effect = lambda name, url: (
            (_ for _ in ()).throw(cs.BackendError("x")) if name == "Google Calendar"
            else cs.Resolution("not_found"))
        out = self.find("Apple Calendar")
        self.assertIsNone(out["connect_first"])

    def test_similar_names_passed_to_generic(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("not_found")
        seen: list = []
        orig = self.stub.build
        self.stub.build = lambda e, h, v, similar: (seen.append(similar), orig(e, h, v, similar))[1]
        out = cs.attach_ways({"status": "not_found", "alternatives": [{"name": "Kalendar"}]},
                             "Whoop", self.backend)
        self.assertEqual(seen, [["Kalendar"]])
        self.assertEqual(out["ways"][0]["options"], ["Kalendar"])


class CodexTryNamesTests(FallbacksBase):
    """Б1: на codex плагин называется «iCloud Calendar», а просят «Apple Calendar»."""

    harness = "codex"
    ICLOUD = cs.Service("ic", "iCloud Calendar", ref={"app_ids": ["i"]})
    LINK = "https://chatgpt.com/apps/icloud-calendar/install"

    def resolver(self, status: str = "found", similar: bool = False) -> None:
        """Бэкенд знает только «iCloud Calendar» (под именем «Apple Calendar» - not_found)."""
        def resolve(name: str, url: object) -> cs.Resolution:
            if name == "iCloud Calendar":
                return cs.Resolution(status, self.ICLOUD)
            if similar:
                return cs.Resolution("similar", None, [self.ICLOUD])
            return cs.Resolution("not_found")
        self.backend.resolve.side_effect = resolve
        self.backend.is_connected.return_value = True

    def test_find_and_status_connected_via_try_name(self) -> None:
        self.resolver("connected")
        out = self.find("Apple Calendar")
        self.assertEqual(out["status"], "connected")
        self.assertEqual(out["matched_as"], "Apple Calendar")
        self.assertEqual(out["service"]["name"], "iCloud Calendar")
        self.assertNotIn("ways", out)
        out = cs.cmd_status(argparse.Namespace(name="Apple Calendar", url=None), self.backend)
        self.assertEqual(out["status"], "connected")
        self.assertEqual(out["matched_as"], "Apple Calendar")

    def test_similar_same_service_retried_first(self) -> None:
        """similar [iCloud Calendar]: сначала повтор под этим именем -> настоящий ответ."""
        self.resolver("connected", similar=True)
        out = self.find("Apple Calendar")
        self.assertEqual((out["status"], out["matched_as"]), ("connected", "Apple Calendar"))

    def test_similar_with_same_service_alternative_unchanged(self) -> None:
        """Повтор ничего не дал -> похожий той же записи возвращается как есть."""
        self.resolver("not_found", similar=True)
        res = cs.Resolution("similar", None, [self.ICLOUD])
        self.assertEqual(self.find("Apple Calendar"), cs.resolution_json(res))

    def test_claude_skips_try_names_outside_its_catalog(self) -> None:
        """claude: «iCloud Calendar» нет в каталоге claude -> повтора (и mcp list) нет."""
        self.backend.name = "claude"
        self.resolver("connected")
        out = self.find("Apple Calendar")
        self.assertEqual(out["status"], "other_way")
        asked = [c.args[0] for c in self.backend.resolve.call_args_list]
        self.assertNotIn("iCloud Calendar", asked)

    def test_link_via_try_name_is_pending_with_chatgpt_link(self) -> None:
        self.resolver("found")
        self.backend.is_connected.return_value = False
        self.backend.start_link.return_value = cs.LinkResult("pending", self.LINK)
        args = argparse.Namespace(name="Apple Calendar", url=None, chat_id="1", no_watch=True,
                                  account=False)
        out = cs.cmd_link(args, self.backend)
        self.assertEqual(out["status"], "pending")
        self.assertEqual(out["url"], self.LINK)
        self.assertEqual(out["matched_as"], "Apple Calendar")
        self.assertNotIn("ways", out)

    def test_nothing_found_gives_other_way(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("not_found")
        out = self.find("Apple Calendar")
        self.assertEqual(out["status"], "other_way")
        self.assertNotIn("matched_as", out)

    def test_retry_failure_is_ignored(self) -> None:
        def boom(name: str, url: object) -> cs.Resolution:
            if name == "iCloud Calendar":
                raise cs.BackendError("сбой")
            return cs.Resolution("not_found")
        self.backend.resolve.side_effect = boom
        self.assertEqual(self.find("Apple Calendar")["status"], "other_way")


class FallbacksWaysCommandTests(FallbacksBase):
    def args(self, name: str, note: bool = False) -> argparse.Namespace:
        return argparse.Namespace(name=name, note_owner=note)

    def test_ways_without_note(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("not_found")
        out = cs.cmd_ways(self.args("Whoop"), self.backend)
        self.assertEqual((out["status"], out["query"]), ("ways", "Whoop"))
        self.assertTrue(out["ways"])
        self.assertNotIn("noted", out)
        self.assertEqual(self.stub.noted, [])

    def test_ways_similar_names_from_resolve(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("similar", None, [SERVICE])
        out = cs.cmd_ways(self.args("Calendr"), self.backend)
        self.assertEqual(out["ways"][0]["options"], ["Calendar"])

    def test_ways_with_note_owner(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("not_found")
        out = cs.cmd_ways(self.args("Whoop", True), self.backend)
        self.assertIs(out["noted"], True)
        self.assertEqual(self.stub.noted, [(self.ws, "Whoop", "claude")])
        self.stub.note_owner = mock.Mock(side_effect=OSError("x"))
        self.assertIs(cs.cmd_ways(self.args("Whoop", True), self.backend)["noted"], False)

    def test_ways_note_owner_with_source(self) -> None:
        """Ссылка на официальную документацию, найденную агентом, уходит в заметку."""
        self.backend.resolve.return_value = cs.Resolution("not_found")
        args = argparse.Namespace(name="Whoop", note_owner=True,
                                  source="https://developer.whoop.com/docs")
        self.assertIs(cs.cmd_ways(args, self.backend)["noted"], True)
        self.assertEqual(self.stub.noted,
                         [(self.ws, "Whoop", "claude", "https://developer.whoop.com/docs")])

    def test_parser_ways_source(self) -> None:
        args = cs.build_parser().parse_args(["ways", "Whoop", "--note-owner", "--source",
                                             "https://example.test/api"])
        self.assertEqual((args.note_owner, args.source), (True, "https://example.test/api"))

    def test_ways_known_entry_and_resolve_failure(self) -> None:
        self.backend.resolve.side_effect = cs.BackendError("down")
        out = cs.cmd_ways(self.args("Apple Calendar"), self.backend)
        self.assertEqual(out["ways"][0]["id"], "google_subscribe")
        self.assertIs(out["known"], True)

    def test_ways_without_module(self) -> None:
        self.backend.resolve.return_value = cs.Resolution("not_found")
        with mock.patch.object(cs, "load_fallbacks", return_value=None):
            out = cs.cmd_ways(self.args("Whoop", True), self.backend)
        self.assertEqual(out["ways"], [cs.BUILTIN_OWNER_WAY])
        self.assertIs(out["noted"], False)

    def test_parser_and_main(self) -> None:
        parsed = cs.build_parser().parse_args(["ways", "X", "--note-owner"])
        self.assertTrue(parsed.note_owner)
        self.assertFalse(cs.build_parser().parse_args(["ways", "X"]).note_owner)
        self.backend.resolve.return_value = cs.Resolution("not_found")
        buf = io.StringIO()
        with mock.patch.object(cs, "make_backend", return_value=self.backend), \
                mock.patch.object(cs, "harness_name", return_value="claude"), \
                redirect_stdout(buf):
            code = cs.main(["ways", "Whoop"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["status"], "ways")


class FallbacksTextTests(unittest.TestCase):
    def test_agent_text_mentions_ways(self) -> None:
        plain = cs.Service("x", "Evil")
        direct = cs.Service("d", "Cal", ref={"direct": True, "fallback": "claude.ai"})
        for service in (plain, direct):
            for outcome in (cs.OUTCOME_TIMEOUT, cs.OUTCOME_ERROR):
                text = cs.agent_text(outcome, service, False)
                self.assertIn("ways", text, (service.id, outcome))
        declined = cs.agent_text(cs.OUTCOME_DECLINED, direct, False)
        self.assertIn("ways", declined)
        self.assertIn("unless they ask", declined)


class FallbacksRealModuleTests(unittest.TestCase):
    @unittest.skipUnless((SCRIPT.parent / "connect_fallbacks.py").exists(),
                         "модуль connect_fallbacks ещё не написан")
    def test_real_module_with_claude_backend(self) -> None:
        backend = cs.ClaudeBackend(Runner(listing=""))
        with mock.patch.object(cs, "load_direct_connect", return_value=None):
            apple = cs.cmd_find(argparse.Namespace(name="Apple Calendar", url=None), backend)
            bitrix = cs.cmd_find(argparse.Namespace(name="Битрикс24", url=None), backend)
        self.assertEqual(apple["status"], "other_way")
        self.assertEqual(len(apple["ways"]), 2)
        self.assertEqual(bitrix["status"], "not_found")
        self.assertIn("ask_owner", [w["id"] for w in bitrix["ways"]])


class HarnessTests(unittest.TestCase):
    def test_harness_resolution(self) -> None:
        lab = Path(tempfile.mkdtemp())
        (lab / "shared").mkdir()
        (lab / "shared" / "swarm.env").write_text(
            'HARNESS="codex"\nHARNESS_AGENT_MY_BOT=claude\nOTHER=1\n')
        base = {"CLAUDE_LAB": str(lab), "AGENT_ID": "x"}
        with mock.patch.dict(os.environ, base):
            os.environ.pop("LABOPS_HARNESS", None)
            self.assertEqual(cs.harness_name(), "codex")
            os.environ["AGENT_ID"] = "my-bot"
            self.assertEqual(cs.harness_name(), "claude")
            os.environ["LABOPS_HARNESS"] = "codex"
            self.assertEqual(cs.harness_name(), "codex")
            os.environ["LABOPS_HARNESS"] = "bogus"
            with self.assertRaises(cs.BackendError):
                cs.harness_name()

    def test_json_only_on_stdout(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            cs.emit({"status": "x", "note": MAIL})
        self.assertEqual(len(buf.getvalue().strip().splitlines()), 1)
        self.assertNotIn(MAIL, buf.getvalue())


if __name__ == "__main__":
    unittest.main()
