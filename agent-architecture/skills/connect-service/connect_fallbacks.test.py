#!/usr/bin/env python3
"""Тесты connect_fallbacks.py: каталог, проверка текстов, сборка ответа, заметка владельцу."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

SCRIPT = Path(__file__).with_name("scripts") / "connect_fallbacks.py"
spec = importlib.util.spec_from_file_location("connect_fallbacks", SCRIPT)
cf = importlib.util.module_from_spec(spec)
sys.modules["connect_fallbacks"] = cf
spec.loader.exec_module(cf)

REAL_FILE = SCRIPT.with_name("fallbacks.json")
DAY = 24 * 3600.0
T0 = 1_800_000_000.0

GOOD: dict = {
    "id": "test_way", "title": "Способ", "via": "Google Calendar", "access": "read",
    "delay": "Сразу.", "limits": "Только чтение.", "steps": ["Откройте «Добавить по URL»."],
    "if_stuck": "", "done": "Готово.",
}


def way(**over: object) -> dict:
    """Копия годного способа с заменами."""
    raw = copy.deepcopy(GOOD)
    raw.update(over)
    return raw


def all_texts(w: cf.Way) -> list[str]:
    """Все тексты способа."""
    return [w.title, w.delay, w.limits, w.if_stuck, w.done, *w.steps]


class RealFileTests(unittest.TestCase):
    """Настоящий fallbacks.json."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cat = cf.load()

    def test_apple_by_name_and_aliases(self) -> None:
        for q in ("Apple Calendar", "apple calendar", "календарь айфона", "Календарь iCloud",
                  "эпл календарь", "iCloud Calendar", "календарь на айфоне", "iPhone календарь"):
            entry = self.cat.match(q)
            self.assertIsNotNone(entry, q)
            self.assertEqual(entry.name, "Apple Calendar")

    def test_apple_two_ways_valid(self) -> None:
        entry = self.cat.match("Apple Calendar")
        self.assertEqual(len(entry.ways), 2)
        raw = json.loads(REAL_FILE.read_text(encoding="utf-8"))
        for item in raw["services"][0]["ways"]:
            self.assertIsNotNone(cf.validate_way(item))

    def test_app_only(self) -> None:
        for q in ("Instagram", "инста", "Threads", "тредс"):
            entry = self.cat.match(q)
            self.assertIsNotNone(entry, q)
            self.assertTrue(entry.app_only)
            self.assertEqual(entry.ways, ())

    def test_unknown_and_empty(self) -> None:
        self.assertIsNone(self.cat.match("Notion"))
        self.assertIsNone(self.cat.match(""))
        self.assertIsNone(self.cat.match("!!!"))

    def test_generic_has_owner_way(self) -> None:
        ids = [w.id for w in self.cat.generic]
        self.assertIn("ask_owner", ids)
        self.assertIn("similar_service", ids)

    def test_real_texts_clean(self) -> None:
        ways = [w for e in self.cat.entries for w in e.ways] + self.cat.generic
        for w in ways:
            for text in all_texts(w):
                self.assertFalse(cf._FORBIDDEN_RE.search(cf._QUOTED_RE.sub(" ", text)), text)


class LoadTests(unittest.TestCase):
    """Битый и отсутствующий файл."""

    def check_only_owner(self, cat: cf.Catalog) -> None:
        self.assertEqual(cat.entries, [])
        self.assertEqual([w.id for w in cat.generic], ["ask_owner"])

    def test_missing(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            self.check_only_owner(cf.load(Path(d) / "нет.json"))

    def test_broken_and_wrong_root(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            for text in ("{не json", "[]", "42", ""):
                p = Path(d) / "x.json"
                p.write_text(text, encoding="utf-8")
                self.check_only_owner(cf.load(p))

    def test_bad_ways_dropped(self) -> None:
        data = {
            "services": [
                {"name": "A", "aliases": ["а"], "ways": [GOOD, way(access="x")]},
                {"name": "B", "ways": [way(id="BAD")]},
                {"name": "C", "app_only": True, "ways": [way(id="BAD")]},
                "мусор",
            ],
            "generic": [way(id="ask_owner", steps=[])],
        }
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.json"
            p.write_text(json.dumps(data), encoding="utf-8")
            cat = cf.load(p)
        self.assertEqual([e.name for e in cat.entries], ["A", "C"])
        self.assertEqual(len(cat.entries[0].ways), 1)
        self.assertEqual(cat.entries[1].ways, ())
        self.assertEqual([w.id for w in cat.generic], ["ask_owner"])
        self.assertEqual(cat.generic[0], cf.OWNER_WAY)


class ValidateTests(unittest.TestCase):
    """Правила validate_way."""

    def bad(self, **over: object) -> None:
        self.assertIsNone(cf.validate_way(way(**over)), over)

    def test_good(self) -> None:
        w = cf.validate_way(GOOD)
        self.assertIsNotNone(w)
        self.assertEqual(w.steps, ("Откройте «Добавить по URL».",))

    def test_any_foreign_zone_and_invisible_chars(self) -> None:
        # Чужой домен в любой зоне и невидимые символы (нулевая ширина, смена направления).
        self.bad(title="Откройте evil.dev")
        self.bad(title="Откройте www.evil.co")
        self.bad(title="Готово\u200b")
        self.bad(done="Готово\u202e")

    def test_not_dict_and_missing_field(self) -> None:
        self.assertIsNone(cf.validate_way(None))
        self.assertIsNone(cf.validate_way([GOOD]))
        for key in GOOD:
            raw = way()
            del raw[key]
            self.assertIsNone(cf.validate_way(raw), key)

    def test_forbidden_outside_quotes(self) -> None:
        for word in ("URL", "mcp", "OAuth", "CalDAV", "ICS", "iCal", "webcal", "API", "JSON",
                     "токен", "Token", "пароль", "password", "ключ доступа"):
            self.bad(steps=[f"Вставьте {word} сюда."])
            self.bad(title=f"{word}")
            self.bad(if_stuck=f"Нужен {word}.")

    def test_forbidden_inside_quotes_ok(self) -> None:
        for field in ("title", "limits", "delay", "done"):
            self.assertIsNotNone(cf.validate_way(way(**{field: "Нажмите «Добавить по URL»."})))
        self.assertIsNotNone(cf.validate_way(way(if_stuck="Слово перед «://» замените.")))

    def test_whole_words_only(self) -> None:
        self.assertIsNotNone(cf.validate_way(way(steps=["Нажмите «Скопировать» и ics-подобное"
                                                        .replace("ics-подобное", "лапша")])))
        self.assertIsNotNone(cf.validate_way(way(steps=["Откройте капитан и мцп."])))

    def test_domains(self) -> None:
        ok = ["Откройте calendar.google.com.", "Зайдите на icloud.com и выйдите.",
              "Откройте https://calendar.google.com сейчас."]
        for text in ok:
            self.assertIsNotNone(cf.validate_way(way(steps=[text])), text)
        for text in ["Откройте evil.com.", "Зайдите на site.ru", "Тут foo.io", "x.app и y.net",
                     "a.org", "Откройте http://calendar.google.com.evil.example/x",
                     "https://evil.test/путь", "mail.icloud.com.evil.com"]:
            self.bad(steps=[text])

    def test_steps_count(self) -> None:
        self.bad(steps=[])
        self.bad(steps=["шаг"] * 7)
        self.bad(steps="шаг")
        self.assertIsNotNone(cf.validate_way(way(steps=["шаг"] * 6)))

    def test_lengths(self) -> None:
        long = "я" * 401
        for field in ("title", "delay", "limits", "done", "if_stuck"):
            self.bad(**{field: long})
        self.bad(steps=[long])
        self.bad(steps=[""])
        for field in ("title", "delay", "limits", "done"):
            self.bad(**{field: ""})
        self.assertIsNotNone(cf.validate_way(way(if_stuck="")))
        self.assertIsNotNone(cf.validate_way(way(title="я" * 400)))

    def test_control_chars(self) -> None:
        for ch in ("\x00", "\n", "\t", "\x1b", "\x7f", "\u2028"):
            self.bad(title=f"а{ch}б")
            self.bad(steps=[f"а{ch}б"])
            self.bad(if_stuck=f"а{ch}б")

    def test_id_access_via(self) -> None:
        for bad_id in ("", "A", "a-b", "a1", "я", "a" * 41, 5, None):
            self.bad(id=bad_id)
        self.bad(access="write")
        self.bad(via=5)
        self.bad(via="")
        self.assertIsNotNone(cf.validate_way(way(via=None)))
        self.assertIsNotNone(cf.validate_way(way(id="a" * 40)))

    def test_to_json(self) -> None:
        item = cf.validate_way(GOOD).to_json(True)
        self.assertEqual(
            set(item),
            {"id", "title", "via", "via_connected", "access", "delay", "limits", "steps",
             "if_stuck", "done"},
        )
        self.assertIs(item["via_connected"], True)
        self.assertIsInstance(item["steps"], list)


class BuildTests(unittest.TestCase):
    """Сборка ответа."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cat = cf.load()
        cls.apple = cls.cat.match("Apple Calendar")

    def build(self, answer: object, similar: list[str] | None = None,
              entry: cf.Entry | None = None) -> dict:
        def check(_via: str) -> bool | None:
            if isinstance(answer, Exception):
                raise answer
            return answer  # type: ignore[return-value]
        return cf.build(entry, "claude", check, similar or [])

    def test_connect_first(self) -> None:
        cases = [(True, False), (False, True), (None, None), (RuntimeError("x"), None)]
        for answer, expected in cases:
            out = self.build(answer, entry=self.apple)
            self.assertIs(out["connect_first"], expected, answer)
            self.assertEqual(out["service"], "Apple Calendar")
            self.assertTrue(out["known"])
            self.assertEqual([w["id"] for w in out["ways"]],
                             ["google_subscribe", "google_on_iphone"])

    def test_connect_first_without_via(self) -> None:
        out = self.build(False, entry=None)
        self.assertIs(out["connect_first"], False)
        self.assertIsNone(out["service"])
        self.assertFalse(out["known"])

    def test_via_check_once_per_name(self) -> None:
        calls: list[str] = []

        def check(via: str) -> bool | None:
            calls.append(via)
            return True

        out = cf.build(self.apple, "codex", check, [])
        self.assertEqual(calls, ["Google Calendar"])
        self.assertTrue(all(w["via_connected"] is True for w in out["ways"]))

    def test_generic_similar(self) -> None:
        out = self.build(None, similar=["Notion", "Todoist"])
        self.assertEqual([w["id"] for w in out["ways"]],
                         ["similar_service", "own_app_api", "ask_owner"])
        self.assertEqual(out["ways"][0]["options"], ["Notion", "Todoist"])
        self.assertNotIn("options", out["ways"][1])
        self.assertIsNone(out["ways"][0]["via_connected"])

    def test_similar_limited_to_five(self) -> None:
        out = self.build(None, similar=[f"S{i}" for i in range(9)])
        self.assertEqual(out["ways"][0]["options"], [f"S{i}" for i in range(5)])

    def test_no_similar(self) -> None:
        out = self.build(None, similar=[])
        self.assertEqual([w["id"] for w in out["ways"]], ["own_app_api", "ask_owner"])

    def test_app_only_goes_generic(self) -> None:
        insta = self.cat.match("Instagram")
        out = self.build(None, similar=["X"], entry=insta)
        self.assertEqual([w["id"] for w in out["ways"]],
                         ["similar_service", "own_app_api", "ask_owner"])
        self.assertEqual(out["service"], "Instagram")
        self.assertTrue(out["known"])
        out = self.build(None, entry=insta)
        self.assertEqual([w["id"] for w in out["ways"]], ["own_app_api", "ask_owner"])

    def test_ask_owner_last(self) -> None:
        for sim in ([], ["A"]):
            self.assertEqual(self.build(None, similar=sim)["ways"][-1]["id"], "ask_owner")

    def test_json_serializable(self) -> None:
        json.dumps(self.build(True, entry=self.apple), ensure_ascii=False)


class NoteOwnerTests(unittest.TestCase):
    """Заметка владельцу."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name) / "ws"
        self.ws.mkdir()
        self.file = self.ws / "state" / "connect-service" / "wanted.jsonl"

    def lines(self) -> list[dict]:
        return [json.loads(x) for x in self.file.read_text(encoding="utf-8").splitlines()]

    def test_writes_with_modes(self) -> None:
        self.assertTrue(cf.note_owner(self.ws, "Notion", "claude", now=T0))
        self.assertEqual(self.lines(), [{"name": "Notion", "harness": "claude", "time": T0}])
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)

    def test_keeps_existing_state_mode(self) -> None:
        # Общая папка state/ уже есть с 0755: её права не меняются.
        (self.ws / "state").mkdir(mode=0o755)
        os.chmod(self.ws / "state", 0o755)
        self.assertTrue(cf.note_owner(self.ws, "Notion", "claude", now=T0))
        self.assertEqual(stat.S_IMODE((self.ws / "state").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)

    def test_symlinked_folder_not_written(self) -> None:
        other = Path(self._tmp.name) / "other"
        other.mkdir()
        (self.ws / "state").mkdir()
        (self.ws / "state" / "connect-service").symlink_to(other)
        self.assertFalse(cf.note_owner(self.ws, "Whoop", "claude", now=T0))
        self.assertEqual(list(other.iterdir()), [])

    def test_size_cap(self) -> None:
        self.assertTrue(cf.note_owner(self.ws, "A", "claude", now=T0))
        with mock.patch.object(cf, "MAX_NOTES_BYTES", 1):
            self.assertFalse(cf.note_owner(self.ws, "B", "claude", now=T0))
        self.assertEqual([r["name"] for r in self.lines()], ["A"])

    def test_source_query_and_fragment_dropped(self) -> None:
        self.assertEqual(cf.clean_source("https://x.test/docs?token=abc#k"), "https://x.test/docs")
        self.assertEqual(cf.clean_source("https://x.test/d\u202eoc"), "")
        self.assertEqual(cf.clean_source("https://x.test/путь"),
                         "https://x.test/%D0%BF%D1%83%D1%82%D1%8C")
        self.assertEqual(cf.clean_source("https://пример.рф/a"), "")

    def test_source_kept_only_if_https(self) -> None:
        self.assertTrue(cf.note_owner(self.ws, "Whoop", "claude", now=T0,
                                      source="https://developer.whoop.com/docs/oauth"))
        self.assertTrue(cf.note_owner(self.ws, "Bitrix", "claude", now=T0,
                                      source="javascript:alert(1)"))
        self.assertTrue(cf.note_owner(self.ws, "Yandex", "claude", now=T0,
                                      source="https://x.test/a b"))
        recs = self.lines()
        self.assertEqual(recs[0]["source"], "https://developer.whoop.com/docs/oauth")
        self.assertNotIn("source", recs[1])
        self.assertNotIn("source", recs[2])

    def test_generic_order_own_app_before_owner(self) -> None:
        catalog = cf.load()
        ids = [w["id"] for w in cf.build(None, "codex", lambda _v: None, ["Notion"],
                                         catalog)["ways"]]
        self.assertEqual(ids, ["similar_service", "own_app_api", "ask_owner"])
        app_only = catalog.match("Instagram")
        ids = [w["id"] for w in cf.build(app_only, "claude", lambda _v: None, [],
                                         catalog)["ways"]]
        self.assertEqual(ids, ["own_app_api", "ask_owner"])

    def test_build_uses_given_catalog(self) -> None:
        catalog = cf.Catalog([], [cf.OWNER_WAY])
        out = cf.build(None, "claude", lambda _v: None, ["Notion"], catalog)
        self.assertEqual([w["id"] for w in out["ways"]], ["ask_owner"])

    def test_dedup_24h(self) -> None:
        self.assertTrue(cf.note_owner(self.ws, "Notion", "claude", now=T0))
        self.assertTrue(cf.note_owner(self.ws, " notion™ ", "codex", now=T0 + DAY - 1))
        self.assertEqual(len(self.lines()), 1)
        self.assertTrue(cf.note_owner(self.ws, "Notion", "claude", now=T0 + DAY + 1))
        self.assertEqual(len(self.lines()), 2)
        self.assertTrue(cf.note_owner(self.ws, "Todoist", "claude", now=T0 + DAY + 2))
        self.assertEqual(len(self.lines()), 3)

    def test_name_cleaned_and_cut(self) -> None:
        cf.note_owner(self.ws, "Но\x00ti\non\x1b" + "я" * 200, "claude", now=T0)
        name = self.lines()[0]["name"]
        self.assertLessEqual(len(name), 80)
        self.assertFalse(any(ord(c) < 32 or ord(c) == 127 for c in name))
        self.assertTrue(name.startswith("Но ti on"))

    def test_no_workspace_or_name(self) -> None:
        self.assertFalse(cf.note_owner(None, "Notion", "claude"))
        self.assertFalse(cf.note_owner(self.ws, "\x00\n", "claude"))
        self.assertFalse(self.file.exists())

    def test_symlink_not_written(self) -> None:
        target = Path(self._tmp.name) / "victim.txt"
        target.write_text("секрет\n", encoding="utf-8")
        self.file.parent.mkdir(parents=True)
        os.symlink(target, self.file)
        self.assertFalse(cf.note_owner(self.ws, "Notion", "claude", now=T0))
        self.assertEqual(target.read_text(encoding="utf-8"), "секрет\n")

    def test_workspace_unwritable_path(self) -> None:
        blocker = Path(self._tmp.name) / "file"
        blocker.write_text("x", encoding="utf-8")
        self.assertFalse(cf.note_owner(blocker, "Notion", "claude"))

    def test_default_now(self) -> None:
        before = time.time()
        self.assertTrue(cf.note_owner(self.ws, "Notion", "claude"))
        self.assertGreaterEqual(self.lines()[0]["time"], before)

    def test_broken_lines_ignored(self) -> None:
        self.file.parent.mkdir(parents=True)
        self.file.write_text("мусор\n{}\n", encoding="utf-8")
        os.chmod(self.file, 0o600)
        self.assertTrue(cf.note_owner(self.ws, "Notion", "claude", now=T0))
        self.assertEqual(len(self.file.read_text(encoding="utf-8").splitlines()), 3)


if __name__ == "__main__":
    unittest.main(verbosity=1)
