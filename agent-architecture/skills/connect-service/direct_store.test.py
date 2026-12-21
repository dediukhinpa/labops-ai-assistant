#!/usr/bin/env python3
"""Тесты direct_store: права, атомарность, обновление под блокировкой, истечение (R6, R7)."""

from __future__ import annotations

import errno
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
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))
sys.path.insert(0, str(HERE))
import direct_http as dh  # noqa: E402
import direct_oauth as oauth  # noqa: E402
import direct_store as ds  # noqa: E402
import direct_testkit as tk  # noqa: E402
import direct_apps_stub as stub  # noqa: E402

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


    def test_expired_own_does_not_hide_live_shared(self) -> None:
        """М2: истёкшее своё не заслоняет живое общее."""
        self.store.save(sample("same", access_token="shared-token"), shared=True)
        self.store.save(sample("same", access_token="own-token", state="expired"))
        got = self.store.get("same")
        self.assertTrue(got.shared)
        self.assertEqual(got.access_token, "shared-token")
        self.assertEqual(self.store.access_token("same"), "shared-token")
        self.assertTrue(self.store.list()[0].shared)
        # Вход заново обновляет своё и снова важнее общего.
        self.store.save(sample("same", access_token="new-own"))
        self.assertEqual(self.store.get("same").access_token, "new-own")
        self.assertEqual(self.store.access_token("same"), "new-own")

    def test_expired_own_stays_when_shared_is_dead_or_absent(self) -> None:
        self.store.save(sample("same", state="expired"))
        self.assertFalse(self.store.get("same").shared)
        self.store.save(sample("same", state="expired"), shared=True)
        self.assertFalse(self.store.get("same").shared)
        with self.assertRaises(ds.Expired):
            self.store.access_token("same")

    def test_share_refuses_to_replace_existing_shared(self) -> None:
        """И4: чужое общее не затирается молча."""
        self.store.save(sample("same", access_token="shared-token"), shared=True)
        self.store.save(sample("same", access_token="mine"))
        self.store.save_tools("same", [{"name": "t"}])
        with self.assertRaises(ds.SharedExists):
            self.store.share("same")
        self.assertEqual(self.store._load("same", True).access_token, "shared-token")
        self.assertEqual(self.store._load("same", False).access_token, "mine")

    def test_share_replace_returns_previous(self) -> None:
        self.store.save(sample("same", access_token="shared-token"), shared=True)
        self.store.save(sample("same", access_token="mine"))
        previous = self.store.share("same", replace=True)
        self.assertEqual(previous.access_token, "shared-token")
        self.assertTrue(previous.shared)
        self.assertEqual(self.store.get("same").access_token, "mine")
        self.assertTrue(self.store.get("same").shared)
        self.assertIsNone(self.store._load("same", False))

    def test_share_without_existing_returns_none(self) -> None:
        self.store.save(sample())
        self.assertIsNone(self.store.share("demo"))
        self.store.save(sample("other"))
        self.assertIsNone(self.store.share("other", replace=True))

    def test_drop_client_removes_only_that_registration(self) -> None:
        self.store.save_client("svc", "https://a/connect/callback", {"client_id": "a"})
        self.store.save_client("svc", "https://b/connect/callback", {"client_id": "b"})
        self.store.drop_client("svc", "https://a/connect/callback")
        self.assertIsNone(self.store.load_client("svc", "https://a/connect/callback"))
        self.assertEqual(self.store.load_client("svc", "https://b/connect/callback"),
                         {"client_id": "b"})
        self.store.drop_client("svc", "https://a/connect/callback")  # повтор безвреден
        self.store.drop_client("nothing", "https://a/connect/callback")

    def test_fsync_of_file_and_directory(self) -> None:
        """Т4: и файл, и папка сбрасываются на диск."""
        kinds: list[str] = []
        real = os.fsync

        def spy(fd: int) -> None:
            kinds.append("dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            real(fd)

        with mock.patch.object(os, "fsync", side_effect=spy):
            self.store.save(sample())
        self.assertIn("file", kinds)
        self.assertIn("dir", kinds)
        self.assertLess(kinds.index("file"), kinds.index("dir"))  # сначала данные, потом имя

    def test_existing_folder_is_tightened_to_0700(self) -> None:
        """Т5: уже существующая папка с широкими правами сужается."""
        folder = self.root / "ws/secrets/connect-direct"
        folder.mkdir(parents=True)
        os.chmod(folder, 0o755)
        self.store.save(sample())
        self.assertEqual(mode(folder), 0o700)
        os.chmod(folder, 0o755)
        ds.ensure_dir(folder)
        self.assertEqual(mode(folder), 0o700)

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


    def test_space_is_reserved_before_the_request(self) -> None:
        """И8: нет места - сетевого запроса нет, ключ цел, ошибка временная."""
        self.age(expires_at=time.time() - 5)
        before = self.path.read_bytes()
        with mock.patch.object(os, "posix_fallocate",
                               side_effect=OSError(errno.ENOSPC, "no space")):
            with self.assertRaises(dh.NetError):
                self.store.access_token("testsvc")
        self.assertEqual(self.refreshes(), 0)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.path.parent.iterdir() if p.suffix == ".tmp"], [])
        self.assertEqual(self.store.get("testsvc").state, "active")
        # Место появилось - обновление проходит.
        self.assertNotEqual(self.store.access_token("testsvc"), self.conn.access_token)
        self.assertEqual(self.refreshes(), 1)

    def test_reservation_happens_before_request_and_file_is_replaced_in_place(self) -> None:
        self.age(expires_at=time.time() - 5)
        real = os.posix_fallocate
        seen: list[tuple[int, int]] = []

        def spy(fd: int, offset: int, length: int) -> None:
            seen.append((self.refreshes(), length))
            real(fd, offset, length)

        with mock.patch.object(os, "posix_fallocate", side_effect=spy):
            fresh = self.store.access_token("testsvc")
        self.assertEqual(len(seen), 1)
        requests_before, length = seen[0]
        self.assertEqual(requests_before, 0)  # запроса к сервису ещё не было
        self.assertGreater(length, self.path.stat().st_size)
        saved = json.loads(self.path.read_text())  # усечено до нужной длины, JSON цел
        self.assertEqual(saved["access_token"], fresh)
        self.assertEqual(mode(self.path), 0o600)
        self.assertEqual([p.name for p in self.path.parent.iterdir() if p.suffix == ".tmp"], [])

    def test_failed_refresh_leaves_no_temp_file(self) -> None:
        self.age(expires_at=time.time() - 5)
        self.svc.refresh_status = 503
        with self.assertRaises(dh.NetError):
            self.store.access_token("testsvc")
        self.svc.refresh_status = None
        self.svc.reject_refresh = True
        with self.assertRaises(ds.Expired):
            self.store.access_token("testsvc")
        self.assertEqual([p.name for p in self.path.parent.iterdir() if p.suffix == ".tmp"], [])

    def test_invalid_client_on_shared_connection_does_not_deadlock(self) -> None:
        """Регистрация удаляется, пока держится блокировка общего подключения: не ждём себя."""
        self.store.share("testsvc")
        self.svc.clients.clear()
        started = time.monotonic()
        with mock.patch.object(ds, "LOCK_WAIT_S", 3), self.assertRaises(ds.Expired):
            self.store.access_token("testsvc", rejected=self.conn.access_token)
        self.assertLess(time.monotonic() - started, 2)
        self.assertIsNone(self.store.load_client("testsvc", self.conn.redirect_uri))

    def test_failed_write_closes_reserved_descriptor_once(self) -> None:
        """Повторный close мог бы закрыть чужой файл другого потока моста."""
        self.age(expires_at=time.time() - 5)
        real, taken, closed = ds.reserve_space, [], []
        real_close = os.close

        def spy(path: Path, size: int) -> ds.Reserved:
            taken.append(real(path, size))
            return taken[-1]

        def close(fd: int) -> None:
            if taken and fd == taken[0].fd:
                closed.append(fd)
            real_close(fd)

        with mock.patch.object(ds, "reserve_space", spy), \
                mock.patch.object(ds.os, "replace", side_effect=OSError(errno.EIO, "x")), \
                mock.patch.object(ds.os, "close", close), self.assertRaises(OSError):
            self.store.access_token("testsvc")
        self.assertLessEqual(len(closed), 1)

    def test_remove_takes_own_expired_not_live_shared(self) -> None:
        """Н1: «отключи» у одного агента не отзывает живое общее подключение."""
        self.store.share("testsvc")
        shared = self.store.owned("testsvc")
        own = tk.make_connection(self.svc, self.store)
        own.state = ds.STATE_EXPIRED
        self.store.save(own)
        self.assertTrue(self.store.get("testsvc").shared)  # для работы берётся живое общее
        revoked: list[str] = []
        removed = self.store.remove("testsvc", lambda c: not revoked.append(c.refresh_token))
        self.assertFalse(removed[0].shared)
        self.assertEqual(revoked, [own.refresh_token])
        self.assertTrue(self.store.has_shared("testsvc"))
        self.assertEqual(self.store.get("testsvc").refresh_token, shared.refresh_token)
        self.store.save(own)
        self.assertTrue(self.store.delete("testsvc"))
        self.assertTrue(self.store.has_shared("testsvc"))

    def test_invalid_client_drops_registration(self) -> None:
        """И3: сервис забыл клиента - регистрация удаляется, следующий вход регистрирует заново."""
        self.assertIsNotNone(self.store.load_client("testsvc", self.conn.redirect_uri))
        self.svc.clients.clear()
        with self.assertRaises(ds.Expired):
            self.store.access_token("testsvc", rejected=self.conn.access_token)
        self.assertIsNone(self.store.load_client("testsvc", self.conn.redirect_uri))

    def test_invalid_grant_keeps_registration(self) -> None:
        self.svc.reject_refresh = True
        with self.assertRaises(ds.Expired):
            self.store.access_token("testsvc", rejected=self.conn.access_token)
        self.assertIsNotNone(self.store.load_client("testsvc", self.conn.redirect_uri))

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


class AppKindTests(unittest.TestCase):
    """Подключения через своё приложение человека (kind == "app"): хранение и продление."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.apps = stub.StubApps()
        self.now = [time.time()]
        self.store = ds.Store(self.root / "ws", self.root / "lab", apps=self.apps,
                              clock=lambda: self.now[0])

    def app_conn(self, **extra: object) -> ds.Connection:
        """Долгий ключ приложения: возраст 57 суток, осталось 3 (пора продлевать)."""
        now = self.now[0]
        fields: dict[str, object] = dict(
            key="instasvc", issuer="https://www.graph.insta.test/oauth/authorize",
            resource="https://graph.insta.test", address="https://graph.insta.test",
            hosts=["graph.insta.test"], token_endpoint="https://graph.insta.test/refresh",
            client_id="1234567890", client_secret=self.apps.new_secret("sec"),
            access_token=self.apps.new_secret("tok"), kind="app", flavor="meta_instagram",
            expires_at=now + 3 * 86400.0, created_at=now - 57 * 86400.0)
        fields.update(extra)
        return ds.Connection(**fields)  # type: ignore[arg-type]

    def test_old_files_read_as_mcp_and_are_written_unchanged(self) -> None:
        self.store.save(sample())
        path = self.root / "ws/secrets/connect-direct/demo.json"
        data = json.loads(path.read_text())
        self.assertNotIn("kind", data)
        self.assertNotIn("flavor", data)
        conn = self.store.get("demo")
        self.assertEqual((conn.kind, conn.flavor), ("mcp", ""))
        self.assertEqual(conn.to_dict(), data)

    def test_app_kind_roundtrip_and_bad_kind(self) -> None:
        self.store.save(self.app_conn())
        data = json.loads((self.root / "ws/secrets/connect-direct/instasvc.json").read_text())
        self.assertEqual((data["kind"], data["flavor"]), ("app", "meta_instagram"))
        conn = self.store.get("instasvc")
        self.assertEqual((conn.kind, conn.flavor), ("app", "meta_instagram"))
        self.assertNotIn(conn.access_token, repr(conn))
        data["kind"] = "weird"
        (self.root / "ws/secrets/connect-direct/instasvc.json").write_text(json.dumps(data))
        self.assertIsNone(self.store.get("instasvc"))

    def test_fresh_key_is_returned_without_refresh(self) -> None:
        conn = self.app_conn(created_at=self.now[0] - 3600, expires_at=self.now[0] + 50 * 86400.0)
        self.store.save(conn)
        self.assertEqual(self.store.access_token("instasvc"), conn.access_token)
        self.assertEqual(self.apps.refresh_calls, 0)

    def test_young_key_near_expiry_is_not_refreshed_before_24h(self) -> None:
        conn = self.app_conn(created_at=self.now[0] - 3600, expires_at=self.now[0] + 3 * 86400.0)
        self.store.save(conn)
        self.assertEqual(self.store.access_token("instasvc"), conn.access_token)
        self.assertEqual(self.apps.refresh_calls, 0)

    def test_due_key_is_refreshed_once_and_saved(self) -> None:
        old = self.app_conn()
        self.store.save(old)
        first = self.store.access_token("instasvc")
        self.assertNotEqual(first, old.access_token)
        self.assertEqual(self.store.access_token("instasvc"), first)
        self.assertEqual(self.apps.refresh_calls, 1)
        saved = self.store.get("instasvc")
        self.assertEqual((saved.kind, saved.state, saved.client_secret),
                         ("app", "active", old.client_secret))
        self.assertEqual(mode(self.root / "ws/secrets/connect-direct/instasvc.json"), 0o600)

    def test_threads_refresh_once(self) -> None:
        self.store.save(self.app_conn())
        self.apps.refresh_delay = 0.3
        results: list[str] = []
        workers = [threading.Thread(target=lambda: results.append(
            self.store.access_token("instasvc"))) for _ in range(6)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(30)
        self.assertEqual(self.apps.refresh_calls, 1)
        self.assertEqual(len(set(results)), 1)

    def test_no_refresh_token_is_not_expiry_for_app(self) -> None:
        conn = self.app_conn(created_at=self.now[0] - 3600, expires_at=self.now[0] + 50 * 86400.0)
        self.assertIsNone(conn.refresh_token)
        self.store.save(conn)
        self.assertEqual(self.store.access_token("instasvc"), conn.access_token)
        self.assertEqual(self.store.get("instasvc").state, "active")

    def test_rejected_refresh_marks_expired(self) -> None:
        self.store.save(self.app_conn())
        self.apps.refresh_error = stub.rejected()
        with self.assertRaises(ds.Expired):
            self.store.access_token("instasvc")
        conn = self.store.get("instasvc")
        self.assertEqual((conn.state, conn.access_token), ("expired", ""))
        with self.assertRaises(ds.Expired):
            self.store.access_token("instasvc")
        self.assertEqual(self.apps.refresh_calls, 1)

    def test_network_failure_keeps_live_key_and_file(self) -> None:
        old = self.app_conn()
        self.store.save(old)
        self.apps.refresh_error = stub.net_error()
        self.assertEqual(self.store.access_token("instasvc"), old.access_token)
        self.assertEqual(self.store.get("instasvc").state, "active")

    def test_network_failure_with_dead_key_raises_neterror(self) -> None:
        old = self.app_conn(expires_at=self.now[0] + 10)
        self.store.save(old)
        self.apps.refresh_error = stub.net_error()
        with self.assertRaises(dh.NetError):
            self.store.access_token("instasvc")
        self.assertEqual(self.store.get("instasvc").access_token, old.access_token)

    def test_rejected_key_is_not_returned(self) -> None:
        conn = self.app_conn(created_at=self.now[0] - 3600, expires_at=self.now[0] + 50 * 86400.0)
        self.store.save(conn)
        self.apps.refresh_error = stub.rejected()
        with self.assertRaises(ds.Expired):
            self.store.access_token("instasvc", rejected=conn.access_token)

    def test_missing_apps_module_does_not_break_ordinary_connection(self) -> None:
        store = ds.Store(self.root / "ws2", self.root / "lab2")
        store.save(sample())
        with mock.patch.dict(sys.modules, {"direct_apps": None}):
            self.assertEqual(store.access_token("demo"), "at-" + "a" * 10)


if __name__ == "__main__":
    unittest.main()
