import base64
from dataclasses import replace
from datetime import datetime
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from log_archive import Archive
from log_bundle import export_bundle
from question_report import Picture, QuestionReport


REPORT = QuestionReport(
    started="2026-12-14 12:00:00", provider="模拟网关", model="test", protocol="chat", source="chat",
    status=200, upstream_status=200, elapsed=0.45, question="第一题 [图片1]", request_json="{}",
    answer="答复 A", ocs_answer="A", response_json="{}",
    images=(Picture("题干 [图片1]", "image/png", b"example bytes"),),
    error="", usage="", skipped=0, digest="f" * 64,
)


class BundleTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.archive = Archive(self.home / "保存目录")
        self.out = self.home / "导出目录"

    def test_archive_round_trip_stays_on_one_snapshot(self):
        bad = '<script>alert("test")</script>&'
        second = replace(REPORT, question=bad, ocs_answer="", error=bad, status=502, started=bad)
        self.archive.save([("a", replace(REPORT, ocs_answer=bad)), ("b", second)], [("m", "第一条记录")])
        (self.archive.path.parent / "settings.dpapi").write_bytes(b"synthetic-private-settings")
        backup = self.archive.backup_to

        def save_during_export(path):
            backup(path)
            self.archive.save([("c", REPORT)], [("n", "导出期间新增")])

        with patch.object(self.archive, "backup_to", save_during_export):
            path = export_bundle(self.archive, self.out)
        self.assertEqual(list(self.out.iterdir()), [path])
        with ZipFile(path) as bundle:
            self.assertIsNone(bundle.testzip())
            self.assertEqual(set(bundle.namelist()), {"ocs-history.sqlite3", "index.html", "runtime.log",
                                                     "reports/000001.html", "reports/000002.html"})
            self.assertEqual(bundle.read("runtime.log").decode(), "第一条记录\n")
            index = bundle.read("index.html").decode()
            self.assertIn("default-src 'none'", index)
            self.assertNotIn(bad, index)
            self.assertIn(escape(bad), index)
            self.assertLess(index.index("reports/000001.html"), index.index("reports/000002.html"))
            self.assertIn('href="runtime.log"', index)
            page = bundle.read("reports/000001.html").decode()
            self.assertIn(base64.b64encode(REPORT.images[0].data).decode(), page)
            self.assertIn(escape(bad), page)
            bundle.extract("ocs-history.sqlite3", self.home)
        restored = Archive(self.home)
        self.assertEqual(restored.list_reports()[0], 2)
        self.assertEqual(restored.get(2), second)
        self.assertEqual(restored.list_messages(), (1, ("第一条记录",)))
        self.assertEqual(self.archive.list_reports()[0], 3)

    def test_all_pages_in_save_order(self):
        rows = [(str(i), replace(REPORT, question=f"题号 [{i}]", images=())) for i in range(105)]
        lines = [f"日志 {i}" for i in range(217)]
        self.archive.save(rows, [(str(i), text) for i, text in enumerate(lines)])
        with ZipFile(export_bundle(self.archive, self.out)) as bundle:
            self.assertEqual(bundle.read("runtime.log").decode().splitlines(), lines)
            index = bundle.read("index.html").decode()
            positions = [index.index(r.question) for _, r in rows]
            self.assertEqual(positions, sorted(positions))
            for n, (_, report) in enumerate(rows, 1):
                self.assertIn(report.question, bundle.read(f"reports/{n:06d}.html").decode())

    @patch("log_bundle.datetime")
    def test_same_second_no_overwrite_and_empty_history(self, clock):
        clock.now.return_value = datetime(2026, 12, 14, 12, 0, 0)
        self.archive.save((), ())
        self.out.mkdir()
        existing = self.out / "OCS-日志-20261214-120000.zip"
        existing.write_bytes(b"keep")
        first = export_bundle(self.archive, self.out)
        second = export_bundle(self.archive, self.out)
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertNotEqual(first, second)
        self.assertEqual(set(self.out.iterdir()), {existing, first, second})
        for path in (first, second):
            with ZipFile(path) as bundle:
                self.assertEqual(bundle.read("runtime.log"), b"")
                self.assertIn("未保存题目报告", bundle.read("index.html").decode())

    def test_cleanup_on_missing_or_failed_export(self):
        with self.assertRaises(FileNotFoundError):
            export_bundle(self.archive, self.out)
        self.assertFalse(self.archive.path.exists())
        self.assertEqual(list(self.out.iterdir()), [])
        self.archive.save([("a", REPORT)], [])
        with patch("log_bundle.render_html", side_effect=OSError("写入失败")), self.assertRaises(OSError):
            export_bundle(self.archive, self.out)
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(self.archive.get(1), REPORT)
