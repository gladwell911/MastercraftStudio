"""Desktop adapter for the bundled, account-free local Chrome fixture."""
import base64
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

from codex_windows_process import start_windows_process

from browser_open import find_chrome

ROOT = Path(__file__).resolve().parent
FIXTURE = ROOT / "tests" / "fixtures" / "local_web_chat.html"
MODELS = (("basic", "本机测试 · 基础"), ("thinking", "本机测试 · 推理"))
EFFORTS = (("low", "低"), ("high", "高"))


DRIVER = """<script nonce="mc-fixture">
field("model").value = request.settings.model;
field("effort").value = request.settings.effort;
field("apply").click();
field("question").value = request.question;
field("send").click();
</script>"""


def unavailable_reason():
    if os.environ.get("MC_LOCAL_WEB_CHAT_TEST") != "1":
        return "ChatGPT 网页自动服务未就绪，尚未配置获准的页面适配器。"
    if not FIXTURE.is_file():
        return "本机网页测试未就绪，缺少随源码提供的测试页面。"
    try:
        find_chrome()
    except (OSError, RuntimeError):
        return "本机网页测试未就绪，未找到已安装的 Google Chrome。"
    return ""


def enabled():
    return not unavailable_reason()


def status():
    return unavailable_reason() or "当前为本机 Chrome 测试页，真实 ChatGPT 网页自动服务未就绪。"


def catalog():
    if reason := unavailable_reason():
        return {"models": [("", reason)]}
    return {"models": MODELS, "model_options": {
        model: {"efforts": EFFORTS, "speeds": []} for model, _ in MODELS}}


def supported(settings):
    return settings.get("model") in dict(MODELS) and settings.get("effort") in dict(EFFORTS)


class DesktopWebWorker:
    def __init__(self):
        command = ([str(Path(sys.executable).with_name("mc_worker.exe"))] if getattr(sys, "frozen", False)
                   else [sys.executable, str(ROOT / "worker_launcher.py")])
        if not Path(command[-1]).is_file():
            raise FileNotFoundError(command[-1])
        self.process = start_windows_process([*command, "--local-web-chat"], env=os.environ.copy(),
                                             creationflags=subprocess.CREATE_NO_WINDOW)
        self._close_lock = threading.Lock()
        self._closed = False
        self._timeout = threading.Timer(55, self.close)
        self._timeout.daemon = True
        try:
            self._timeout.start()
        except (OSError, RuntimeError):
            self.close()
            raise

    def wait_ready(self):
        return self.process.stdout.readline() == "ready\n"

    def submit(self, receipt, question, settings):
        request = {"receipt": receipt, "question": question, "settings": settings}
        self.process.send(json.dumps(request) + "\n")
        return json.loads(self.process.stdout.readline())

    def close(self):
        with self._close_lock:
            if not self._closed:
                self._timeout.cancel()
                self._closed = True
                self.process.shutdown((None, None))


class DesktopWebReadWorker:
    """Managed Windows Job-Object worker for read-only ChatGPT web answer readback."""

    def __init__(self, *, timeout=60):
        command = ([str(Path(sys.executable).with_name("mc_worker.exe"))] if getattr(sys, "frozen", False)
                   else [sys.executable, str(ROOT / "worker_launcher.py")])
        if not Path(command[-1]).is_file():
            raise FileNotFoundError(command[-1])
        self.process = start_windows_process([*command, "--read-chatgpt-web"], env=os.environ.copy(),
                                             creationflags=subprocess.CREATE_NO_WINDOW)
        self._close_lock = threading.Lock()
        self._closed = False
        grace_timeout = max(float(timeout or 60) + 15.0, 30.0)
        self._timeout = threading.Timer(grace_timeout, self.close)
        self._timeout.daemon = True
        try:
            self._timeout.start()
        except (OSError, RuntimeError):
            self.close()
            raise

    def wait_ready(self):
        return self.process.stdout.readline() == "ready\n"

    def read(self, request):
        self.process.send(json.dumps(request, ensure_ascii=True) + "\n")
        line = self.process.stdout.readline()
        if not line:
            raise EOFError("ChatGPT 网页读取进程已提前退出。")
        return json.loads(line)

    def close(self):
        with self._close_lock:
            if not self._closed:
                self._timeout.cancel()
                self._closed = True
                self.process.shutdown((None, None))


class PageOutput(HTMLParser):
    def __init__(self):
        super().__init__()
        self.output = None
        self.reading = False

    def handle_starttag(self, tag, attrs):
        self.reading = tag == "output" and dict(attrs).get("id") == "completed"

    def handle_data(self, data):
        if self.reading:
            self.output = json.loads(data)

    def handle_endtag(self, tag):
        self.reading = False


def main():
    if not enabled():
        return 2
    print("ready", flush=True)
    request = json.loads(sys.stdin.readline())
    if not supported(request["settings"]):
        return 2
    # Keep the question out of Chrome's process command line. The page reads
    # opaque base64 input, and creates text nodes for all question/answer data.
    encoded = base64.b64encode(json.dumps(request, ensure_ascii=True).encode()).decode("ascii")
    with tempfile.TemporaryDirectory(prefix="mc-web-test-", ignore_cleanup_errors=True) as directory:
        root = Path(directory)
        page = root / "test.html"
        fixture = FIXTURE.read_text(encoding="utf-8")
        page.write_text(fixture.replace("__MC_REQUEST__", encoded).replace("<!-- MC_DRIVER -->", DRIVER),
                        encoding="utf-8")
        result = subprocess.run([
            str(find_chrome()), "--headless=new", "--disable-extensions", "--disable-background-networking",
            "--disable-sync", "--no-first-run", "--no-default-browser-check",
            "--host-resolver-rules=MAP * ~NOTFOUND", f"--user-data-dir={root / 'profile'}",
            "--dump-dom", page.as_uri(),
        ], capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=40,
           creationflags=subprocess.CREATE_NO_WINDOW)
        page_output = PageOutput()
        page_output.feed(result.stdout)
        if not isinstance(page_output.output, dict):
            raise ValueError("本机测试页未返回已确认的回答。")
        print(json.dumps(page_output.output))
    return 0
