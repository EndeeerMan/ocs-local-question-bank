"""验证本地日志库和 ZIP 归档在保存、清空和并发写入时的行为。"""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from html import escape
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from ocs_proxy.history import Archive, export_bundle
from ocs_proxy.report import Picture, QuestionReport


SAMPLE = QuestionReport(
    started="2026-12-14 12:34:56", provider="本地网关 Straße", model="Vision-7", protocol="genai",
    source="responses", status=200, upstream_status=200, elapsed=1.2345678901,
    question="题干 [图片1]\nA. [图片2]\nB. 10%_哦 🎵", request_json='{"body":"<已隐藏>"}',
    answer="模型原文", ocs_answer="答案甲", response_json='{"text":"答案甲"}',
    images=(Picture("题干 [图片1]", "image/png", b"\x89PNG\0\xff"),
            Picture("选项 A [图片2]", "image/jpeg", bytes(range(256)))),
    error="", usage="输入 112，输出 8", skipped=1, digest="a" * 64)
FAILURE = replace(SAMPLE, question="另一个问题", images=(), answer="", ocs_answer="", status=502,
                  upstream_status=None, error="连接失败")


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "中文日志 % #"
        self.archive = Archive(self.directory)

    def test_only_save_creates_database(self):
        archive = self.archive
        self.assertEqual(archive.path, self.directory / "ocs-history.sqlite3")
        self.assertEqual(archive.list_reports(), (0, ()))
        self.assertEqual(archive.list_messages(), (0, ()))
        self.assertIsNone(archive.get(1))
        archive.clear()
        with self.assertRaises(FileNotFoundError):
            archive.backup_to(self.root / "absent.db")
        self.assertFalse(self.directory.exists())
        self.assertEqual(archive.save((), ()), (0, 0))
        self.assertTrue(archive.path.is_file())

    def test_roundtrip_order_duplicates_and_search(self):
        self.assertEqual(self.archive.save([("a", SAMPLE), ("b", FAILURE), ("a", FAILURE)],
                                           [("a", "日志"), ("a", "重复")]), (2, 1))
        archive = Archive(self.directory)
        self.assertEqual(archive.save(iter([("a", FAILURE), ("c", SAMPLE)]),
                                      iter([("b", "日志"), ("c", "结束")])), (1, 2))
        count, rows = archive.list_reports()
        self.assertEqual(count, 3)
        self.assertEqual([archive.get(number) for number, _ in rows], [SAMPLE, FAILURE, SAMPLE])
        self.assertEqual([s.question for _, s in rows], [SAMPLE.question, FAILURE.question, SAMPLE.question])
        self.assertEqual((rows[0][1].started, rows[0][1].ocs_answer), (SAMPLE.started, SAMPLE.ocs_answer))
        self.assertEqual(rows[1][1].error, FAILURE.error)
        self.assertEqual(archive.list_reports(offset=1, limit=1), (3, rows[1:2]))
        self.assertEqual(archive.list_reports(state=2), (1, rows[1:2]))
        for query in ("12:34", "题干", "答案甲", "模型原文", "vision-7", "STRASSE", "%_"):
            self.assertEqual(archive.list_reports(query, state=1), (2, rows[::2]))
        self.assertEqual(archive.list_reports("%_")[0], 2)
        self.assertEqual(archive.list_reports("' OR 1=1 --"), (0, ()))
        self.assertEqual(archive.list_messages(limit=2), (3, ("日志", "结束")))
        self.assertEqual(archive.list_messages(offset=1, limit=2), (3, ("日志", "日志")))
        self.assertEqual(archive.list_messages(offset=3), (3, ()))

    def test_repeated_saves_do_not_consume_report_or_message_ids(self):
        for _ in range(3):
            self.archive.save([("first", SAMPLE)], [("first", "初次")])
        self.assertEqual(self.archive.save([("first", FAILURE), ("next", SAMPLE)],
                                           [("first", "重复"), ("next", "新增")]), (1, 1))
        self.assertEqual([n for n, _ in self.archive.list_reports()[1]], [2, 1])
        self.assertEqual(self.archive.get(1), SAMPLE)
        with closing(sqlite3.connect(self.archive.path)) as db:
            self.assertEqual(db.execute("SELECT id, message FROM messages ORDER BY id").fetchall(),
                             [(1, "初次"), (2, "新增")])

    def test_summaries_do_not_fetch_binary_or_json(self):
        self.archive.save([("1", SAMPLE)], [])
        real_connect = sqlite3.connect

        def guarded_connect(*args, **kwargs):
            db = real_connect(*args, **kwargs)
            def authorize(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and (table == "pictures" or column in ("request_json", "response_json")):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
            return db

        with patch("ocs_proxy.history.sqlite3.connect", guarded_connect):
            self.assertEqual(self.archive.list_reports("题干")[0], 1)
        with closing(real_connect(self.archive.path)) as db:
            self.assertEqual(db.execute("SELECT typeof(data) FROM pictures").fetchall(), [("blob",)] * 2)

    def test_long_answers_only_shortened_for_display(self):
        long_text = "长" * 4096 + "查询末尾"
        report = replace(SAMPLE, question="测试", ocs_answer=long_text, error="错" * 4096)
        self.archive.save([("a", report)], [])
        count, ((number, summary),) = self.archive.list_reports("查询末尾")
        self.assertEqual(count, 1)
        self.assertEqual(summary.ocs_answer, long_text[:512])
        self.assertEqual(len(summary.error), 512)
        self.assertEqual(self.archive.get(number), report)
        copy = Archive(self.root)
        self.archive.backup_to(copy.path)
        self.assertEqual(copy.get(number), report)

    def test_transaction_rolls_back_reports_images_and_messages(self):
        def broken():
            yield "a", "保存中"
            raise RuntimeError("中断")
        with self.assertRaises(RuntimeError):
            self.archive.save([("a", SAMPLE)], broken())
        self.assertEqual(self.archive.list_reports(), (0, ()))
        self.assertEqual(self.archive.list_messages(), (0, ()))
        self.assertEqual(self.archive.save([("a", SAMPLE)], [("a", "重试")]), (1, 1))

    def test_backup_during_uncommitted_transaction(self):
        self.archive.save([("old", SAMPLE)], [("old", "保存完成")])
        pending, release = Event(), Event()

        def delayed():
            pending.set()
            self.assertTrue(release.wait(5))
            yield "new", "之后保存"

        copy = Archive(self.root)
        with ThreadPoolExecutor(max_workers=1) as pool:
            saving = pool.submit(self.archive.save, [("new", FAILURE)], delayed())
            try:
                self.assertTrue(pending.wait(5))
                self.archive.backup_to(copy.path)
            finally:
                release.set()
            self.assertEqual(saving.result(), (1, 1))
        self.assertEqual(copy.list_reports()[0], 1)
        self.assertEqual(copy.list_messages(), (1, ("保存完成",)))
        self.assertEqual(self.archive.list_reports()[0], 2)

    def test_backup_and_clear_only_owned_data(self):
        self.archive.save([("a", SAMPLE)], [("a", "日志")])
        number = self.archive.list_reports()[1][0][0]
        copy = Archive(self.root)
        self.archive.backup_to(copy.path)
        with self.assertRaises(FileExistsError):
            self.archive.backup_to(copy.path)
        other = self.directory / "other.db"
        other.write_bytes(b"other")
        self.archive.clear()
        fresh = Archive(self.directory)
        self.assertIsNone(fresh.get(number))
        self.assertEqual(fresh.list_messages(), (0, ()))
        with closing(sqlite3.connect(fresh.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pictures").fetchone(), (0,))
        self.assertEqual(other.read_bytes(), b"other")
        self.assertEqual(copy.get(number), SAMPLE)
        self.assertEqual(copy.list_messages(), (1, ("日志",)))
        fresh.save([("a", FAILURE)], [])
        self.assertIsNone(fresh.get(number))

    def test_refuse_wrong_application_or_newer_version(self):
        self.archive.save([("a", SAMPLE)], [])
        for pragma in ("user_version=99", "user_version=1; PRAGMA application_id=0"):
            with closing(sqlite3.connect(self.archive.path)) as db:
                db.executescript("PRAGMA " + pragma)
            original = self.archive.path.read_bytes()
            with self.assertRaises(ValueError):
                self.archive.clear()
            with self.assertRaises(ValueError):
                self.archive.save([("b", FAILURE)], [])
            with self.assertRaises(ValueError):
                self.archive.backup_to(self.root / "bad.db")
            self.assertEqual(self.archive.path.read_bytes(), original)

    def test_existing_empty_file_not_claimed(self):
        self.directory.mkdir()
        self.archive.path.touch()
        with self.assertRaises(ValueError):
            self.archive.save([("a", SAMPLE)], [])
        self.assertEqual(self.archive.path.read_bytes(), b"")

    def test_mismatched_picture_or_message_columns_block_save_and_clear(self):
        for table in ("pictures", "messages"):
            with self.subTest(table=table):
                archive = Archive(self.root / table)
                archive.save([("a", SAMPLE)], [("a", "已有记录")])
                with closing(sqlite3.connect(archive.path)) as db, db:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN extra TEXT")
                original = archive.path.read_bytes()
                with self.assertRaises(ValueError):
                    archive.clear()
                with self.assertRaises(ValueError):
                    archive.save([("b", FAILURE)], [])
                self.assertEqual(archive.path.read_bytes(), original)

    def test_parallel_connections(self):
        def save(index):
            archive = self.archive if index % 2 else Archive(self.directory)
            uid = str(index)
            added = archive.save([("shared", SAMPLE), (uid, SAMPLE)], [("shared", "通用"), (uid, uid)])
            total, page = archive.list_reports()
            self.assertEqual(total, len(page))
            return added
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(save, range(15)))
        self.assertEqual(tuple(map(sum, zip(*results))), (16, 16))
        self.assertEqual(self.archive.list_messages()[0], 16)
        self.assertEqual(self.archive.list_reports()[0], 16)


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

    def test_index_and_report_distinguish_failed_and_reviewable_questions(self):
        warning = '请核对 <图片1> & "选项 A"'
        cases = (
            (REPORT, "请求成功", "请求成功"),
            (replace(REPORT, skipped=1), "需核对", "请求成功 · 需核对"),
            (replace(REPORT, warnings=warning), "需核对", "请求成功 · 需核对"),
            (replace(FAILURE, warnings=warning), "请求失败", "请求失败"),
        )
        self.archive.save([(str(i), r) for i, (r, _, _) in enumerate(cases)], [])
        with ZipFile(export_bundle(self.archive, self.out)) as bundle:
            index = bundle.read("index.html").decode()
            self.assertIn('scope="col"', index)
            self.assertIn("@media print", index)
            for number, (report, label, detail) in enumerate(cases, 1):
                path = f"reports/{number:06d}.html"
                row = index.split(f'href="{path}"', 1)[1].split("</tr>", 1)[0]
                self.assertIn(f">{label}</span>", row)
                self.assertIn(escape(report.error or report.ocs_answer), row)
                page = bundle.read(path).decode()
                self.assertIn(f">{detail}</span>", page)
                if report.warnings:
                    self.assertIn(escape(warning), page)
                    self.assertNotIn(warning, page)

    def test_compare_answers_and_keep_long_request_and_response_text(self):
        report = replace(REPORT, question="第一行\n第二行", answer="模型的原文\n第二段", ocs_answer="返回的答案",
                         request_json='{"text":"' + "A" * 4096 + '<&>"}', response_json='{"answer":"返回的答案"}',
                         diagnostics="耗时 1.25 秒\n合计 $0.001", retries="第一次 · HTTP 503")
        self.archive.save([("one", report)], [])
        with ZipFile(export_bundle(self.archive, self.out)) as bundle:
            page = bundle.read("reports/000001.html").decode()
        values = (report.question, report.answer, report.ocs_answer, report.diagnostics, report.retries,
                  report.request_json, report.response_json, report.digest)
        positions = [page.index(escape(text)) for text in values]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(page.count("<details open>"), 2)
        for rule in ("@media print", "@media screen", "overflow-wrap:anywhere", "white-space:pre-wrap"):
            self.assertIn(rule, page)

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

    @patch("ocs_proxy.history.datetime")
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
        with patch("ocs_proxy.history.render_html", side_effect=OSError("写入失败")), self.assertRaises(OSError):
            export_bundle(self.archive, self.out)
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(self.archive.get(1), REPORT)
