"""仅使用合成报告以及临时日志库，验证重试记录与旧日志兼容性。"""
from contextlib import closing
from dataclasses import replace
from html import escape
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from zipfile import ZipFile

from ocs_proxy.history import Archive, export_bundle
from ocs_proxy.report import QuestionTrace, render_html
from ocs_proxy.ui_report import QuestionView
from test_log_archive import SAMPLE


HISTORY = "第 1 次连接中断，重试\n第 2 次收到 HTTP 503 <等待> & 重试"


class RetryHistoryTests(unittest.TestCase):
    def test_review_filter_and_warning_search_share_summary_flags(self):
        archive = Archive(Path(self.enterContext(TemporaryDirectory())))
        clean = replace(SAMPLE, skipped=0)
        warning = replace(clean, warnings="提示" * 300 + "Check-Blank")
        failed = replace(SAMPLE, warnings="Check-Blank", error="请求中断", status=502)
        archive.save([("ok", clean), ("skip", SAMPLE), ("warn", warning), ("fail", failed)], [])
        total, rows = archive.list_reports()
        self.assertEqual(total, 4)
        self.assertEqual([n for n, r in rows if r.needs_review is True], [3, 2])
        self.assertTrue(all(r.needs_review is False for n, r in rows if n in (1, 4)))
        self.assertEqual(archive.list_reports(state=1), (3, rows[1:]))
        self.assertEqual(archive.list_reports(state=3), (2, rows[1:3]))
        self.assertEqual(archive.list_reports(state=3, offset=1, limit=1), (2, rows[2:3]))
        self.assertEqual(archive.list_reports("CHECK-BLANK"), (2, rows[:2]))
        self.assertEqual(archive.list_reports("check-blank", state=2), (1, rows[:1]))
        self.assertEqual(archive.list_reports("check-blank", state=3), (1, rows[1:2]))

    def test_trace_redacts_retries_and_preserves_outcome(self):
        provider = SimpleNamespace(name="服务商", model="模型", protocol="chat", key="provider-secret",
                                   headers={"X-Test": "header-secret"}, url="https://example.test/")
        config = SimpleNamespace(current=provider, token="local-secret")
        trace = QuestionTrace("2026-12-14", {})
        self.assertEqual(trace.finish(config, "chat", 200, 1.0, "", 0).retries, "")
        trace.retries = HISTORY + "\nprovider-secret header-secret local-secret https://example.test/?x=query-secret"
        for status, error in ((200, ""), (502, "连接失败")):
            report = trace.finish(config, "chat", status, 1.0, error, 0)
            self.assertEqual((report.status, report.error), (status, error))
            self.assertIn(HISTORY, report.retries)
            self.assertNotIn("secret", report.retries)
            self.assertNotIn("secret", render_html(report))

    def test_ui_and_html_only_show_nonempty_retry_history(self):
        for retries in ("", HISTORY):
            report = replace(SAMPLE, images=(), retries=retries)
            view = SimpleNamespace(text=Mock(), _slots=[], _cancel=Mock(), _close_zoom=None)
            QuestionView.show(view, report)
            text = "".join(call.args[1] for call in view.text.insert.call_args_list)
            page = render_html(report)
            for output in (text, page):
                self.assertEqual(output.count("重试记录"), int(bool(retries)))
                self.assertIn(SAMPLE.ocs_answer, output)
            if retries:
                self.assertIn(HISTORY, text)
                self.assertIn(escape(HISTORY), page)
                self.assertNotIn("<等待>", page)


class LegacyRetryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = Archive(self.root / "日志")
        self.archive.save([("old", SAMPLE)], [("m", "原运行记录")])
        # 在临时目录重建 v1 格式，保留原有题目、图片、消息与唯一编号。
        with closing(sqlite3.connect(self.archive.path)) as db, db:
            db.execute("ALTER TABLE reports DROP COLUMN diagnostics")
            db.execute("ALTER TABLE reports DROP COLUMN warnings")
            db.execute("ALTER TABLE reports DROP COLUMN retries")
            db.execute("PRAGMA user_version = 1")

    def version(self, archive):
        with closing(sqlite3.connect(archive.path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("PRAGMA user_version").fetchone()[0]

    def test_legacy_review_filter_uses_skipped_without_upgrading(self):
        for version in (1, 2):
            with self.subTest(version=version):
                if version == 2:
                    with closing(sqlite3.connect(self.archive.path)) as db, db:
                        db.execute("ALTER TABLE reports ADD COLUMN retries TEXT NOT NULL DEFAULT ''")
                        db.execute("PRAGMA user_version = 2")
                original = self.archive.path.read_bytes()
                total, ((number, report),) = self.archive.list_reports("vision", state=3)
                self.assertEqual((total, number), (1, 1))
                self.assertIs(report.needs_review, True)
                self.assertEqual(self.archive.list_reports("Check-Blank"), (0, ()))
                self.assertEqual(self.version(self.archive), version)
                self.assertEqual(self.archive.path.read_bytes(), original)

    def test_old_database_and_zip_remain_unmodified_on_read(self):
        original = self.archive.path.read_bytes()
        self.assertEqual(self.archive.list_reports()[0], 1)
        self.assertEqual(self.archive.get(1), SAMPLE)
        self.assertEqual(self.archive.get(1).retries, "")
        with ZipFile(export_bundle(self.archive, self.root / "导出")) as bundle:
            self.assertNotIn("重试记录", bundle.read("reports/000001.html").decode())
            bundle.extract("ocs-history.sqlite3", self.root)
        restored = Archive(self.root)
        self.assertEqual(self.version(restored), 1)
        self.assertEqual(restored.get(1), SAMPLE)
        self.assertEqual(restored.list_messages(), (1, ("原运行记录",)))
        self.assertEqual(self.archive.path.read_bytes(), original)

    def test_v2_read_and_upgrade_with_diagnostics(self):
        with closing(sqlite3.connect(self.archive.path)) as db, db:
            db.execute("ALTER TABLE reports ADD COLUMN retries TEXT NOT NULL DEFAULT ''")
            db.execute("PRAGMA user_version = 2")
        original = self.archive.path.read_bytes()
        self.assertEqual(self.archive.get(1), SAMPLE)
        self.assertEqual(original, self.archive.path.read_bytes())
        new = replace(SAMPLE, warnings="选项 A <缺图>", diagnostics="第 1 次 · 0.333 秒 · $0.12", retries=HISTORY)
        self.archive.save([("new", new)], [])
        self.assertEqual(self.version(self.archive), 3)
        self.assertEqual(self.archive.get(1), SAMPLE)
        self.assertEqual(self.archive.get(2), new)
        with ZipFile(export_bundle(self.archive, self.root / "v2")) as bundle:
            html = bundle.read("reports/000002.html").decode()
            self.assertIn(escape(new.warnings), html)
            self.assertIn(new.diagnostics, html)

    def test_save_upgrades_once_and_zip_retains_history(self):
        new = replace(SAMPLE, retries=HISTORY)
        self.assertEqual(self.archive.save([("new", new)], []), (1, 0))
        self.assertEqual(self.version(self.archive), 3)
        self.assertEqual(self.archive.save([("old", new)], []), (0, 0))
        self.assertEqual(self.archive.get(1), SAMPLE)
        self.assertEqual(self.archive.get(2), new)
        with ZipFile(export_bundle(self.archive, self.root / "导出")) as bundle:
            self.assertNotIn("重试记录", bundle.read("reports/000001.html").decode())
            self.assertIn(escape(HISTORY), bundle.read("reports/000002.html").decode())
            bundle.extract("ocs-history.sqlite3", self.root)
        restored = Archive(self.root)
        self.assertEqual(restored.get(2), new)
        self.assertEqual(restored.get(1), SAMPLE)
        self.assertEqual(restored.list_messages(), (1, ("原运行记录",)))

    def test_failed_save_rolls_back_schema_and_data(self):
        def interrupted():
            yield "new", "临时消息"
            raise RuntimeError("模拟写入中断")
        with self.assertRaises(RuntimeError):
            self.archive.save([("new", replace(SAMPLE, retries=HISTORY))], interrupted())
        self.assertEqual(self.version(self.archive), 1)
        self.assertEqual(self.archive.get(1), SAMPLE)
        self.assertIsNone(self.archive.get(2))
        self.assertEqual(self.archive.list_messages(), (1, ("原运行记录",)))
        self.assertEqual(self.archive.save([("new", SAMPLE)], []), (1, 0))
