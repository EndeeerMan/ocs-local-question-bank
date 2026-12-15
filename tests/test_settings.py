import gc
import json
import socket
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ocs_proxy.settings import BASES, PROTOCOLS, Provider, Settings, load, save


class EndpointTests(unittest.TestCase):
    def test_ocs_policy_defaults_and_validation(self):
        config = Settings()
        self.assertFalse(config.merge_ocs)
        self.assertEqual(config.missing_images, "continue")
        for value in ("all", "any", "continue"):
            Settings(missing_images=value, merge_ocs=True).validate()
        for values in ({"merge_ocs": 1}, {"merge_ocs": "false"}, {"missing_images": []},
                       {"missing_images": "ignore"}, {"missing_images": None}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                Settings(**values).validate()

    def test_retry_bounds(self):
        for invalid in (True, 1.5, "1", None, -1, 6):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "重试"):
                Settings(ocs_retries=invalid).validate()

    @unittest.skipUnless(sys.platform == "win32", "使用 Windows DPAPI 模拟升级旧配置")
    def test_prompt_upgrade_only_for_exact_previous_default(self):
        from ocs_proxy.questions import DEFAULT_PROMPT, LAYOUT_PROMPT, PREVIOUS_PROMPT
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.dpapi"
            custom = LAYOUT_PROMPT + "\n我的自定义要求"
            save(Settings([Provider(name="默认", key="dummy", ocs_prompt=PREVIOUS_PROMPT),
                           Provider(name="图文", key="dummy", ocs_prompt=LAYOUT_PROMPT),
                           Provider(name="无提示词", key="dummy", ocs_prompt=""),
                           Provider(name="自定义", key="dummy", ocs_prompt=custom)]), path)
            original = path.read_bytes()
            result = load(path)
            self.assertEqual([p.ocs_prompt for p in result.providers],
                             [DEFAULT_PROMPT, DEFAULT_PROMPT, "", custom])
            self.assertIn("细小符号", DEFAULT_PROMPT)
            self.assertEqual(path.read_bytes(), original)

    @unittest.skipUnless(sys.platform == "win32", "使用 Windows DPAPI 模拟升级旧配置")
    def test_existing_profile_keeps_its_custom_json(self):
        from ocs_proxy.settings import _protect
        from ocs_proxy.questions import make_request
        legacy = {"providers": [{"name": "旧配置", "model": "sample", "key": "test-only",
                                 "ocs_bodies": {"chat": {"temperature": 0.15}}}]}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.dpapi"
            path.write_bytes(_protect(json.dumps(legacy).encode()))
            result = load(path)
            self.assertEqual(result.current.model_params, {})
            body, *_ = make_request(result.current, "chat", {"messages": [{"role": "user", "content": "Q"}]})
            self.assertEqual(body["temperature"], 0.15)
            save(result, path)
            self.assertEqual(load(path), result)

    def test_base_versions_exact_and_full(self):
        for protocol, suffix in [("chat", "v1/chat/completions"), ("responses", "v1/responses"),
                                 ("anthropic", "v1/messages"), ("genai", "v1beta/models/foo:generateContent")]:
            base = "https://example.test/prefix/"
            p = Provider(url=base, protocol=protocol, key="dummy")
            for value in (base, base + suffix.split("/")[0], base + suffix):
                with self.subTest(protocol=protocol, value=value):
                    self.assertEqual(replace(p, url=value).endpoint("foo"), base + suffix)
            p = replace(p, url=base + "{model}/run?api-version=2025", exact=True)
            self.assertEqual(p.endpoint("a/b"), base + "a%2Fb/run?api-version=2025")

    def test_genai_switches_action_and_sse_without_rewriting_gateway_query(self):
        base = "https://example.test/v1beta/models/"
        for exact, slash in ((False, ""), (True, "/")):
            with self.subTest(exact=exact):
                url = base + "{model}:streamGenerateContent" + slash + "?region=a%20b&alt=sse&flag=&x=a+b&%61lt=ss%65"
                p = Provider(url=url, protocol="genai", exact=exact)
                rest = slash + "?region=a%20b&flag=&x=a+b"
                self.assertEqual(p.endpoint("models/demo"), base + "demo:generateContent" + rest)
                self.assertEqual(p.endpoint("models/demo", True), base + "demo:streamGenerateContent" + rest + "&alt=sse")
        url = base + "fixed:generateContent?alt=json&tag=1&tag=2"
        self.assertEqual(replace(p, url=url).endpoint("other"), url)
        self.assertEqual(replace(p, url=url).endpoint("other", True),
                         base + "fixed:streamGenerateContent?tag=1&tag=2&alt=sse")

    def test_validation(self):
        p = Provider(key="dummy", url="https://example.test")
        for url in ("bad url", "ftp://a", "https://user:pw@example.test", "https://a:99999",
                    "https://a/?key=test", "https://example.test/a\r\nb"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                replace(p, url=url).validate()
        for opts in ({"headers": {"Host": "other"}}, {"headers": {"A": "a\nb"}},
                     {"headers": ["a"]}, {"key": "fake\n"}, {"auth": "invalid"}):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                replace(p, **opts).validate()
        for config in (Settings([p, p]), Settings([p], token="dummy"), Settings([p], port=0),
                       Settings([replace(p, url="http://127.0.0.1:8000")])):
            with self.assertRaises(ValueError):
                config.validate()

    @unittest.skipUnless(sys.platform == "win32", "使用当前 Windows 用户的 DPAPI")
    def test_encrypted_config_and_failed_write(self):
        p = Provider(key="test-upstream-key", headers={"X-Test": "private-value"})
        config = Settings([p], token="private-token")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.dpapi"
            save(config, path)
            data = path.read_bytes()
            for secret in (b"test-upstream-key", b"private-value", b"private-token"):
                self.assertNotIn(secret, data)
            self.assertEqual(load(path), config)
            with patch("ocs_proxy.settings.os.replace", side_effect=OSError("locked")), self.assertRaises(OSError):
                save(replace(config, token="new"), path)
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(list(path.parent.iterdir()), [path])


@unittest.skipUnless(sys.platform == "win32", "仅测试 Windows 桌面应用")
class DesktopTests(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        # 下一批测试会启动 HTTP 工作线程，先在主线程回收窗口和图片。
        gc.collect()

    def setUp(self):
        import tkinter as tk
        from ocs_proxy.ui import App

        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        self.dialog = self.enterContext(patch("ocs_proxy.ui.messagebox.showerror"))
        self.enterContext(patch("ocs_proxy.ui.messagebox.askyesno", return_value=True))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "test.dpapi"
        self.enterContext(patch("ocs_proxy.ui.save", side_effect=lambda c: save(c, self.path)))
        with socket.socket() as temp:
            temp.bind(("127.0.0.1", 0))
            port = temp.getsockname()[1]
        self.app = App(root, Settings(port=port, token="local-only", log_directory=folder))
        self.addCleanup(self.app.journal.close)
        self.addCleanup(self.app.usage.close)
        self.addCleanup(self.app.proxy.stop)

    def test_legacy_invalid_model_is_editable_but_cannot_be_copied_or_tested(self):
        app = self.app
        for protocol, model in (("genai", "models/"), ("genai", ".."), ("chat", "ocs-local")):
            with self.subTest(protocol=protocol, model=model):
                legacy = Provider(protocol=protocol, key="private-key", model=model,
                                  exact=True, url="https://example.test/gateway")
                save(replace(app.config, providers=[legacy]), self.path)
                app.config = load(self.path)
                app._select(0)
                self.assertTrue(app.ocs_active)
                self.dialog.reset_mock()
                with patch.object(app, "copy") as copied, patch("ocs_proxy.ui.messagebox.askokcancel",
                                                                return_value=False) as confirm:
                    app.copy_ocs()
                    app.test()
                    copied.assert_not_called()
                    confirm.assert_not_called()
                self.assertEqual(self.dialog.call_count, 2)
                for call in self.dialog.call_args_list:
                    self.assertIn("模型名", call.args[1])
                    self.assertNotIn(legacy.key, call.args[1])
                app.model.set("valid-model")
                app.commit(False)
                self.assertEqual(load(self.path).current.model, "valid-model")

    def test_reserved_model_cannot_be_saved_but_empty_is_allowed(self):
        app = self.app
        app.key.set("test-key")
        app.model.set("ocs-local")
        app.commit(False)
        self.dialog.assert_called_once()
        self.assertFalse(self.path.exists())
        app.model.set("")
        app.commit(False)
        self.assertEqual(load(self.path).current.model, "")

    def test_local_retry_setting_persists_and_updates_running_server(self):
        from tkinter import ttk
        app = self.app
        app.key.set("fake")
        app.model.set("demo")
        app.commit(True)
        server = app.proxy.server
        app.local_settings()
        win = app.root.grab_current()
        widgets = win.winfo_children()
        index = next(
            i for i, w in enumerate(widgets) if w.winfo_class() == "Label" and "重试次数" in w.cget("text"))
        entry = next(w for w in widgets[index + 1].winfo_children() if isinstance(w, ttk.Entry))
        apply = next(w for w in widgets if isinstance(w, ttk.Button) and w["text"] == "保存设置")
        self.assertEqual(entry.get(), "2")
        entry.delete(0, "end")
        entry.insert(0, "6")
        apply.invoke()
        self.dialog.assert_called_once()
        self.assertEqual(load(self.path).ocs_retries, 2)
        entry.delete(0, "end")
        entry.insert(0, "4")
        policy = next(w for w in widgets if isinstance(w, ttk.Combobox))
        self.assertEqual(policy.current(), 0)
        policy.current(2)
        next(w for w in widgets if isinstance(w, ttk.Checkbutton) and "合并" in w["text"]).invoke()
        apply.invoke()
        self.assertEqual(load(self.path).ocs_retries, 4)
        self.assertEqual(load(self.path).missing_images, "any")
        self.assertTrue(server.config.merge_ocs)
        self.assertEqual(load(self.path), server.config)
        self.assertIs(server, app.proxy.server)
        self.assertEqual(server.config.ocs_retries, 4)

    def test_save_switch_and_delete(self):
        app = self.app
        app.key.set("first-secret")
        app.model.set("first-model")
        app.commit(True)
        server = app.proxy.server
        self.assertIsNotNone(server)
        self.assertEqual(load(self.path), app.config)
        app.new()
        app.name.set("备用")
        app.protocol.set(PROTOCOLS["genai"])
        app._protocol_changed(None)
        self.assertTrue(app.address.get().endswith("/models/MODEL:generateContent"))
        self.assertFalse(app.ocs_active)
        self.assertEqual(app.url.get(), BASES["genai"])
        app.key.set("second-secret")
        app.model.set("second-model")
        app.commit(False)
        self.assertEqual(app.config.active, 0)
        app.activate(1)
        self.assertIs(server, app.proxy.server)
        self.assertEqual(load(self.path).current.model, "second-model")
        with patch.object(app, "copy") as copied:
            app.copy_ocs()
            template = copied.call_args.args[0]
            self.assertNotIn("first-secret", template)
            self.assertNotIn("second-secret", template)
            wrapper = json.loads(template)[0]
            self.assertEqual(wrapper["headers"]["x-goog-api-key"], "local-only")
            self.assertEqual(wrapper["url"], app.address.get())
            self.assertIn("contents", wrapper["data"])
            app.copy_native()
            self.assertTrue(copied.call_args.args[0].endswith("/models/second-model:generateContent"))
        app.toggle()
        self.assertIsNone(app.proxy.server)
        app.toggle()
        self.assertIsNotNone(app.proxy.server)
        app.delete(1)
        self.assertIsNone(app.proxy.server)
        app.delete(0)
        self.assertFalse(load(self.path).providers)
        self.dialog.assert_not_called()

    def test_failed_delete_preserves_running_provider(self):
        app = self.app
        app.key.set("first-secret")
        app.commit(True)
        app.new()
        app.name.set("备用服务商")
        app.key.set("second-secret")
        app.commit(False)
        original, server = app.config, app.proxy.server
        self.assertIsNotNone(server)
        with patch("ocs_proxy.ui.save", side_effect=OSError("locked")):
            app.delete(original.active)
        self.dialog.assert_called_once()
        self.assertIs(app.proxy.server, server)
        self.assertIs(server.config, original)
        self.assertIs(app.config, original)
        self.assertEqual(load(self.path), original)
        app.delete(original.active)
        self.assertIsNone(app.proxy.server)
        self.assertEqual(load(self.path).current.name, "备用服务商")

    def test_protocol_preview_and_ocs_editor(self):
        import tkinter as tk
        from tkinter import ttk

        app = self.app
        app.model.set("example")
        for proto, path in (("responses", "/v1/responses"), ("chat", "/v1/chat/completions"),
                            ("anthropic", "/v1/messages"), ("genai", "/v1beta/models/example:generateContent")):
            app.protocol.set(PROTOCOLS[proto])
            app._protocol_changed(None)
            self.assertEqual(app.address.get(), f"http://127.0.0.1:{app.config.port}{path}")
        app.key.set("test-only")
        app.edit_ocs()
        win = app.root.grab_current()
        controls = [item for panel in win.winfo_children() for item in panel.winfo_children()]
        prompt, body = [c for c in controls if isinstance(c, tk.Text)]
        buttons = {c["text"]: c for c in controls if isinstance(c, ttk.Button)}
        buttons["填入完整模板"].invoke()
        self.assertIn("{{content}}", body.get("1.0", "end"))
        prompt.delete("1.0", "end")
        prompt.insert("1.0", "请阅读 {{title}}")
        buttons["预览图文请求"].invoke()
        sample = app.root.grab_current()
        preview = next(c for c in sample.winfo_children() if isinstance(c, tk.Text))
        self.assertIn("inlineData", preview.get("1.0", "end"))
        self.assertNotIn("test-only", preview.get("1.0", "end"))
        choices = {c["text"]: c for row in sample.winfo_children() for c in row.winfo_children()
                   if isinstance(c, ttk.Radiobutton)}
        for kind, fragment in (("单选", "选项 D [图片5]"), ("多选", "选项 B [图片2]"),
                               ("填空", "〔第2空〕"), ("简答", "【简答题】")):
            choices[kind].invoke()
            self.assertIn(fragment, preview.get("1.0", "end"))
        sample.destroy()
        buttons["应用到表单"].invoke()
        app.commit(False)
        saved = load(self.path).current
        self.assertEqual(saved.ocs_prompt, "请阅读 {{title}}")
        self.assertIn("contents", saved.ocs_bodies["genai"])
        self.dialog.assert_not_called()

    def test_busy_port_preserves_running_server(self):
        app = self.app
        app.key.set("placeholder")
        app.commit(True)
        before = app.proxy.server
        self.assertIsNotNone(before)
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            self.assertFalse(app._save(replace(app.config, port=busy.getsockname()[1])))
        self.dialog.assert_called_once()
        self.assertIs(app.proxy.server, before)
        self.assertEqual(app.config, load(self.path))
        self.assertEqual(before.server_port, app.config.port)

    def test_failed_save_never_activates_the_draft_or_restarts_the_listener(self):
        app = self.app
        app.key.set("first-secret")
        app.model.set("original")
        app.commit(True)
        original, listener = app.config, app.proxy.server
        with socket.socket() as temp:
            temp.bind(("127.0.0.1", 0))
            other = temp.getsockname()[1]
        observed = []

        def fail(_):
            observed.append((app.proxy.server, app.proxy.server.config.current.model))
            raise OSError("locked")

        for port in (original.port, other):
            with self.subTest(port=port), patch("ocs_proxy.ui.save", side_effect=fail):
                draft = replace(original, port=port, providers=[replace(original.current, model="unsaved")])
                self.assertFalse(app._save(draft))
                self.assertEqual(observed[-1], (listener, "original"))
                self.assertIs(app.proxy.server, listener)
                self.assertIs(listener.config, original)
                self.assertIs(app.config, original)
                self.assertEqual(load(self.path), original)
        # 保存失败也必须释放新端口，下次可以直接重试。
        self.assertTrue(app._save(replace(original, port=other)))
        self.assertEqual(app.proxy.server.server_port, other)
        self.assertEqual(load(self.path), app.proxy.server.config)

    def test_failed_first_save_keeps_service_stopped_and_port_available(self):
        app = self.app
        app.key.set("sample")
        observed = []

        def fail(_):
            observed.append(app.proxy.server)
            raise OSError("locked")

        with patch("ocs_proxy.ui.save", side_effect=fail):
            app.commit(True)
        self.assertEqual(observed, [None])
        self.assertIsNone(app.proxy.server)
        self.assertFalse(self.path.exists())
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", app.config.port))

    def test_model_panel_preview_save_switch_reset(self):
        import tkinter as tk
        from tkinter import ttk
        app = self.app
        app.key.set("dummy")
        app.model.set("vision-test")

        def panel():
            app.params_btn.invoke()
            dialog = app.root.grab_current()
            panels = dialog.winfo_children()
            items = [item for group in panels for item in group.winfo_children()]
            buttons = {c["text"]: c for c in items if isinstance(c, ttk.Button)}
            entries = [c for item in items for c in item.winfo_children() if isinstance(c, ttk.Entry)]
            return buttons, entries

        buttons, entries = panel()
        entries[0].insert(0, "880")
        buttons["预览图文请求"].invoke()
        sample = app.root.grab_current()
        text = next(c for c in sample.winfo_children() if isinstance(c, tk.Text))
        self.assertEqual(json.loads(text.get("1.0", "end"))["max_completion_tokens"], 880)
        sample.destroy()
        buttons["应用到表单"].invoke()
        app.commit(False)
        self.assertEqual(load(self.path).current.model_params["chat"]["max_tokens"], 880)
        app.protocol.set(PROTOCOLS["genai"])
        buttons, entries = panel()
        self.assertEqual(entries[0].get(), "")
        entries[0].insert(0, "950")
        buttons["应用到表单"].invoke()
        app.protocol.set(PROTOCOLS["chat"])
        buttons, entries = panel()
        self.assertEqual(entries[0].get(), "880")
        buttons["恢复默认"].invoke()
        buttons["应用到表单"].invoke()
        app.commit(False)
        self.assertEqual(load(self.path).current.model_params, {"genai": {"max_tokens": 950}})
        self.dialog.assert_not_called()

    def test_failed_worker_start_restores_controls_and_exit_count(self):
        app = self.app
        app.key.set("fake")
        app.model.set("demo")
        with patch("ocs_proxy.ui.messagebox.askokcancel", return_value=True), \
                patch("ocs_proxy.ui.threading.Thread.start", side_effect=RuntimeError("no threads")):
            for button, action, text in ((app.test_btn, app.test, "测试连接"),
                                         (app.fetch_btn, app.fetch_models, "获取列表")):
                with self.subTest(text=text):
                    self.dialog.reset_mock()
                    action()
                    self.dialog.assert_called_once()
                    self.assertFalse(button.instate(["disabled"]))
                    self.assertEqual(button["text"], text)
                    self.assertEqual(app.proxy.activity.pause(), 0)
                    app.proxy.activity.resume()

    def test_connection_result_redacts_the_tested_provider_even_if_inactive(self):
        app = self.app
        other = Provider(name="备用 test-key-123", key="test-key-123", model="demo")
        app.config = replace(app.config, providers=[Provider(key="different-key"), other])
        app._select(0)
        with patch("ocs_proxy.ui.messagebox.askokcancel", return_value=True), \
                patch("ocs_proxy.ui.check_provider"):
            app.test(1)
            event = app.events.get(timeout=3)
        self.assertIn("备用", event[0])
        self.assertNotIn(other.key, event[0])
        app.events.put(event)
        app._drain_events()
        self.assertNotIn(other.key, app.history[-1])

    def test_model_list_ignores_old_provider_results(self):
        app = self.app
        app.key.set("test-only")
        app.model.set("keep-me")
        with patch("ocs_proxy.ui.list_models", return_value=["alpha", "beta"]):
            app.fetch_models()
            stale = app.events.get(timeout=3)
            app.url.set("https://another.example")
            stale()
            self.assertEqual(app.catalog, [])
            app.fetch_models()
            app.events.get(timeout=3)()
        self.assertEqual(app.catalog, ["alpha", "beta"])
        self.assertEqual(app.model.get(), "keep-me")
        app.key.set("changed")
        self.assertEqual(app.catalog, [])
