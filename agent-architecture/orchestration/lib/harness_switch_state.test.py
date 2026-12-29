#!/usr/bin/env python3
"""Юнит-тесты harness_switch_state.py: запуск так же, как из bash, через командную строку."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "harness_switch_state.py"


class SwitchStateTest(unittest.TestCase):
    """Опись, запечатка и возврат на выдуманной папке агента."""

    def setUp(self) -> None:
        """Папка агента до перевода."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = self.root / "agent" / ".claude"
        self.state = self.root / "agent" / ".codex" / "labops-switch"
        self.aside = self.root / "aside"
        self.put("CLAUDE.md", "identity")
        self.put("core/USER.md", "user claude")
        self.put("core/rules.md", "rules claude")
        self.put("core/AGENTS.md", "agents claude")
        self.put("secrets/pii-proxy.env", "UPSTREAM=a", 0o600)
        self.put("AGENTS.src.md", "old source")

    def put(self, rel: str, text: str, mode: int = 0o644) -> None:
        """Записать файл в папке агента."""
        path = self.ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)

    def get(self, rel: str) -> str:
        """Прочитать файл папки агента."""
        return (self.ws / rel).read_text(encoding="utf-8")

    def run_cli(self, command: str) -> subprocess.CompletedProcess[str]:
        """Запустить команду скрипта."""
        args = [sys.executable, "-I", str(SCRIPT), command, "--workspace", str(self.ws),
                "--state-dir", str(self.state)]
        if command == "restore":
            args += ["--aside", str(self.aside)]
        return subprocess.run(args, capture_output=True, text=True, check=False)

    def tree(self) -> dict[str, tuple[str, int]]:
        """Всё дерево: пути, содержимое и права."""
        result = {}
        for path in sorted(self.ws.rglob("*")):
            if path.is_symlink():
                value = f"link:{os.readlink(path)}"
            else:
                value = "dir" if path.is_dir() else path.read_text(encoding="utf-8")
            result[path.relative_to(self.ws).as_posix()] = (value, path.lstat().st_mode)
        return result

    def translate(self) -> None:
        """Изобразить перевод на Codex между snapshot и seal."""
        self.assertEqual(self.run_cli("snapshot").returncode, 0)
        self.put("core/USER.md", "user codex")
        self.put("core/rules.md", "rules codex")
        self.put("secrets/pii-proxy.env", "UPSTREAM=b", 0o600)
        self.put("AGENTS.src.md", "new source")
        self.put("AGENTS.md", "assembled")
        self.put("scripts/codex_workspace.py", "py")
        self.put("new/deep/file.txt", "created")
        (self.ws / ".agents").mkdir()
        (self.ws / ".agents" / "skills").symlink_to("../skills")
        self.assertEqual(self.run_cli("seal").returncode, 0)

    def events(self) -> set[tuple[str, str]]:
        """Выполнить restore и разобрать события."""
        result = self.run_cli("restore")
        self.assertEqual(result.returncode, 0, result.stderr)
        return {tuple(line.split("\t", 1)) for line in result.stdout.splitlines()}

    def test_round_trip_is_byte_identical(self) -> None:
        """Без правок дерево после возврата равно дереву до перевода."""
        before = self.tree()
        self.translate()
        events = self.events()
        self.assertEqual(self.tree(), before)
        self.assertIn(("restored", "core/USER.md"), events)
        self.assertIn(("removed", ".agents/skills"), events)
        self.assertTrue((self.aside / "new/deep/file.txt").is_file())
        self.assertTrue((self.aside / "labops-switch" / "record.json").is_file())
        self.assertFalse(self.state.exists())

    def test_record_is_private(self) -> None:
        """Каталог записи 700, копии с секретами 600."""
        self.translate()
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        for path in (self.state / "copies").rglob("*"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600)

    def test_excluded_dirs_are_left_alone(self) -> None:
        """state, logs, плагин, переписка и node_modules в опись не входят."""
        self.assertEqual(self.run_cli("snapshot").returncode, 0)
        names = ("state/a", "logs/a", "chats/a", "labops-tg-plugin/a", "x/node_modules/a",
                 "x/__pycache__/a")
        for rel in names:
            self.put(rel, "runtime")
        self.assertEqual(self.run_cli("seal").returncode, 0)
        self.events()
        for rel in names:
            self.assertEqual(self.get(rel), "runtime")

    def test_edits_after_translation_survive(self) -> None:
        """Память и созданное, изменённое после перевода, не теряются."""
        self.translate()
        self.put("core/USER.md", "user codex + memory")
        self.put("core/active/episodic.md", "new memory")
        self.put("new/deep/file.txt", "edited")
        self.put("core/AGENTS.md", "edited, not touched by translation")
        events = self.events()
        self.assertEqual(self.get("core/USER.md"), "user codex + memory")
        self.assertEqual(self.get("core/active/episodic.md"), "new memory")
        self.assertEqual(self.get("new/deep/file.txt"), "edited")
        self.assertEqual(self.get("core/AGENTS.md"), "edited, not touched by translation")
        self.assertEqual(self.get("core/rules.md"), "rules claude")
        self.assertIn(("edited", "core/USER.md"), events)
        self.assertIn(("kept", "new/deep/file.txt"), events)

    def test_identity_edit_is_saved_and_assembled_reset(self) -> None:
        """AGENTS.src.md сохраняется рядом, AGENTS.md приводится к прежнему всегда."""
        self.translate()
        self.put("AGENTS.src.md", "edited on codex")
        self.put("AGENTS.md", "reassembled")
        saved = [rel for event, rel in self.events() if event == "saved"]
        self.assertEqual(len(saved), 1)
        self.assertRegex(saved[0], r"^AGENTS\.src\.codex-\d{8}-\d{6}\.md$")
        self.assertEqual(self.get(saved[0]), "edited on codex")
        self.assertEqual(self.get("AGENTS.src.md"), "old source")
        self.assertFalse((self.ws / "AGENTS.md").exists())

    def test_no_record_and_unsealed_return_3(self) -> None:
        """Без записи и без запечатки ничего не меняется."""
        before = self.tree()
        self.assertEqual(self.run_cli("restore").returncode, 3)
        self.assertEqual(self.run_cli("snapshot").returncode, 0)
        self.assertEqual(self.run_cli("restore").returncode, 3)
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.aside.exists())

    def test_corrupt_record_returns_1_and_changes_nothing(self) -> None:
        """Испорченная опись или копия."""
        self.translate()
        translated = self.tree()
        copy = self.state / "copies" / "core" / "rules.md"
        good = copy.read_bytes()
        copy.write_bytes(b"broken")
        self.assertEqual(self.run_cli("restore").returncode, 1)
        copy.write_bytes(good)
        record = self.state / "record.json"
        data = json.loads(record.read_text(encoding="utf-8"))
        data["created"]["../../escape"] = {"type": "other"}
        record.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.run_cli("restore").returncode, 1)
        record.write_text("{", encoding="utf-8")
        self.assertEqual(self.run_cli("restore").returncode, 1)
        self.assertEqual(self.tree(), translated)

    def test_repeat_restore_and_reseal_are_safe(self) -> None:
        """Повторный restore ничего не трогает, повторная запечатка отклоняется."""
        self.translate()
        self.assertEqual(self.run_cli("seal").returncode, 1)
        self.events()
        after = self.tree()
        self.assertEqual(self.run_cli("restore").returncode, 3)
        self.assertEqual(self.tree(), after)

    def test_snapshot_replaces_record(self) -> None:
        """Новый snapshot заменяет прежнюю запись."""
        self.translate()
        self.assertEqual(self.run_cli("snapshot").returncode, 0)
        data = json.loads((self.state / "record.json").read_text(encoding="utf-8"))
        self.assertFalse(data["sealed"])
        self.assertIn("new/deep/file.txt", data["entries"])
        self.assertEqual(sorted(p.name for p in self.state.parent.iterdir()), ["labops-switch"])


if __name__ == "__main__":
    unittest.main()
