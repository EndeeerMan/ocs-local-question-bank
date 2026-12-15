"""仅在临时目录中验证手动、自动和异步日志的保存边界。"""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from ocs_proxy.history import LogSession
from ocs_proxy.settings import Settings
from test_log_window import example


class LogSessionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = Settings(log_directory=str(self.root / "历史 甲"))
        self.auto = replace(self.config, auto_save_logs=True)
        self.report = example()

    def test_manual_default_never_writes_on_record_read_clear_or_close(self):
        with closing(LogSession(self.config)) as log:
            self.assertFalse(log.auto)
            log.record_question(self.report)
            log.record_message("仅在内存")
            self.assertEqual(log.reports.get(1), self.report)
            self.assertEqual(log.archive.list_reports(), (0, ()))
            self.assertEqual(log.archive.list_messages(), (0, ()))
            self.assertTrue(log.clear_local().result(timeout=5))
            self.assertEqual(list(log.history), ["仅在内存"])
        self.assertFalse(self.config.history_folder.exists())

    def test_capacity_warning_by_count_and_size_and_saved_prefix(self):
        for by_size in (False, True):
            config = replace(self.config, log_directory=str(self.root / str(by_size)))
            with self.subTest(by_size=by_size), closing(LogSession(config)) as log:
                if by_size:
                    log.reports.budget = 5 * self.report.size
                else:
                    log.reports.limit = 5
                for _ in range(3):
                    log.record_question(self.report)
                self.assertFalse(log.capacity_warning())
                log.record_question(self.report)
                self.assertIn("保存本次", log.capacity_warning())
                self.assertEqual(log.evicted_questions, 0)
                self.assertFalse(log.archive.path.exists())
                self.assertTrue(log.save().result(timeout=5))
                self.assertFalse(log.capacity_warning())
                log.record_question(self.report)
                log.record_question(self.report)
                self.assertEqual(log.evicted_questions, 1)
                self.assertFalse(log.capacity_warning())
                log.record_question(self.report)
                log.record_question(self.report)
                self.assertTrue(log.capacity_warning())
                log.configure(replace(config, auto_save_logs=True))
                self.assertFalse(log.capacity_warning())
                log.configure(config)
                self.assertTrue(log.capacity_warning())
                log.clear_memory()
                self.assertFalse(log.capacity_warning())
                self.assertEqual(log.evicted_questions, 0)

    def test_one_large_question_can_displace_multiple_reports(self):
        with closing(LogSession(self.config)) as log:
            log.reports.budget = 4 * self.report.size
            for _ in range(3):
                log.record_question(self.report)
            log.record_question(replace(self.report, question="x" * (6 * self.report.size)))
            self.assertEqual(log.evicted_questions, 3)
            self.assertTrue(log.capacity_warning())
            self.assertEqual(log.unsaved_questions(), 1)
            self.assertFalse(log.archive.path.exists())

    def test_unsaved_prompt_counts_only_current_directory(self):
        with closing(LogSession(self.config)) as log:
            log.record_question(self.report)
            self.assertEqual(log.unsaved_questions(), 1)
            self.assertTrue(log.save().result(timeout=5))
            self.assertEqual(log.unsaved_questions(), 0)
            log.configure(replace(self.auto, log_directory=str(self.root / "第二个目录")))
            log.record_question(self.report)
            self.assertTrue(log.save().result(timeout=5))
            self.assertEqual(log.unsaved_questions(), 0)
            self.assertTrue(log.clear_local().result(timeout=5))
            self.assertEqual(log.unsaved_questions(), 2)
            log.clear_memory()
            self.assertEqual(log.unsaved_questions(), 0)

    def test_manual_repeated_snapshots_and_identical_new_entries(self):
        with closing(LogSession(self.config)) as log:
            for count in (1, 2):
                log.record_question(self.report)
                log.record_message("同一内容")
                first, second = log.save(), log.save()
                self.assertTrue(first.result(timeout=5))
                self.assertTrue(second.result(timeout=5))
                total, rows = log.archive.list_reports()
                self.assertEqual(total, count)
                self.assertEqual([log.archive.get(n) for n, _ in rows], [self.report] * count)
                self.assertEqual(log.archive.list_messages(), (count, ("同一内容",) * count))
                self.assertEqual(log.pending, 0)
                log.clear_memory()
                self.assertEqual(log.reports.snapshot()[1], ())
                self.assertFalse(log.history)
                self.assertEqual(log.archive.list_reports()[0], count)

    def test_return_to_folder_rechecks_saved_ids_without_writing(self):
        other = replace(self.config, log_directory=str(self.root / "历史 乙"))
        with closing(LogSession(self.config)) as log:
            log.reports.limit = 2
            log.record_question(self.report)
            self.assertTrue(log.save().result(5))
            first = log.archive
            original = first.path.read_bytes()
            log.configure(other)
            log.record_question(self.report)
            self.assertTrue(log.save().result(5))
            self.assertEqual(log.unsaved_questions(), 0)
            log.configure(self.config)
            log._worker.submit(lambda: None).result(5)
            self.assertEqual(log.unsaved_questions(), 1)
            self.assertFalse(log.capacity_warning())
            self.assertEqual(first.path.read_bytes(), original)
            log.configure(other)
            log._worker.submit(lambda: None).result(5)
            self.assertEqual(log.unsaved_questions(), 0)
            # 原目录已被其他会话清空，不能因路径相同就误认为仍已保存。
            first.clear()
            log.configure(self.config)
            log._worker.submit(lambda: None).result(5)
            self.assertEqual(log.unsaved_questions(), 2)
            self.assertTrue(log.capacity_warning())

    def test_switch_back_while_save_is_pending_observes_committed_result(self):
        other = replace(self.config, log_directory=str(self.root / "未用目录"))
        with closing(LogSession(self.config)) as log:
            ready, resume = self.pause_writes(log.archive)
            log.record_question(self.report)
            try:
                saved = log.save()
                self.assertTrue(ready.wait(3))
                log.configure(other)
                log.configure(self.config)
                self.assertEqual(log.unsaved_questions(), 1)
            finally:
                resume.set()
            self.assertTrue(saved.result(5))
            log._worker.submit(lambda: None).result(5)
            self.assertEqual(log.unsaved_questions(), 0)
            self.assertEqual(log.pending, 0)
            self.assertFalse(other.history_folder.exists())

    def test_unreadable_folder_cannot_hide_unsaved_reports(self):
        with closing(LogSession(self.config)) as log:
            log.record_question(self.report)
            self.assertTrue(log.save().result(5))
            other = replace(self.config, log_directory=str(self.root / "损坏的目录"))
            other.history_folder.mkdir()
            file = other.history_folder / "ocs-history.sqlite3"
            file.write_bytes(b"unrelated")
            log.configure(other)
            log._worker.submit(lambda: None).result(5)
            self.assertEqual(log.unsaved_questions(), 1)
            self.assertEqual(file.read_bytes(), b"unrelated")
            self.assertEqual(log.pending, 0)

    def test_manual_retained_window_does_not_resave_overlapping_rows(self):
        with closing(LogSession(self.config)) as log:
            for n in range(201):
                log.record_message(str(n))
                log.record_question(replace(self.report, question=f"题 {n}"))
            self.assertTrue(log.save().result(timeout=5))
            log.record_message("201")
            log.record_question(replace(self.report, question="题 201"))
            self.assertTrue(log.save().result(timeout=5))
            total, rows = log.archive.list_reports(limit=300)
            self.assertEqual(total, 201)
            self.assertEqual([r.question for _, r in rows], [f"题 {n}" for n in range(201, 0, -1)])
            self.assertEqual(log.archive.list_messages(limit=300), (201, tuple(map(str, range(1, 202)))))

    def test_auto_flush_on_close_and_restart(self):
        for n in (1, 2):
            with closing(LogSession(self.auto)) as log:
                self.assertEqual(log.archive.list_reports()[0], n - 1)
                self.assertEqual(log.reports.snapshot()[1], ())
                log.record_question(self.report)
                log.record_message("每次运行都记录")
            self.assertEqual(log.pending, 0)
            self.assertEqual(log.archive.list_reports()[0], n)
            self.assertEqual(log.archive.get(n), self.report)
            self.assertEqual(log.archive.list_messages(), (n, ("每次运行都记录",) * n))

    def pause_writes(self, archive):
        ready, resume = Event(), Event()
        save = archive.save

        def delayed(*args):
            ready.set()
            if not resume.wait(5):
                raise TimeoutError("测试未释放写入线程")
            return save(*args)

        self.enterContext(patch.object(archive, "save", delayed))
        return ready, resume

    def test_switch_directory_while_snapshot_is_pending(self):
        with closing(LogSession(self.config)) as log:
            old = log.archive
            ready, resume = self.pause_writes(old)
            log.record_question(self.report)
            log.record_message("甲")
            try:
                saved = log.save()
                self.assertTrue(ready.wait(5))
                log.configure(replace(self.auto, log_directory=str(self.root / "历史 乙")))
                self.assertEqual(log.archive.path.parent, self.root / "历史 乙")
                self.assertFalse(log.archive.path.exists())
                version = log.version
            finally:
                resume.set()
            self.assertTrue(saved.result(timeout=5))
            self.assertEqual((log.version, log.notice, log.error), (version, "", ""))
            log.record_question(replace(self.report, question="另一题"))
            log.record_message("乙")
        self.assertEqual(old.list_messages(), (1, ("甲",)))
        self.assertEqual(old.get(1), self.report)
        self.assertEqual(log.archive.list_messages(), (1, ("乙",)))
        self.assertEqual(log.archive.get(1).question, "另一题")

    def test_clear_is_queued_between_writes_and_preserves_memory(self):
        with closing(LogSession(self.auto)) as log:
            ready, resume = self.pause_writes(log.archive)
            try:
                log.record_question(self.report)
                self.assertTrue(ready.wait(5))
                log.record_message("旧")
                clear = log.clear_local()
                log.record_question(replace(self.report, question="新题"))
                log.record_message("新")
                self.assertFalse(clear.done())
                self.assertGreater(log.pending, 1)
            finally:
                resume.set()
            self.assertTrue(clear.result(timeout=5))
        self.assertEqual(log.pending, 0)
        self.assertEqual(log.archive.list_messages(), (1, ("新",)))
        total, ((_, summary),) = log.archive.list_reports()
        self.assertEqual((total, summary.question), (1, "新题"))
        self.assertEqual(list(log.history), ["旧", "新"])
        self.assertEqual(log.reports.get(1), self.report)

    def test_write_clear_and_bundle_failures_are_distinct_and_recoverable(self):
        with closing(LogSession(self.config)) as log:
            unrelated = log.archive.path
            unrelated.parent.mkdir()
            unrelated.write_bytes(b"unrelated data")
            log.record_question(self.report)
            log.record_message("private-content")
            self.assertFalse(log.save().result(timeout=5))
            self.assertIn("未保存", log.error)
            self.assertNotIn("private-content", log.error)
            self.assertFalse(log.clear_local().result(timeout=5))
            self.assertIn("清空失败", log.error)
            self.assertEqual(unrelated.read_bytes(), b"unrelated data")
            log.configure(replace(self.config, log_directory=str(self.root / "新目录")))
            self.assertFalse(log.error)
            self.assertFalse(log.save(unrelated).result(timeout=5))
            self.assertIn("打包失败", log.error)
            self.assertEqual(log.archive.get(1), self.report)
            self.assertEqual(unrelated.read_bytes(), b"unrelated data")
            self.assertTrue(log.save(self.root / "导出").result(timeout=5))
            self.assertFalse(log.error)
            self.assertIn(".zip", log.notice)
            self.assertEqual(log.archive.list_reports()[0], 1)
            self.assertEqual(log.pending, 0)

    def test_auto_error_does_not_echo_underlying_exception(self):
        with closing(LogSession(self.auto)) as log:
            self.enterContext(patch.object(log.archive, "save", side_effect=OSError("private-path")))
            log.record_message("仅在内存")
        self.assertEqual(log.pending, 0)
        self.assertIn("未保存", log.error)
        self.assertNotIn("private-path", log.error)
        self.assertFalse(log.archive.path.exists())
