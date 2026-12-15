"""使用临时目录和不可见的 Tk 窗口验证桌面布局，不走真实配置或代理。"""
import ctypes
import gc
import json
import sys
import threading
import time
import tkinter as tk
import unittest
from dataclasses import replace
from tempfile import TemporaryDirectory
from tkinter import ttk
from unittest.mock import patch
from zipfile import ZipFile

from ocs_proxy.ui_controls import ResizeHost, _GuiThreadInfo, _in_size_move
from ocs_proxy.history import export_bundle
from ocs_proxy.template import build_template
from ocs_proxy.ui_providers import endpoint_label
from ocs_proxy.report import render_html
from ocs_proxy.settings import BASES, PROTOCOLS, Provider, Settings
from test_log_window import example
from ocs_proxy.ui import App


def children(parent, kind):
    for child in parent.winfo_children():
        if isinstance(child, kind):
            yield child
        yield from children(child, kind)


@unittest.skipUnless(sys.platform == "win32", "Windows 桌面布局")
class CampusWindowTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gc.collect)
        self.root = root = tk.Tk()
        root.withdraw()
        root.attributes("-alpha", 0)
        self.addCleanup(root.destroy)
        self.enterContext(patch.object(tk.Misc, "winfo_screenwidth", return_value=1366))
        self.enterContext(patch.object(tk.Misc, "winfo_screenheight", return_value=768))
        root.tk.call("tk", "scaling", 2.0)  # 144 DPI
        providers = [Provider(name="主服务商", model="vision", key="fake"),
                     Provider(name="备用服务商", model="backup", key="fake2")]
        folder = self.enterContext(TemporaryDirectory())
        self.app = App(root, Settings(providers, log_directory=folder))
        self.addCleanup(self.app.journal.close)
        self.addCleanup(self.app.usage.close)
        self.save = self.enterContext(patch("ocs_proxy.ui.save"))
        root.deiconify()
        root.update()

    def tearDown(self):
        self.root.update_idletasks()
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)

    def _wait(self, ms):
        ready = tk.BooleanVar(self.root)
        self.root.after(ms, ready.set, True)
        self.root.wait_variable(ready)
        self.root.update_idletasks()

    def _settle(self, host):
        deadline = time.monotonic() + 2
        while host._job is not None:
            self.assertLess(time.monotonic(), deadline, "窗口结束拖动后未恢复布局")
            self._wait(10)

    def test_name_on_windows_template_and_reports(self):
        name = "OCS本地题库"
        self.assertEqual(self.root.title(), name)
        self.assertIn(name, [w["text"] for w in children(self.root, tk.Label)])
        self.app.logs()
        win = self.app.log_window
        win.withdraw()
        self.root.update_idletasks()
        self.assertIn(name, win.title())
        win.destroy()
        self.assertEqual(json.loads(build_template(8000, ""))[0]["name"], name)
        report = example()
        self.assertIn(f"<strong>{name}</strong>", render_html(report))
        archive = self.app.journal.archive
        archive.save([("test", report)], [])
        with ZipFile(export_bundle(archive, archive.path.parent)) as bundle:
            self.assertIn(name, bundle.read("index.html").decode())

    def test_edit_and_activation_are_distinct(self):
        app = self.app
        self.assertFalse(app.editor.winfo_ismapped())
        self.assertEqual(list(app.cards.rows), [0, 1])
        self.assertIn("使用中", [w["text"] for w in children(app.cards.rows[0], tk.Label)])
        app.edit_provider(0)
        app.toggle_key()
        app.back()
        controls = {w["text"]: w for w in children(app.cards.rows[1], ttk.Button)}
        controls["编辑服务商"].invoke()
        self.root.update()
        self.assertEqual((app.index, app.config.active), (1, 0))
        self.assertTrue(app.editor.winfo_ismapped())
        self.assertEqual(app.key_entry["show"], "●")
        self.assertTrue(app.ocs_label.winfo_ismapped())
        self.save.assert_not_called()
        app.back()
        controls["启用此服务商"].invoke()
        self.root.update()
        self.assertEqual(app.config.active, 1)
        self.assertFalse(app.ocs_label.winfo_ismapped())
        self.assertIn("备用服务商", app.current_name["text"])
        self.assertNotIn("启用此服务商", [w["text"] for w in children(app.cards.rows[1], ttk.Button)])
        self.assertIsNone(app.proxy.server)
        self.save.assert_called_once()

    def test_cancel_discard_restores_selection_and_draft(self):
        app = self.app
        app.edit_provider(0)
        app.name.set("尚未保存")
        with patch("ocs_proxy.ui.messagebox.askyesno", return_value=False) as ask:
            app.back()
            self.root.update()
        ask.assert_called_once()
        self.assertEqual(app.index, 0)
        self.assertTrue(app.editing)
        self.assertEqual(app.name.get(), "尚未保存")
        self.save.assert_not_called()

    def test_search_uses_original_indexes_and_hides_private_paths(self):
        app = self.app
        app.open_search()
        app.cards.query.set("BACKUP")
        self.root.update()
        self.assertEqual(list(app.cards.rows), [1])
        for w in children(app.cards.rows[1], ttk.Button):
            if w["text"] == "启用此服务商":
                w.invoke()
                break
        self.assertEqual(app.config.active, 1)
        app.cards.query.set("不存在")
        self.root.update()
        self.assertTrue(app.cards.empty.winfo_ismapped())
        app.close_search()
        self.assertEqual(len(app.cards.rows), 2)
        self.assertEqual(endpoint_label("https://api.example:600/v1?token=secret"), "https://api.example:600/v1")
        self.assertEqual(endpoint_label("https://api.example/secret/v1"), "https://api.example")

    def test_sidebar_filters_do_not_activate_or_change_the_copy_target(self):
        app = self.app
        backup = replace(app.config.providers[1], protocol="responses", url="https://api.example/private?x=test")
        app.config = replace(app.config, providers=[app.config.current, backup])
        app._refresh()
        address = app.address.get()
        filters = {w["value"]: w for w in children(app.sidebar, ttk.Radiobutton)}
        self.assertEqual(set(filters), {"", *PROTOCOLS})
        for item in [*filters.values(), *children(app.sidebar, ttk.Button)]:
            self.assertTrue(item.winfo_ismapped())
            self.assertGreaterEqual(item.winfo_height(), item.winfo_reqheight())
        filters["responses"].invoke()
        self.assertEqual(list(app.cards.rows), [1])
        self.assertEqual(app.cards.count.get(), "1")
        app.cards.query.set("private")
        self.root.update()
        self.assertTrue(app.cards.empty.winfo_ismapped())
        self.assertEqual(app.cards.count.get(), "0")
        app.cards.empty_action.invoke()
        self.assertEqual(list(app.cards.rows), [0, 1])
        self.assertEqual((app.config.active, app.address.get()), (0, address))
        self.assertIsNone(app.proxy.server)
        self.save.assert_not_called()

    def test_add_from_filter_and_save_with_a_different_protocol(self):
        app = self.app
        app.cards.protocol.set("genai")
        app.add_btn.invoke()
        self.root.update()
        self.assertFalse(app.sidebar.winfo_ismapped())
        self.assertEqual(app.protocol.get(), PROTOCOLS["genai"])
        self.assertEqual(app.url.get(), BASES["genai"])
        self.assertEqual(app.key.get(), "")
        app.back()
        self.assertEqual(app.cards.protocol.get(), "genai")
        app.new()
        app.protocol.set(PROTOCOLS["anthropic"])
        app._protocol_changed(None)
        app.key.set("demo")
        app.model.set("test")
        app.commit(False)
        self.root.update()
        self.assertTrue(app.sidebar.winfo_ismapped())
        self.assertEqual(app.cards.protocol.get(), "")
        self.assertEqual(list(app.cards.rows), [0, 1, 2])
        self.assertEqual(app.config.providers[2].protocol, "anthropic")
        self.assertEqual(app.config.active, 0)
        self.save.assert_called_once()

    def test_narrow_navigation_and_resize_preserve_search(self):
        app = self.app
        app.cards.query.set("备用")
        for width, narrow in ((730, True), (835, False), (1020, False)):
            self.root.geometry(f"{app.px(width)}x{app.px(490)}")
            self.root.update()
            self._settle(app.page.master)
            self.assertEqual(bool(app.nav_menu.winfo_ismapped()), narrow)
            self.assertEqual(bool(app.sidebar.winfo_ismapped()), not narrow)
            self.assertEqual(app.list_title["text"], "服务商")
            self.assertEqual(list(app.cards.rows), [1])
            for item in (app.toggle_btn, app.copy_config, app.copy_address, app.search, app.add_btn):
                self.assertTrue(item.winfo_ismapped())
                self.assertGreaterEqual(item.winfo_width(), item.winfo_reqwidth())
            self.assertEqual(app.address_entry.xview(), (0, 1))
            if narrow:
                app.compact_menu.invoke(1)
                self.assertEqual(app.cards.protocol.get(), "chat")
                self.assertEqual(app.list_title["text"], "Chat Completions")
                app.edit_provider(1)
                app.back()
                self.root.update()
                self.assertGreaterEqual(app.search.winfo_width(), app.search.winfo_reqwidth())
                self.assertFalse(app.sidebar.winfo_ismapped())
        self.save.assert_not_called()

    def test_save_inactive_restores_active_address_and_masks_key(self):
        app = self.app
        address = app.address.get()
        app.edit_provider(1)
        app.protocol.set("Google GenAI · Gemini")
        app.toggle_key()
        self.assertNotEqual(app.address.get(), address)
        app.commit(False)
        self.root.update()
        self.assertFalse(app.editing)
        self.assertEqual(app.config.active, 0)
        self.assertEqual(app.config.providers[1].protocol, "genai")
        self.assertEqual(app.address.get(), address)
        self.assertTrue(app.ocs_active)
        self.assertEqual(app.key_entry["show"], "●")
        self.assertTrue(app.toggle_btn.winfo_ismapped())
        self.save.assert_called_once()

    def test_save_inactive_redacts_its_own_key_from_log(self):
        app = self.app
        app.edit_provider(1)
        app.key.set("sample-backup-credential")
        app.name.set("备用 " + app.key.get())
        app.commit(False)
        self.assertEqual(app.config.active, 0)
        self.assertIn("已保存 备用", app.history[-1])
        self.assertIn("[已隐藏]", app.history[-1])
        self.assertNotIn(app.config.providers[1].key, app.last["text"])

    def test_failed_save_keeps_editor_and_search_does_not_mutate_draft(self):
        app = self.app
        app.new()
        app.name.set("未保存的新服务商")
        app.key.set("example")
        self.save.side_effect = OSError("locked")
        with patch("ocs_proxy.ui.messagebox.showerror") as problem:
            app.commit(False)
        problem.assert_called_once()
        app.open_search()
        self.assertTrue(app.editing)
        self.assertEqual(app.name.get(), "未保存的新服务商")
        self.assertEqual(len(app.config.providers), 2)

    def test_search_reuses_cards_and_invalidates_changed_hidden_provider(self):
        app = self.app
        cards = app.cards
        first = cards.rows.copy()
        with patch.object(cards, "_row", wraps=cards._row) as create:
            for query in ("服", "服务", "服务商", "备用", "没有匹配", "备用"):
                cards.query.set(query)
                self.root.update()
            self.assertEqual(cards.rows, {1: first[1]})
            create.assert_not_called()
            changed = replace(app.config.current, name="新名称")
            app.config = replace(app.config, providers=[changed, app.config.providers[1]])
            app._refresh()
            self.assertFalse(first[0].winfo_exists())
            cards.query.set("")
            self.root.update()
            self.assertIs(cards.rows[1], first[1])
            self.assertIn("新名称", [item["text"] for item in children(cards.rows[0], tk.Label)])
            create.assert_called_once()
        self.save.assert_not_called()

    def test_last_card_remains_visible_after_back_and_activation(self):
        app = self.app
        providers = [replace(app.config.current, name=f"供应商 {i}") for i in range(15)]
        app.config = replace(app.config, providers=providers)
        app._select(0)
        self.root.update()
        canvas = app.cards.canvas
        canvas.yview_moveto(1)
        self.root.update()
        self.assertGreater(canvas.yview()[0], 0)
        app.edit_provider(14)
        self.root.update()
        for action in (app.back, lambda: app.activate(14)):
            action()
            self.root.update()
            row = app.cards.rows[14]
            self.assertEqual(canvas.yview()[1], 1)
            self.assertLessEqual(row.winfo_rooty() + row.winfo_height(), canvas.winfo_rooty() + canvas.winfo_height())
        self.assertEqual(app.config.active, 14)
        self.save.assert_called_once()

    def test_editor_moves_advanced_controls_and_keeps_draft(self):
        app, root = self.app, self.root
        root.maxsize(2000, 1500)
        app.edit_provider(1)
        app.model.set("新模型")
        draft = app._provider()
        for width, height, wide in ((1030, 690, True), (720, 490, False), (1030, 690, True)):
            with self.subTest(width=width):
                root.geometry(f"{app.px(width)}x{app.px(height)}")
                root.update()
                self._settle(app.page.master)
                root.update()
                self.assertEqual(app.advanced_card.winfo_ismapped(), wide)
                self.assertEqual(app.form_title.winfo_ismapped(), wide)
                for button in (app.params_btn, app.prompt_btn, app.advanced):
                    self.assertTrue(button.winfo_ismapped())
                    self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                self.assertIn("未保存", app.draft_status["text"])
                self.assertEqual(app._provider(), draft)
        app.model.set(app.original.model)
        self.assertEqual(app.draft_status["text"], "")
        self.save.assert_not_called()

    def test_copy_actions_follow_model_and_local_address_validity(self):
        app = self.app
        app.edit_provider(0)
        app.model.set("")
        self.assertTrue(app.copy_config.instate(["disabled"]))
        self.assertTrue(app.copy_address.instate(["!disabled"]))
        app.protocol.set(PROTOCOLS["genai"])
        app.model.set("models/")
        self.assertTrue(app.copy_config.instate(["disabled"]))
        self.assertTrue(app.copy_address.instate(["disabled"]))
        self.assertIn("模型名", app.preview["text"])
        app.model.set(app.original.model)
        app.protocol.set(PROTOCOLS[app.original.protocol])
        self.assertTrue(app.copy_address.instate(["!disabled"]))
        self.assertTrue(app.copy_config.instate(["!disabled"]))

    def test_many_cards_scroll_and_filtered_delete_preserves_active(self):
        app = self.app
        providers = [replace(app.config.current, name=f"供应商 {i}") for i in range(18)]
        app.config = replace(app.config, active=8, providers=providers)
        app._select(8)
        self.root.update()
        self.assertTrue(app.cards.bar.winfo_ismapped())
        app.cards.canvas.event_generate("<MouseWheel>", delta=-120)
        self.root.update()
        self.assertGreater(app.cards.canvas.yview()[0], 0)
        app.open_search()
        app.cards.query.set("供应商 4")
        with patch("ocs_proxy.ui.messagebox.askyesno", return_value=True):
            app.delete(4)
        self.assertEqual(app.config.active, 7)
        self.assertEqual(app.config.current.name, "供应商 8")
        self.assertFalse(app.cards.rows)

    def test_wheel_cannot_change_provider_when_the_form_fits(self):
        app, root = self.app, self.root
        root.maxsize(1800, 1500)
        root.geometry("1300x1260")
        app.edit_provider(0)
        root.update()
        self._settle(app.page.master)
        self.assertEqual(app.viewport.yview(), (0, 1))
        combos = list(children(app.viewport, ttk.Combobox))
        self.assertEqual(len(combos), 3)
        before = app._provider()
        with patch("ocs_proxy.ui.messagebox.askyesno", return_value=False):
            for combo in combos:
                with self.subTest(field=combo.get()):
                    app._select(0)
                    app.model_box.configure(values=("vision", "other"))
                    combo.event_generate("<MouseWheel>", delta=-120)
                    root.update()
                    self.assertEqual(app._provider(), before)
        app.model_box.configure(values=("vision", "other"))
        app.model_box.current(1)
        self.assertEqual(app._provider().model, "other")

    def test_wheel_does_not_edit_model_or_missing_image_settings(self):
        for show in (self.app.edit_model, self.app.local_settings):
            with self.subTest(dialog=show.__name__):
                show()
                dialog = self.root.grab_current()
                try:
                    self.root.update()
                    combos = list(children(dialog, ttk.Combobox))
                    self.assertTrue(combos)
                    before = [combo.get() for combo in combos]
                    for combo in combos:
                        combo.event_generate("<MouseWheel>", delta=-120)
                    self.root.update()
                    self.assertEqual([combo.get() for combo in combos], before)
                    combos[0].current(1)
                    self.assertNotEqual(combos[0].get(), before[0])
                finally:
                    dialog.destroy()

    def test_wheel_scrolls_compact_form_without_changing_provider(self):
        app = self.app
        app.edit_provider(0)
        self.root.update()
        before = app._provider()
        self.assertLess(app.viewport.yview()[1], 1)
        combos = list(children(app.viewport, ttk.Combobox))
        self.assertEqual(len(combos), 3)
        with patch("ocs_proxy.ui.messagebox.askyesno", return_value=False) as ask:
            for combo in combos:
                app.viewport.yview_moveto(0)
                combo.event_generate("<MouseWheel>", delta=-120)
                self.root.update()
                self.assertGreater(app.viewport.yview()[0], 0)
                self.assertEqual(app._provider(), before)
        ask.assert_not_called()
        app.viewport.yview_moveto(1)
        app.back()
        app.edit_provider(1)
        self.root.update()
        self.assertEqual(app.viewport.yview()[0], 0)
        self.assertTrue(app.primary.winfo_ismapped())
        self.assertTrue(app.address_entry.winfo_ismapped())

    def test_resize_uses_latest_size_and_preserves_draft(self):
        app, root = self.app, self.root
        app.edit_provider(0)
        app.model.set("尚未保存的模型")
        draft = app._provider()
        host = app.page.master
        self.assertIsInstance(host, ResizeHost)
        # 用两个同步通知检查任务合并，实际窗口尺寸要等 Windows 消息分发后才确定。
        host.event_generate("<Configure>", width=1290, height=905)
        pending = host._job
        self.assertIsNotNone(pending)
        host.event_generate("<Configure>", width=1290, height=661)
        self.assertEqual(host._job, pending)
        for height in (905, 780, 825, 661):
            root.geometry(f"1290x{height}")
            root.update()
        self._settle(host)
        self.assertIsNone(host._job)
        self.assertEqual(app.page.winfo_width(), root.winfo_width())
        self.assertEqual(app.page.winfo_height(), root.winfo_height())
        self.assertEqual(app._provider(), draft)
        self.assertEqual(app.index, 0)
        self.assertTrue(app.primary.winfo_ismapped())
        self.save.assert_not_called()

    def test_drag_holds_layout_until_release_without_another_configure(self):
        app, root = self.app, self.root
        app.edit_provider(0)
        host = app.page.master
        self._settle(host)
        original = host._size
        app.model.set("拖动中保留草稿")
        draft = app._provider()
        with patch.object(app.page, "place", wraps=app.page.place) as place:
            # 已经入队的普通调整也不能在系统拖动循环中触发整页排版。
            host.event_generate("<Configure>", width=1280, height=820)
            with patch("ocs_proxy.ui_controls._in_size_move", return_value=True) as dragging:
                for size in ("1280x820", "1320x820", "1320x1020"):
                    root.geometry(size)
                    self._wait(45)
                    self.assertEqual(host._size, original)
                    self.assertIsNotNone(host._job)
                dragging.assert_called_with(root)
                place.assert_not_called()
                dragging.return_value = False
                self._settle(host)
            place.assert_called_once()
        self.assertEqual(host._size, (root.winfo_width(), root.winfo_height()))
        self.assertEqual((app.page.winfo_width(), app.page.winfo_height()), host._size)
        self.assertEqual(app.compact, root.winfo_height() < app.px(655))
        self.assertEqual(app._provider(), draft)
        self.save.assert_not_called()

    def test_drag_only_matches_the_native_frame_of_the_resized_window(self):
        self.app.logs()
        win = self.app.log_window
        win.attributes("-alpha", 0)
        self.root.update()
        frame = int(win.wm_frame(), 0)

        def query(thread, output):
            self.assertEqual(thread, threading.get_native_id())
            info = ctypes.cast(output, ctypes.POINTER(_GuiThreadInfo)).contents
            self.assertEqual(info.cbSize, ctypes.sizeof(_GuiThreadInfo))
            info.flags, info.hwndMoveSize = 2, frame
            return 1

        with patch("ocs_proxy.ui_controls.ctypes.windll.user32.GetGUIThreadInfo", side_effect=query):
            self.assertFalse(_in_size_move(self.root))
            self.assertTrue(_in_size_move(win))
        with patch("ocs_proxy.ui_controls.ctypes.windll.user32.GetGUIThreadInfo", return_value=0):
            self.assertFalse(_in_size_move(win))
        win.destroy()

    def test_cancel_drag_restores_original_size_without_relayout(self):
        host = self.app.page.master
        self._settle(host)
        width, height = host._size
        with patch("ocs_proxy.ui_controls._in_size_move", return_value=True) as dragging, \
                patch.object(host.content, "place", wraps=host.content.place) as place:
            self.root.geometry(f"{width + 30}x{height + 70}")
            self._wait(45)
            self.assertIsNotNone(host._job)
            self.root.geometry(f"{width}x{height}")
            self._wait(45)
            dragging.return_value = False
            self._settle(host)
            place.assert_not_called()
        self.assertEqual((host.winfo_width(), host.winfo_height()), (width, height))

    def test_compact_logs_preserve_question_space_and_full_request_details(self):
        app = self.app
        record = replace(example(), provider="长名称服务商" * 12, model="very-long-model-" * 12,
                         usage="输入 12,345 · 输出 11 · 费用 ≈ $0.01", skipped=2)
        app.reports.add(record)
        app.logs()
        win = app.log_window
        win.attributes("-alpha", 0)
        self.root.update()
        self.assertTrue(win.paths_button.winfo_ismapped())
        self.assertFalse(win.paths.winfo_ismapped())
        self.assertGreaterEqual(win.view.text.winfo_height(), app.px(110))
        self.assertTrue(win.heading["text"].endswith("…"))
        content = win.view.text.get("1.0", "end")
        for value in (record.model, record.provider, record.usage):
            self.assertIn(value, content)
        win.paths_button.invoke()
        self.root.update()
        self.assertTrue(win.folder_button.winfo_ismapped())
        self.assertTrue(win.clear_menu.winfo_ismapped())
        self.assertGreaterEqual(win.view.text.winfo_height(), app.px(70))
        win.destroy()

    def test_close_log_cancels_queued_resize(self):
        self.app.logs()
        win = self.app.log_window
        win.attributes("-alpha", 0)
        self.root.update()
        host = next(children(win, ResizeHost))
        with patch("ocs_proxy.ui_controls._in_size_move", return_value=True) as dragging:
            host.event_generate("<Configure>", width=host.winfo_width() + 4, height=host.winfo_height())
            self._wait(45)
            dragging.assert_called_with(win)
            job = host._job
            self.assertIsNotNone(job)
            win.destroy()
        self.assertNotIn(job, self.root.tk.call("after", "info"))

    def test_dialog_actions_fit_at_150_percent(self):
        for open_dialog in (self.app.local_settings, self.app.edit_model, self.app.edit_headers, self.app.edit_ocs):
            with self.subTest(dialog=open_dialog.__name__):
                open_dialog()
                win = self.root.grab_current()
                win.attributes("-alpha", 0)
                self.root.update()
                self.assertLessEqual(win.winfo_height(), 768 - self.app.px(90))
                for button in children(win, ttk.Button):
                    self.assertTrue(button.winfo_ismapped(), button["text"])
                    self.assertGreaterEqual(button.winfo_height(), button.winfo_reqheight(), button["text"])
                    self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth(), button["text"])
                win.destroy()


@unittest.skipUnless(sys.platform == "win32", "Windows 桌面布局")
class SmallScreenTests(unittest.TestCase):
    def test_settings_remain_accessible_on_small_screen_at_200_percent(self):
        self.addCleanup(gc.collect)
        self.enterContext(patch.object(tk.Misc, "winfo_screenwidth", return_value=1366))
        self.enterContext(patch.object(tk.Misc, "winfo_screenheight", return_value=768))
        root = tk.Tk()
        root.withdraw()
        root.attributes("-alpha", 0)
        self.addCleanup(root.destroy)
        root.tk.call("tk", "scaling", 192 / 72)
        app = App(root, Settings(log_directory=self.enterContext(TemporaryDirectory())))
        self.addCleanup(app.journal.close)
        self.addCleanup(app.usage.close)
        root.deiconify()
        root.update()
        app.local_settings()
        win = root.grab_current()
        win.attributes("-alpha", 0)
        root.update()
        save = next(item for item in children(win, ttk.Button) if item["text"] == "保存设置")
        self.assertTrue(save.winfo_ismapped())
        self.assertGreaterEqual(save.winfo_height(), save.winfo_reqheight())
        self.assertLessEqual(save.winfo_y() + save.winfo_height(), win.winfo_height())
        self.assertLessEqual(win.winfo_height(), 768 - app.px(90))
        win.destroy()
