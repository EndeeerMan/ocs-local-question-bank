"""本地统计只使用合成元数据与临时目录。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from ocs_proxy import usage as usage_store
from ocs_proxy.usage import Usage, UsageStore


class UsageStoreTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.directory = self.home / "用量 #1"
        self.path = self.directory / "ocs-usage.sqlite3"
        self.store = UsageStore(self.directory)
        self.addCleanup(self.store.close)
        self.sample = Usage(time.time(), "示例", "vision", "ocs", 200, 0.125)

    def rows(self, since=0):
        return self.store.snapshot(since).result(timeout=5)

    def test_first_write_only_metadata_and_unknown_values(self):
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.store.clear().result(timeout=3))
        self.assertFalse(self.directory.exists())
        self.directory.mkdir()
        history = self.directory / "ocs-history.sqlite3"
        history.write_bytes(b"existing log")
        with self.assertRaises(FrozenInstanceError):
            self.sample.cost_usd = 1
        measured = replace(self.sample, protocol="anthropic", input_tokens=43, output_tokens=0,
                           cached_tokens=4, total_tokens=43, cost_usd=0.00125,
                           cache_write_tokens=11, cache_write_1h_tokens=3)
        self.store.record(self.sample)
        self.store.record(measured)
        self.assertEqual(self.rows(), [measured, self.sample])
        self.assertEqual(history.read_bytes(), b"existing log")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall(),
                             [("usage",)])
            columns = [r[1] for r in db.execute("PRAGMA table_info(usage)")]
            self.assertEqual(columns, [
                "started", "provider", "model", "source", "status", "elapsed", "input_tokens",
                "output_tokens", "cached_tokens", "total_tokens", "cost_usd", "protocol",
                "cache_write_tokens", "cache_write_1h_tokens",
            ])
        self.store.record({"prompt": "PRIVATE BODY"})
        self.assertEqual(self.rows(), [measured, self.sample])
        self.assertTrue(self.store.error)
        self.assertNotIn("PRIVATE", self.store.error)
        self.assertNotIn(b"PRIVATE BODY", self.path.read_bytes())

    def test_retention_inclusive_filter_and_disk_cleanup(self):
        now = self.sample.started
        with patch("ocs_proxy.usage.time.time", return_value=now):
            self.store.record(replace(self.sample, started=now - 30*86400 - 1))
            edge = replace(self.sample, started=now - 30*86400)
            self.store.record(self.sample)
            self.store.record(edge)
            self.assertEqual(self.rows(), [self.sample, edge])
            self.assertEqual(self.rows(now), [self.sample])
            version = self.store.version
            self.assertEqual(self.rows(now+1), [])
            self.assertEqual(self.store.version, version)
        with patch("ocs_proxy.usage.time.time", return_value=now+1):
            self.assertEqual(self.rows(), [self.sample])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM usage").fetchone(), (1,))

    def test_concurrent_order_clear_and_close_drains_queue(self):
        items = [replace(self.sample, started=self.sample.started-i, input_tokens=i) for i in range(40)]
        with ThreadPoolExecutor(max_workers=6) as clients:
            list(clients.map(self.store.record, reversed(items)))
        before = self.store.snapshot(0)
        cleared = self.store.clear()
        self.store.record(items[3])
        self.store.close()
        self.store.close()
        self.assertEqual(before.result(timeout=1), items)
        self.assertTrue(cleared.result(timeout=1))
        self.store.record(items[2])
        self.assertFalse(self.store.clear().result(timeout=1))
        reopened = UsageStore(self.directory)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.snapshot(0).result(timeout=3), [items[3]])

    def test_directory_change_keeps_queued_work_separate(self):
        started, release = Event(), Event()
        execute = usage_store._execute

        def paused(path, action, value):
            if not started.is_set():
                started.set()
                if not release.wait(3):
                    raise TimeoutError
            return execute(path, action, value)

        other = self.home / "other"
        with patch("ocs_proxy.usage._execute", side_effect=paused):
            try:
                self.store.record(self.sample)
                self.assertTrue(started.wait(2))
                old = self.store.snapshot(0)
                self.store.configure(other)
                self.assertEqual(self.store.directory, other)
                self.assertFalse(old.done())
            finally:
                release.set()
            self.assertEqual(old.result(timeout=3), [self.sample])
            self.assertEqual(self.rows(), [])
        self.store.record(replace(self.sample, model="backup"))
        self.assertTrue(self.store.clear().result(timeout=3))
        self.store.configure(self.directory)
        self.assertEqual(self.rows(), [self.sample])

    def test_foreign_empty_corrupt_and_future_files_are_untouched(self):
        self.directory.mkdir()
        self.store.record(self.sample)
        self.assertEqual(self.rows(), [self.sample])
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version = 999")
        future = self.path.read_bytes()
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE private_data(value TEXT)")
            foreign = db.serialize()
        for content in (b"", b"not a database", future, foreign):
            with self.subTest(size=len(content)):
                self.path.write_bytes(content)
                self.store.record(self.sample)
                self.assertEqual(self.rows(), [])
                self.assertFalse(self.store.clear().result(timeout=3))
                self.assertTrue(self.store.error)
                self.assertNotIn(str(self.home), self.store.error)
                self.assertEqual(self.path.read_bytes(), content)

    def test_lock_timeout_and_recovery(self):
        self.store.record(self.sample)
        self.assertEqual(self.rows(), [self.sample])
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertFalse(self.store.clear().result(timeout=3))
            self.assertTrue(self.store.error)
        self.store.record(replace(self.sample, status=503))
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.store.error, "")


if __name__ == "__main__":
    unittest.main()
