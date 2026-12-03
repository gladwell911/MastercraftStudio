"""Isolated wx host for web-worker close, host termination and reopen tests."""
import json
import os
from pathlib import Path
import sys

import subprocess


def slow_worker(folder):
    import web_chat_worker

    class ReportProcess(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            (folder / "chrome").write_text(str(self.pid))

    subprocess.Popen = ReportProcess
    web_chat_worker.FIXTURE = folder / "slow.html"
    return web_chat_worker.main()


def run(folder, restart):
    import wx
    import main
    import mc_frame_native_history
    import web_chat_worker
    from test_chat_tool_settings_ui_automation import choose
    from test_local_web_chat_ui_automation import new_chat, send

    main.resolve_app_data_dir = lambda: folder
    main.resolve_notes_data_dir = lambda: folder / "notes"
    main.ChatFrame._legacy_state_paths = lambda self: [self.state_path]
    main.GlobalCtrlTapHook.start = lambda self: None
    main.GlobalCtrlTapHook.stop = lambda self: None
    mc_frame_native_history.codex_history_homes = lambda: ()
    mc_frame_native_history.kimi_runtime_path = lambda: folder / "no-kimi"
    web_chat_worker.ROOT = folder
    launch = web_chat_worker.start_windows_process

    def record_worker(*args, **kwargs):
        process = launch(*args, **kwargs)
        with (folder / "workers").open("a") as output:
            print(process.pid, file=output)
        return process

    web_chat_worker.start_windows_process = record_worker
    app = wx.App(False)
    frame = main.ChatFrame()
    frame.Show()
    report = folder / "owner.json"
    if restart:
        owner = json.loads(report.read_text())["chat"]
        assert frame._show_history_chat(owner)

        def verify():
            rows = frame.chat_store.load_turns(owner)
            (folder / "reopened.json").write_text(json.dumps([t["request_status"] for t in rows]))
            frame.Close()
        wx.CallLater(800, verify)
    else:
        choose(frame.tool_combo, "ChatGPT 网页版")
        owner = new_chat(frame)
        send(frame, "pending")
        frame._flush_chat_state_save()
        report.write_text(json.dumps({"chat": owner, "host": os.getpid()}))

        def check_close():
            if (folder / "close").exists():
                frame.Close()
            else:
                wx.CallLater(40, check_close)
        wx.CallLater(40, check_close)
    app.MainLoop()


if __name__ == "__main__":
    if sys.argv[1:] == ["--local-web-chat"]:
        raise SystemExit(slow_worker(Path(__file__).parent))
    run(Path(sys.argv[1]), sys.argv[2] == "restart")
