#!/usr/bin/env python3
"""Тесты direct_store: права, атомарность, обновление под блокировкой, истечение (R6, R7)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))
sys.path.insert(0, str(HERE))
import direct_http as dh  # noqa: E402
import direct_oauth as oauth  # noqa: E402
import direct_store as ds  # noqa: E402
import direct_testkit as tk  # noqa: E402

PROCESSES = 8
WORKER = """
import sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from pathlib import Path
import direct_store, direct_testkit
t = direct_testkit.make_transport(int(sys.argv[5]), sys.argv[6])
s = direct_store.Store(Path(sys.argv[3]), Path(sys.argv[4]), transport=t)
try:
    print(s.access_token("testsvc", rejected=sys.argv[7]))
except Exception as e:
    print("ERR " + type(e).__name__)
"""


def mode(path: Path) -> int:
    """Права файла без типа."""
    return stat.S_IMODE(path.stat().st_mode)


def sample(key: str = "demo", **extra: object) -> ds.Connection:
    """Подключение с учебными значениями (собираются на лету, не похожи на настоящие)."""
    fields: dict[str, object] = dict(
        key=key, issuer="https://mcp.test", resource="https://mcp.test/mcp", hosts=["mcp.test"],
        token_endpoint="https://mcp.test/token", client_id="cid-" + "1" * 8,
        access_token="at-" + "a" * 10, refresh_token="rt-" + "b" * 10,
        client_secret="cs-" + "c" * 10, auth_method="client_secret_post",
        expires_at=time.time() + 3600)
    fields.update(extra)
    return ds.Connection(**fields)  # type: ignore[arg-type]


class FileTests(unittest.TestCase):
    """Раскладка, права, имена."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = ds.Store(self.root / "ws", self.root / "lab")

    def test_modes_and_atomic(self) -> None:
        self.store.save(sample())
        path = self.root / "ws/secrets/connect-direct/demo.json"
        self.assertEqual(mode(path), 0o600)
        self.assertEqual(mode(path.parent), 0o700)
        self.assertEqual(mode(path.parent / "locks"), 0o700)
        self.assertEqual([p.name for p in path.parent.iterdir() if p.suffix == ".tmp"], [])
        self.assertEqual(self.store.get("demo").access_token, "at-" + "a" * 10)

    def test_file_created_with_600_even_with_umask_000(self) -> None:
        old = os.umask(0)
        try:
            self.store.save(sample())
        finally:
            os.umask(old)
        self.assertEqual(mode(self.root / "ws/secrets/connect-direct/demo.json"), 0o600)

    def test_key_regex(self) -> None:
        for bad in ["../x", "a/b", "A", "", "-x", "a.b", "x" * 41, "a b", "a\n"]:
            with self.assertRaises(ds.StoreError, msg=repr(bad)):
                self.store.save(sample(bad))
            with self.assertRaises(ds.StoreError, msg=repr(bad)):
                self.store.get(bad)
        self.store.save(sample("ok-name_1"))

    def test_repr_hides_secrets(self) -> None:
        conn = sample()
        for text in (repr(conn), str(conn), f"{conn!r}", repr([conn])):
            for secret in (conn.access_token, conn.refresh_token, conn.client_secret):
                self.assertNotIn(secret, text)

    def test_own_wins_over_shared_and_list(self) -> None:
        self.store.save(sample("same", access_token="shared-token"), shared=True)
        self.store.save(sample("same", access_token="own-token"))
        self.store.save(sample("only-shared"), shared=True)
        self.assertEqual(self.store.get("same").access_token, "own-token")
        self.assertFalse(self.store.get("same").shared)
        self.assertTrue(self.store.get("only-shared").shared)
        self.assertEqual([c.key for c in self.store.list()], ["only-shared", "same"])
        self.store.save_client("same", "https://x/connect/callback", {"client_id": "c"})
        self.assertEqual([c.key for c in self.store.list()], ["only-shared", "same"])
        client_file = self.root / "lab/shared/secrets/connect-direct/clients/same.json"
        self.assertEqual(mode(client_file), 0o600)

    def test_share_moves_connection_and_tools(self) -> None:
        self.store.save(sample())
        self.store.save_tools("demo", [{"name": "t"}])
        self.store.share("demo")
        self.assertFalse((self.root / "ws/secrets/connect-direct/demo.json").exists())
        conn = self.store.get("demo")
        self.assertTrue(conn.shared)
        self.assertEqual(self.store.load_tools("demo"), [{"name": "t"}])
        self.assertEqual(mode(self.root / "lab/shared/secrets/connect-direct/demo.json"), 0o600)

    def test_delete_removes_file_and_tools(self) -> None:
        self.store.save(sample())
        self.store.save_tools("demo", [{"name": "t"}])
        self.assertTrue(self.store.delete("demo"))
        self.assertIsNone(self.store.get("demo"))
        self.assertFalse(self.store.delete("demo"))
        self.assertFalse(list(self.root.rglob("demo.json")))

    def test_tools_cache_has_no_secrets(self) -> None:
        conn = sample()
        self.store.save(conn)
        self.store.save_tools("demo", [{"name": "t", "description": "d"}])
        text = (self.root / "ws/secrets/connect-direct/tools/demo.json").read_text()
        for secret in (conn.access_token, conn.refresh_token, conn.client_secret):
            self.assertNotIn(secret, text)
        self.assertEqual(mode(self.root / "ws/secrets/connect-direct/tools/demo.json"), 0o600)

    def test_corrupt_file_is_not_a_connection(self) -> None:
        self.store.save(sample())
        (self.root / "ws/secrets/connect-direct/demo.json").write_text("{not json")
        self.assertIsNone(self.store.get("demo"))
        self.assertEqual(self.store.list(), [])


class TokenTests(unittest.TestCase):
    """access_token: без сети, обновление, отказ, сбой сети."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.svc = tk.TestService(self.root / "srv").start()
        self.addCleanup(self.svc.stop)
        self.store = ds.Store(self.root / "ws", self.root / "lab", transport=self.svc.transport())
        self.conn = tk.make_connection(self.svc, self.store)
        self.path = self.root / "ws/secrets/connect-direct/testsvc.json"

    def refreshes(self) -> int:
        return self.svc.token_requests.count("refresh_token")

    def age(self, **changes: object) -> None:
        conn = self.store.get("testsvc")
        for name, value in changes.items():
            setattr(conn, name, value)
        self.store.save(conn)

    def test_fresh_token_needs_no_network(self) -> None:
        self.assertEqual(self.store.access_token("testsvc"), self.conn.access_token)
        self.assertEqual(self.refreshes(), 0)

    def test_margin_60_seconds(self) -> None:
        self.age(expires_at=time.time() + 30)
        token = self.store.access_token("testsvc")
        self.assertNotEqual(token, self.conn.access_token)
        self.assertEqual(self.refreshes(), 1)
        self.age(expires_at=time.time() + 300)
        self.assertEqual(self.store.access_token("testsvc"), self.store.get("testsvc").access_token)
        self.assertEqual(self.refreshes(), 1)

    def test_rejected_token_refreshes_once_and_new_one_is_reused(self) -> None:
        old = self.conn.access_token
        fresh = self.store.access_token("testsvc", rejected=old)
        self.assertNotEqual(fresh, old)
        # Второй процесс тоже получил 401 на старый ключ: на диске уже новый, сети не нужно.
        self.assertEqual(self.store.access_token("testsvc", rejected=old), fresh)
        self.assertEqual(self.refreshes(), 1)

    def test_no_expiry_in_response(self) -> None:
        self.svc.token_lifetime = None
        fresh = self.store.access_token("testsvc", rejected=self.conn.access_token)
        self.assertIsNone(self.store.get("testsvc").expires_at)
        self.assertEqual(self.store.access_token("testsvc"), fresh)
        self.assertEqual(self.refreshes(), 1)

    def test_rotation_saved(self) -> None:
        self.svc.rotate = True
        old_refresh = self.store.get("testsvc").refresh_token
        self.store.access_token("testsvc", rejected=self.conn.access_token)
        self.assertNotEqual(self.store.get("testsvc").refresh_token, old_refresh)
        self.store.access_token("testsvc", rejected=self.store.get("testsvc").access_token)
        self.assertEqual(self.refreshes(), 2)

    def test_invalid_grant_expires_once(self) -> None:
        self.svc.reject_refresh = True
        with self.assertRaises(ds.Expired) as ctx:
            self.store.access_token("testsvc", rejected=self.conn.access_token)
        self.assertNotIn("SECRET-BODY", str(ctx.exception))
        self.assertEqual(json.loads(self.path.read_text())["state"], "expired")
        before = self.refreshes()
        with self.assertRaises(ds.Expired):
            self.store.access_token("testsvc")
        self.assertEqual(self.refreshes(), before)  # мёртвое не стучится в сеть снова
        self.assertTrue(self.store.claim_expired_notice("testsvc"))
        self.assertFalse(self.store.claim_expired_notice("testsvc"))
        self.assertFalse(self.store.claim_expired_notice("testsvc"))
        # Новая ссылка = новая запись: снова живое, и «сообщено» сброшено.
        tk.make_connection(self.svc, self.store)
        self.assertEqual(self.store.get("testsvc").state, "active")
        self.assertFalse(self.store.claim_expired_notice("testsvc"))

    def test_notice_claimed_once_across_threads(self) -> None:
        self.svc.reject_refresh = True
        with self.assertRaises(ds.Expired):
            self.store.access_token("testsvc", rejected=self.conn.access_token)
        wins: list[bool] = []
        threads = [threading.Thread(target=lambda: wins.append(
            self.store.claim_expired_notice("testsvc"))) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(wins.count(True), 1)

    def test_invalid_client_also_expires(self) -> None:
        # Сервер не знает клиента: 401 invalid_client на обновление.
        self.svc.clients.clear()
        with self.assertRaises(ds.Expired):
            self.store.access_token("testsvc", rejected=self.conn.access_token)

    def test_rejected_without_refresh_token_expires(self) -> None:
        self.age(refresh_token=None)
        with self.assertRaises(ds.Expired):
            self.store.access_token("testsvc", rejected=self.conn.access_token)
        self.assertEqual(self.store.get("testsvc").state, "expired")

    def test_expired_without_refresh_token_expires(self) -> None:
        self.age(refresh_token=None, expires_at=time.time() - 5)
        with self.assertRaises(ds.Expired):
            self.store.access_token("testsvc")

    def test_network_failure_leaves_file_untouched(self) -> None:
        self.age(expires_at=time.time() - 5)
        before = self.path.read_bytes()
        self.svc.refresh_status = 503
        with self.assertRaises(dh.NetError) as ctx:
            self.store.access_token("testsvc")
        self.assertNotIn("temporarily", str(ctx.exception))
        self.assertEqual(self.path.read_bytes(), before)
        self.svc.stop()
        with self.assertRaises(dh.NetError):
            self.store.access_token("testsvc")
        self.assertEqual(self.path.read_bytes(), before)

    def test_unknown_connection(self) -> None:
        with self.assertRaises(ds.NotConnected):
            self.store.access_token("nothing")

    def test_delete_during_refresh_does_not_resurrect(self) -> None:
        self.age(expires_at=time.time() - 5)
        self.svc.refresh_delay = 1.0
        outcome: list[object] = []

        def refresh() -> None:
            try:
                outcome.append(self.store.access_token("testsvc"))
            except Exception as error:  # noqa: BLE001
                outcome.append(error)

        worker = threading.Thread(target=refresh)
        worker.start()
        time.sleep(0.4)  # обновление в самом разгаре
        self.assertTrue(self.store.delete("testsvc"))
        worker.join()
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.store.get("testsvc"))
        with self.assertRaises(ds.NotConnected):
            self.store.access_token("testsvc")

    def test_concurrent_processes_one_refresh(self) -> None:
        self.run_processes(rotate=False)

    def test_concurrent_processes_one_refresh_with_rotation(self) -> None:
        self.run_processes(rotate=True)

    def run_processes(self, rotate: bool) -> None:
        self.svc.rotate = rotate
        self.svc.refresh_delay = 0.6
        old = self.conn.access_token
        args = [sys.executable, "-c", WORKER, str(HERE / "scripts"), str(HERE),
                str(self.root / "ws"), str(self.root / "lab"), str(self.svc.port),
                str(self.svc.ca.cert), old]
        procs = [subprocess.Popen(args, stdout=subprocess.PIPE, text=True)
                 for _ in range(PROCESSES)]
        results = [p.communicate(timeout=60)[0].strip() for p in procs]
        self.assertEqual(self.refreshes(), 1, results)
        self.assertEqual(len(set(results)), 1, results)
        self.assertFalse(results[0].startswith("ERR"), results)
        self.assertEqual(self.store.get("testsvc").access_token, results[0])


if __name__ == "__main__":
    unittest.main()
