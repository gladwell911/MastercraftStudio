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
import time

import chatgpt_web_reader
from codex_windows_process import start_windows_process

from browser_open import find_chrome

ROOT = Path(__file__).resolve().parent
FIXTURE = ROOT / "tests" / "fixtures" / "local_web_chat.html"
MODELS = (("basic", "本机测试 · 基础"), ("thinking", "本机测试 · 推理"))
EFFORTS = (("low", "低"), ("high", "高"))
CDP_MODELS = (("web_default", "ChatGPT 网页默认"),)
CDP_EFFORTS = (("default", "网页默认"),)

_PROBE_LOCK = threading.Lock()
_PROBE_CACHE = None
_PROBE_TTL_SECONDS = 1.5
_PROBE_INFLIGHT = {}  # env_key -> list[callable]


DRIVER = """<script nonce="mc-fixture">
field("model").value = request.settings.model;
field("effort").value = request.settings.effort;
field("apply").click();
field("question").value = request.question;
field("send").click();
</script>"""


def invalidate_probe_cache():
    global _PROBE_CACHE
    with _PROBE_LOCK:
        _PROBE_CACHE = None


def _probe_env_key():
    return (
        os.environ.get("MC_LOCAL_WEB_CHAT_TEST") or "",
        (os.environ.get("MC_CHATGPT_CDP_URL") or "").strip(),
        (os.environ.get("MC_CHATGPT_ALLOWED_ORIGINS") or "").strip(),
        str(getattr(chatgpt_web_reader, "DEFAULT_CDP_URL", "") or "").strip(),
        os.environ.get("MC_CHATGPT_DISABLE_DEFAULT_PROBE") or "",
    )


def _state_from_cdp_probe(probe, *, env_key, stale=False):
    if probe.get("ready"):
        return {
            "mode": "cdp",
            "reason": "",
            "cdp_url": str(probe.get("cdp_url") or ""),
            "probe": dict(probe),
            "stale": bool(stale),
            "env_key": env_key,
        }
    if probe.get("explicit"):
        if probe.get("reason") == "invalid_cdp_config":
            reason = f"ChatGPT 网页自动服务未就绪：{probe.get('message') or 'CDP 配置无效。'}"
        else:
            reason = f"ChatGPT 网页自动服务未就绪，无法连接已配置的本机 Chrome 调试端口（{probe.get('cdp_url') or ''}）。"
    else:
        reason = "ChatGPT 网页自动服务未就绪，尚未配置获准的页面适配器。"
    return {
        "mode": "",
        "reason": reason,
        "cdp_url": str(probe.get("cdp_url") or ""),
        "probe": dict(probe),
        "stale": bool(stale),
        "env_key": env_key,
    }


def _probe_cdp(force_refresh=False, *, timeout=0.25):
    global _PROBE_CACHE
    env_key = _probe_env_key()
    now = time.monotonic()
    if not force_refresh:
        with _PROBE_LOCK:
            cached = _PROBE_CACHE
            if cached is not None and cached[0] == env_key and cached[1] > now:
                return dict(cached[2])
    result = chatgpt_web_reader.probe_cdp_chatgpt_ready(timeout=timeout)
    with _PROBE_LOCK:
        _PROBE_CACHE = (env_key, time.monotonic() + _PROBE_TTL_SECONDS, dict(result))
    return result


def resolve_state(*, force_refresh=False, allow_network=None, timeout=0.25):
    """Return a single atomic snapshot of (mode, reason, cdp_url) without TOCTOU or local_fixture leakage.

    When allow_network is False (or omitted with force_refresh=False), this function performs
    ZERO synchronous network I/O and is safe to call on the wx main thread.
    """
    env_key = _probe_env_key()
    if os.environ.get("MC_LOCAL_WEB_CHAT_TEST") == "1":
        if not FIXTURE.is_file():
            return {
                "mode": "",
                "reason": "本机网页测试未就绪，缺少随源码提供的测试页面。",
                "cdp_url": "",
                "probe": None,
                "stale": False,
                "env_key": env_key,
            }
        try:
            find_chrome()
        except (OSError, RuntimeError):
            return {
                "mode": "",
                "reason": "本机网页测试未就绪，未找到已安装的 Google Chrome。",
                "cdp_url": "",
                "probe": None,
                "stale": False,
                "env_key": env_key,
            }
        return {
            "mode": "local_fixture",
            "reason": "",
            "cdp_url": "",
            "probe": None,
            "stale": False,
            "env_key": env_key,
        }

    net_allowed = bool(force_refresh) if allow_network is None else bool(allow_network)
    if net_allowed:
        probe = _probe_cdp(force_refresh=force_refresh, timeout=timeout)
        return _state_from_cdp_probe(probe, env_key=env_key, stale=False)

    # Pure non-blocking cached/local evaluation (safe for wx main thread).
    now = time.monotonic()
    with _PROBE_LOCK:
        cached = _PROBE_CACHE
    if cached is not None and cached[0] == env_key:
        stale = cached[1] <= now
        return _state_from_cdp_probe(dict(cached[2]), env_key=env_key, stale=stale)

    # Cache cold: validate explicit MC_CHATGPT_CDP_URL purely locally (zero network I/O).
    env_cdp = (os.environ.get("MC_CHATGPT_CDP_URL") or "").strip()
    if env_cdp:
        try:
            cdp_base, _host, _port = chatgpt_web_reader.validate_cdp_url(None)
            chatgpt_web_reader.resolve_allowed_origins(None)
        except ValueError as exc:
            return {
                "mode": "",
                "reason": f"ChatGPT 网页自动服务未就绪：{exc}",
                "cdp_url": env_cdp,
                "probe": {
                    "ready": False,
                    "reason": "invalid_cdp_config",
                    "message": str(exc),
                    "cdp_url": env_cdp,
                    "explicit": True,
                },
                "stale": False,
                "env_key": env_key,
            }
        return {
            "mode": "cdp",
            "reason": "",
            "cdp_url": cdp_base,
            "probe": None,
            "stale": True,
            "env_key": env_key,
        }

    # No explicit CDP URL and no cached probe yet.
    default_disabled = os.environ.get("MC_CHATGPT_DISABLE_DEFAULT_PROBE") == "1"
    return {
        "mode": "",
        "reason": "ChatGPT 网页自动服务未就绪，尚未配置获准的页面适配器。",
        "cdp_url": "",
        "probe": None,
        "stale": not default_disabled,
        "env_key": env_key,
    }


def refresh_probe_async(callback=None, *, force_refresh=False):
    """Refresh CDP readiness off the main thread and invoke callback(state) when complete."""
    if os.environ.get("MC_LOCAL_WEB_CHAT_TEST") == "1":
        state = resolve_state(allow_network=False)
        if callable(callback):
            callback(state)
        return False
    env_key = _probe_env_key()
    if not (os.environ.get("MC_CHATGPT_CDP_URL") or "").strip() and os.environ.get("MC_CHATGPT_DISABLE_DEFAULT_PROBE") == "1":
        state = resolve_state(allow_network=False)
        if callable(callback):
            callback(state)
        return False

    now = time.monotonic()
    with _PROBE_LOCK:
        if not force_refresh and _PROBE_CACHE is not None and _PROBE_CACHE[0] == env_key and _PROBE_CACHE[1] > now:
            state = _state_from_cdp_probe(dict(_PROBE_CACHE[2]), env_key=env_key, stale=False)
            deliver_immediately = True
        else:
            deliver_immediately = False
            callbacks = _PROBE_INFLIGHT.get(env_key)
            if callbacks is not None:
                if callable(callback):
                    callbacks.append(callback)
                return True
            _PROBE_INFLIGHT[env_key] = [callback] if callable(callback) else []
    if deliver_immediately:
        if callable(callback):
            callback(state)
        return False

    def _run():
        try:
            state = resolve_state(force_refresh=True, allow_network=True, timeout=1.0)
        except Exception:
            state = {
                "mode": "",
                "reason": "ChatGPT 网页自动服务未就绪，尚未配置获准的页面适配器。",
                "cdp_url": "",
                "probe": None,
                "stale": False,
                "env_key": env_key,
            }
        with _PROBE_LOCK:
            listeners = _PROBE_INFLIGHT.pop(env_key, ())
        for listener in listeners:
            try:
                listener(state)
            except Exception:
                pass

    threading.Thread(target=_run, daemon=True, name="mc-chatgpt-web-probe").start()
    return True


def status_for_state(state):
    if not isinstance(state, dict):
        return "ChatGPT 网页自动服务未就绪，尚未配置获准的页面适配器。"
    if state.get("reason"):
        return str(state["reason"])
    active_mode = state.get("mode")
    if active_mode == "cdp":
        return "已连接本机受管 Chrome 的 ChatGPT 网页，可直接提问并自动回填回复。"
    if active_mode == "local_fixture":
        return "当前为本机 Chrome 测试页，真实 ChatGPT 网页自动服务未就绪。"
    return "ChatGPT 网页自动服务未就绪，尚未配置获准的页面适配器。"


def catalog_for_state(state):
    if not isinstance(state, dict) or state.get("reason"):
        reason = (state.get("reason") if isinstance(state, dict) else "") or "ChatGPT 网页自动服务未就绪，尚未配置获准的页面适配器。"
        return {"models": [("", reason)]}
    active_mode = state.get("mode")
    if active_mode == "cdp":
        return {
            "models": CDP_MODELS,
            "model_options": {
                model: {"efforts": CDP_EFFORTS, "speeds": []} for model, _ in CDP_MODELS
            },
        }
    if active_mode == "local_fixture":
        return {
            "models": MODELS,
            "model_options": {
                model: {"efforts": EFFORTS, "speeds": []} for model, _ in MODELS
            },
        }
    return {"models": [("", "ChatGPT 网页自动服务未就绪，尚未配置获准的页面适配器。")]}


def mode(force_refresh=False, *, allow_network=None):
    return resolve_state(force_refresh=force_refresh, allow_network=allow_network)["mode"]


def unavailable_reason(force_refresh=False, *, allow_network=None):
    return resolve_state(force_refresh=force_refresh, allow_network=allow_network)["reason"]


def enabled(force_refresh=False, *, allow_network=None):
    state = resolve_state(force_refresh=force_refresh, allow_network=allow_network)
    return bool(state["mode"]) and not state["reason"]


def status(force_refresh=False, *, allow_network=None):
    return status_for_state(resolve_state(force_refresh=force_refresh, allow_network=allow_network))


def catalog(force_refresh=False, *, allow_network=None):
    return catalog_for_state(resolve_state(force_refresh=force_refresh, allow_network=allow_network))


def supported(settings, *, current_mode=None):
    active_mode = current_mode if current_mode is not None else mode(allow_network=False)
    if active_mode == "cdp":
        return settings.get("model") in dict(CDP_MODELS) and settings.get("effort") in dict(CDP_EFFORTS)
    if active_mode == "local_fixture":
        return settings.get("model") in dict(MODELS) and settings.get("effort") in dict(EFFORTS)
    return False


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


class DesktopWebSubmitWorker:
    """Managed Windows Job-Object worker for two-phase live ChatGPT web submission."""

    def __init__(self, *, timeout=180):
        command = ([str(Path(sys.executable).with_name("mc_worker.exe"))] if getattr(sys, "frozen", False)
                   else [sys.executable, str(ROOT / "worker_launcher.py")])
        if not Path(command[-1]).is_file():
            raise FileNotFoundError(command[-1])
        self.process = start_windows_process([*command, "--submit-chatgpt-web"], env=os.environ.copy(),
                                             creationflags=subprocess.CREATE_NO_WINDOW)
        self._close_lock = threading.Lock()
        self._closed = False
        grace_timeout = max(float(timeout or 180) + 30.0, 45.0)
        self._timeout = threading.Timer(grace_timeout, self.close)
        self._timeout.daemon = True
        try:
            self._timeout.start()
        except (OSError, RuntimeError):
            self.close()
            raise

    def wait_ready(self):
        return self.process.stdout.readline() == "ready\n"

    def prepare(self, request):
        payload = {"cmd": "prepare", **(request or {})}
        self.process.send(json.dumps(payload, ensure_ascii=True) + "\n")
        line = self.process.stdout.readline()
        if not line:
            raise EOFError("ChatGPT 网页提交进程在准备阶段已提前退出。")
        return json.loads(line)

    def send(self, request):
        payload = {"cmd": "send", **(request or {})}
        self.process.send(json.dumps(payload, ensure_ascii=True) + "\n")
        line = self.process.stdout.readline()
        if not line:
            raise EOFError("ChatGPT 网页提交进程在等待回答阶段已提前退出。")
        return json.loads(line)

    def cancel(self):
        try:
            self.process.send(json.dumps({"cmd": "cancel"}, ensure_ascii=True) + "\n")
            line = self.process.stdout.readline()
            return json.loads(line) if line else None
        except Exception:
            return None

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
