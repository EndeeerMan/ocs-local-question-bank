"""OCS本地题库的 Windows 启动入口。"""
import ctypes
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

from ocs_proxy import APP_ICON, PROTOCOLS
from ocs_proxy.settings import SETTINGS, Provider, Settings, load
from ocs_proxy.ui import App


def main():
    if sys.platform == "win32":
        ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    root.withdraw()
    if APP_ICON.is_file():
        root.iconbitmap(default=str(APP_ICON))
    # 打包后也能在不读取个人配置、不显示窗口和不联网的情况下验证 Tk 资源。
    if sys.argv[1:] == ["--self-test"]:
        app = App(root, Settings())
        for protocol in PROTOCOLS.values():
            app.protocol.set(protocol)
            app.edit_model()
            root.update_idletasks()
            root.grab_current().destroy()
            app._sample_request(app._provider())
        from ocs_proxy.report import QuestionTrace, render_html
        from ocs_proxy.ui_controls import app_icon
        from ocs_proxy.ui_report import Image
        if not APP_ICON.is_file() or (Image is not None and not app_icon(root, 16)):
            root.destroy()
            return 6
        if Image is not None:
            from io import BytesIO
            from ocs_proxy.content import improve_small_image
            test_pic = Image.new("RGB", (160, 40), "white")
            test_pic.paste("black", (8, 15, 134, 17))
            buffer = BytesIO()
            test_pic.save(buffer, "PNG")
            enhanced = improve_small_image(buffer.getvalue())
            if not enhanced or Image.open(BytesIO(enhanced)).size != (480, 120):
                root.destroy()
                return 4
        p = Provider(protocol="responses", model="demo")
        trace = QuestionTrace("2026-01-01 10:00:00", {}, payload=app._sample_request(p))
        pixels = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        for part in trace.payload["input"][0]["content"]:
            if part["type"] == "input_image":
                part["image_url"] = "data:image/png;base64," + pixels
        trace.raw_reply = trace.result = {"output_text": "B"}
        report = trace.finish(Settings([p]), "responses", 200, 0.1, "", 0)
        app.reports.add(report)
        app.logs()
        app.log_window.withdraw()
        root.update_idletasks()
        slots = app.log_window.view._slots
        if (len(slots) != 5 or not all(slot.photo for _, slot in slots)
                or render_html(report).count("<img ") != 5 or report.ocs_answer != "B"
                or (getattr(sys, "frozen", False) and Image is None)):
            root.destroy()
            return 1
        from tempfile import TemporaryDirectory
        import time
        from ocs_proxy.usage import Usage
        from zipfile import ZipFile
        with TemporaryDirectory() as folder:
            app.usage.configure(Path(folder))
            sample = Usage(time.time() - 1, "示例", "demo", "OCS", 200, 0.1, 100, 10, 50, 110, 0.001)
            app.usage.record(sample)
            app.show_usage()
            panel = app.stats_window
            panel.withdraw()
            summary = panel.pending.result(timeout=10) if panel.pending else panel.summary
            if not summary or summary.rows != [sample] or summary.total.values != (0.001, 1, 110, 0.5):
                return 5
            panel.destroy()
            app.usage.close()
            app.journal.configure(Settings(log_directory=folder))
            if not app.journal.save(folder).result(timeout=15):
                return 2
            app.journal.clear_memory()
            win = app.log_window
            win.scope.current(1)
            win._switch()
            deadline = time.monotonic() + 10
            while win.history_busy and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            with ZipFile(next(Path(folder).glob("*.zip"))) as bundle:
                if (win._report(win.current) != report or len(win.view._slots) != 5
                        or not {"ocs-history.sqlite3", "index.html", "runtime.log",
                                "reports/000001.html"}.issubset(bundle.namelist())):
                    return 3
        app.journal.close()
        root.destroy()
        return 0
    try:
        config = load()
    except (OSError, TypeError, ValueError, KeyError):
        messagebox.showerror("无法读取配置", f"请确认当前 Windows 账户可读取此配置。\n{SETTINGS}\n"
                             "已保留原文件。若需从头配置，请先将它移至其他位置。", parent=root)
        root.destroy()
        return 1
    app = App(root, config)
    root.deiconify()
    app.pricing.start()
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
