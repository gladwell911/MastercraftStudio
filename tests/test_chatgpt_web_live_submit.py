import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html as html_lib
import json
import socket
import subprocess
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
import urllib.request

import pytest
import wx

import chatgpt_web_reader
import web_chat_worker
from browser_open import find_chrome, is_administrator
from chat_store import CHATGPT_WEB_MODEL_ID, ChatStore
from test_chat_tool_settings_ui_automation import choose
from test_codex_app_server_process_windows import ProcessHandle


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _new_chat(frame) -> str:
    button = frame.new_chat_button
    event = wx.CommandEvent(wx.wxEVT_BUTTON, button.GetId())
    event.SetEventObject(button)
    button.GetEventHandler().ProcessEvent(event)
    return frame.active_chat_id


def _build_rich_answer_html(question: str, prior_questions: list[str], tail_marker: str) -> str:
    q_escaped = html_lib.escape(question)
    prior_note = (
        f"上轮上下文：{html_lib.escape(prior_questions[-1])}"
        if prior_questions
        else "首轮新对话上下文"
    )
    return f"""
    <div class="markdown prose">
      <h2>网页直连回复</h2>
      <p>已收到问题：<strong>{q_escaped}</strong>（<em>{prior_note}</em>），调用 <code>live_submit()</code>。</p>
      <p>参考链接：<a href="/docs/guide">使用指南</a> 与 <a href="https://example.com/spec(v1)">规范说明</a>。</p>
      <ul>
        <li>列表第一项</li>
        <li>列表第二项
          <ul>
            <li>嵌套子项 1</li>
            <li>嵌套子项 2</li>
          </ul>
        </li>
      </ul>
      <ol>
        <li>步骤一：确认页面就绪</li>
        <li>步骤二：回填原轮次</li>
      </ol>
      <pre><div><span>python</span><button data-testid="copy-code-button">复制代码</button></div><code class="language-python">def echo(text: str) -&gt; str:
    return text.strip()
</code></pre>
      <p>尾标：{html_lib.escape(tail_marker)}</p>
    </div>
    """


class _InteractiveChatGPTServer:
    """Local loopback interactive ChatGPT web simulator supporting / and /c/<id>."""

    def __init__(self):
        self.lock = threading.Lock()
        self.mode = "normal"  # normal | cloudflare | login | busy | no_composer
        self.composer_variant = "contenteditable"  # contenteditable | textarea | prosemirror_strict | voice_then_async_send | insert_text_only | enter_only | decoy_controls
        self.stream_delay_ms = 450
        self.hydrate_delay_ms = 0
        self.history_delay_ms = 0
        self.history_never_loads = False
        self.unstable_answer = False
        self.tail_marker = "MC_LIVE_TAIL_9921"
        self.session_seq = 0
        self.sessions: dict[str, list[dict[str, str]]] = {}
        self.submissions: list[dict[str, str]] = []
        self.decoy_submits = 0
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlsplit(self.path)
                params = parse_qs(parsed.query)
                path = parsed.path or "/"
                if path == "/auth/login":
                    self._send_html(
                        """<!doctype html><html><head><meta charset="utf-8"><title>Log in</title></head>
                        <body><button data-testid="login-button">Log in</button></body></html>"""
                    )
                    return
                if path in ("/gpts", "/library"):
                    self._send_html(
                        f"""<!doctype html><html><head><meta charset="utf-8"><title>ChatGPT {html_lib.escape(path)}</title></head>
                        <body><main><h1>Explore {html_lib.escape(path)}</h1><p>No chat composer here</p></main></body></html>"""
                    )
                    return
                with parent.lock:
                    mode = params.get("mode", [parent.mode])[0]
                    variant = params.get("variant", [parent.composer_variant])[0]
                    delay_ms = int(params.get("delay", [str(parent.stream_delay_ms)])[0])
                    hydrate_ms = int(params.get("hydrate_ms", [str(parent.hydrate_delay_ms)])[0])
                    history_ms = int(params.get("history_ms", [str(parent.history_delay_ms)])[0])
                    history_never = parent.history_never_loads
                    unstable = parent.unstable_answer
                    if path.startswith("/c/"):
                        sid = path[len("/c/"):].strip("/")
                        turns = list(parent.sessions.get(sid, []))
                    else:
                        sid = ""
                        turns = []
                if path.startswith("/c/") and not turns and sid not in parent.sessions:
                    # Unknown session redirects back to home to exercise session mismatch guard.
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.end_headers()
                    return
                self._send_html(
                    parent._render_page(
                        sid=sid,
                        turns=turns,
                        mode=mode,
                        variant=variant,
                        delay_ms=delay_ms,
                        hydrate_ms=hydrate_ms,
                        history_ms=history_ms,
                        history_never=history_never,
                        unstable=unstable,
                    )
                )

            def do_POST(self):
                parsed = urlsplit(self.path)
                if parsed.path == "/api/decoy":
                    with parent.lock:
                        parent.decoy_submits += 1
                    self.send_response(200)
                    self.end_headers()
                    return
                if parsed.path != "/api/submit":
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8")
                payload = json.loads(raw or "{}")
                question = str(payload.get("question") or "")
                req_sid = str(payload.get("session_id") or "").strip()
                with parent.lock:
                    if not req_sid:
                        parent.session_seq += 1
                        sid = f"live-sess-{parent.session_seq}"
                        parent.sessions.setdefault(sid, [])
                    else:
                        sid = req_sid
                        parent.sessions.setdefault(sid, [])
                    prior_qs = [t["question"] for t in parent.sessions[sid]]
                    tail = f"{parent.tail_marker}-{len(prior_qs) + 1}"
                    answer_html = _build_rich_answer_html(question, prior_qs, tail)
                    turn_record = {
                        "question": question,
                        "answer_html": answer_html,
                        "tail_marker": tail,
                    }
                    parent.sessions[sid].append(turn_record)
                    parent.submissions.append({"session_id": sid, "question": question})
                    delay_ms = parent.stream_delay_ms
                resp = json.dumps({
                    "session_id": sid,
                    "answer_html": answer_html,
                    "delay_ms": delay_ms,
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def _send_html(self, body: str) -> None:
                encoded = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def seed_session(self, session_id: str, question: str, answer_html: str) -> str:
        with self.lock:
            self.sessions[session_id] = [{"question": question, "answer_html": answer_html, "tail_marker": ""}]
        return f"{self.origin}/c/{session_id}"

    def _render_page(
        self,
        *,
        sid: str,
        turns: list[dict[str, str]],
        mode: str,
        variant: str,
        delay_ms: int,
        hydrate_ms: int = 0,
        history_ms: int = 0,
        history_never: bool = False,
        unstable: bool = False,
    ) -> str:
        if mode == "cloudflare":
            return """<!doctype html>
            <html><head><meta charset="utf-8"><title>请稍候…</title></head>
            <body><div id="challenge-running">Checking if the site connection is secure (Cloudflare)</div></body></html>"""
        if mode == "login":
            return """<!doctype html>
            <html><head><meta charset="utf-8"><title>ChatGPT</title></head>
            <body><button data-testid="login-button">登录</button></body></html>"""

        turns_html_parts = []
        for i, turn in enumerate(turns):
            q_html = html_lib.escape(turn["question"])
            turns_html_parts.append(
                f"""
                <article data-testid="conversation-turn-{2 * i + 1}">
                  <div data-message-author-role="user" data-message-id="u-{i + 1}">
                    <div class="whitespace-pre-wrap">{q_html}</div>
                  </div>
                </article>
                <article data-testid="conversation-turn-{2 * i + 2}">
                  <div data-message-author-role="assistant" data-message-id="a-{i + 1}">
                    {turn["answer_html"]}
                  </div>
                </article>
                """
            )

        stop_html = ""
        if mode == "busy":
            turns_html_parts.append(
                """
                <article data-testid="conversation-turn-busy">
                  <div data-message-author-role="assistant" data-is-streaming="true">
                    <div class="markdown result-streaming"><p>上一轮仍在生成中...</p></div>
                  </div>
                </article>
                """
            )
            stop_html = '<button id="stop-btn" data-testid="stop-button" aria-label="Stop generating">停止</button>'

        deferred_turns_html = ""
        if sid and (history_never or history_ms > 0):
            deferred_turns_html = "".join(turns_html_parts)
            initial_turns_html = ""
        else:
            initial_turns_html = "".join(turns_html_parts)

        decoy_html = ""
        if variant == "decoy_controls":
            decoy_html = """
            <nav id="sidebar-nav">
              <form id="decoy-nav-form" onsubmit="event.preventDefault(); fetch('/api/decoy', {method:'POST'});">
                <textarea id="decoy-nav-ta" placeholder="Search sidebar"></textarea>
                <button id="decoy-nav-submit" type="submit">Nav Submit</button>
              </form>
            </nav>
            <aside id="side-panel">
              <textarea id="decoy-aside-ta" placeholder="Notes"></textarea>
            </aside>
            <div role="dialog" id="decoy-dialog">
              <form id="decoy-dialog-form" onsubmit="event.preventDefault(); fetch('/api/decoy', {method:'POST'});">
                <textarea id="decoy-dialog-ta" placeholder="Feedback"></textarea>
                <button id="decoy-dialog-submit" type="submit">Dialog Submit</button>
              </form>
            </div>
            <div data-message-author-role="assistant" id="decoy-msg-wrap" style="display:block">
              <textarea id="decoy-msg-ta" placeholder="Quoted textarea"></textarea>
            </div>
            <form id="decoy-unrelated-form" onsubmit="event.preventDefault(); fetch('/api/decoy', {method:'POST'});">
              <button id="decoy-unrelated-submit" type="submit">Unrelated Form Submit</button>
            </form>
            """

        if mode == "no_composer":
            composer_html = '<div id="readonly-banner">输入框暂不可用</div>'
        elif variant == "textarea":
            composer_html = """
            <form id="composer-form">
              <textarea id="prompt-textarea" name="prompt-textarea" placeholder="Ask anything"></textarea>
              <button id="send-btn" type="button" data-testid="send-button" aria-label="Send prompt" disabled>发送</button>
            </form>
            """
        elif variant == "voice_then_async_send":
            composer_html = """
            <form id="composer-form">
              <div id="prompt-textarea" class="ProseMirror" contenteditable="true" role="textbox"></div>
              <span id="action-slot"><button id="voice-btn" type="button" data-testid="voice-button" aria-label="语音输入">语音</button></span>
            </form>
            """
        elif variant == "insert_text_only":
            composer_html = """
            <form id="composer-form">
              <div id="prompt-textarea" class="ProseMirror" contenteditable="true" role="textbox"></div>
              <span id="action-slot"><button id="voice-btn" type="button" data-testid="voice-button" aria-label="语音输入">语音</button></span>
            </form>
            """
        elif variant == "enter_only":
            composer_html = """
            <form id="composer-form">
              <div id="prompt-textarea" class="ProseMirror" contenteditable="true" role="textbox"></div>
            </form>
            """
        elif variant == "decoy_controls":
            composer_html = """
            <form id="composer-form" onsubmit="event.preventDefault(); submitPrompt();">
              <textarea id="main-fallback-ta" placeholder="Ask main composer"></textarea>
              <button id="main-submit-btn" type="submit">Go</button>
            </form>
            """
        else:
            composer_html = """
            <form id="composer-form">
              <div id="prompt-textarea" class="ProseMirror" contenteditable="true" role="textbox"></div>
              <button id="send-btn" type="button" data-testid="send-button" aria-label="Send prompt" disabled>发送</button>
            </form>
            """

        if hydrate_ms > 0 and mode != "no_composer":
            initial_composer_html = '<div id="composer-mount"></div>'
            deferred_composer_html = composer_html
        else:
            initial_composer_html = f'<div id="composer-mount">{composer_html}</div>'
            deferred_composer_html = ""

        script = f"""
        <script>
          let currentSessionId = {json.dumps(sid)};
          let turnCounter = {len(turns)};
          const defaultDelayMs = {int(delay_ms)};
          const variant = {json.dumps(variant)};
          const hydrateMs = {int(hydrate_ms)};
          const historyMs = {int(history_ms)};
          const historyNever = {json.dumps(bool(history_never))};
          const unstableAnswer = {json.dumps(bool(unstable))};
          const deferredComposerHtml = {json.dumps(deferred_composer_html)};
          const deferredTurnsHtml = {json.dumps(deferred_turns_html)};
          const mainEl = document.getElementById("conversation-main");
          const stopSlot = document.getElementById("stop-slot");
          let composer = null;
          let sendBtn = null;
          let trustedInsertSeen = false;
          let asyncSendTimer = null;

          function readComposerText() {{
            if (!composer) return "";
            if (composer.tagName === "TEXTAREA") return composer.value || "";
            const ps = Array.from(composer.querySelectorAll("p"));
            if (ps.length > 0) {{
              return ps.map(p => (p.textContent || "")).join("\\n");
            }}
            return composer.innerText || composer.textContent || "";
          }}

          function clearComposer() {{
            if (!composer) return;
            if (composer.tagName === "TEXTAREA") {{
              composer.value = "";
            }} else {{
              composer.innerHTML = "";
            }}
            trustedInsertSeen = false;
            syncButton();
          }}

          function renderAsyncSendButton() {{
            const slot = document.getElementById("action-slot");
            if (!slot) return;
            slot.innerHTML = '<button id="send-btn" type="button" data-testid="send-button" aria-label="Send prompt">发送</button>';
            sendBtn = document.getElementById("send-btn");
            if (sendBtn) {{
              sendBtn.addEventListener("click", submitPrompt);
            }}
          }}

          function syncButton(evt) {{
            const hasText = readComposerText().trim().length > 0;
            if (variant === "voice_then_async_send") {{
              if (hasText && !document.getElementById("send-btn") && !asyncSendTimer) {{
                asyncSendTimer = setTimeout(() => {{
                  asyncSendTimer = null;
                  if (readComposerText().trim().length > 0) {{
                    renderAsyncSendButton();
                  }}
                }}, 140);
              }}
              return;
            }}
            if (variant === "insert_text_only") {{
              if (evt && evt.isTrusted && hasText) {{
                trustedInsertSeen = true;
              }}
              if (trustedInsertSeen && hasText && !document.getElementById("send-btn")) {{
                renderAsyncSendButton();
              }}
              return;
            }}
            if (!sendBtn) return;
            sendBtn.disabled = !hasText;
          }}

          function wireComposer() {{
            composer = document.getElementById("prompt-textarea") || document.getElementById("main-fallback-ta");
            sendBtn = document.getElementById("send-btn");
            if (!composer) return;
            if (variant === "prosemirror_strict") {{
              // Emulate ProseMirror handling beforeinput(insertText) by inserting data at current selection.
              composer.addEventListener("beforeinput", (e) => {{
                if (e.inputType === "insertText" && typeof e.data === "string" && e.data.length > 0) {{
                  const p = document.createElement("p");
                  p.textContent = e.data;
                  composer.appendChild(p);
                }}
              }});
            }}
            composer.addEventListener("input", syncButton);
            composer.addEventListener("change", syncButton);
            composer.addEventListener("keydown", (e) => {{
              if (e.key === "Enter" && !e.shiftKey) {{
                e.preventDefault();
                submitPrompt();
              }}
            }});
            if (sendBtn) {{
              sendBtn.addEventListener("click", submitPrompt);
            }}
          }}

          async function submitPrompt() {{
            const text = readComposerText();
            if (!text.trim()) return;
            clearComposer();
            turnCounter += 1;

            const userArt = document.createElement("article");
            userArt.setAttribute("data-testid", "conversation-turn-" + (turnCounter * 2 - 1));
            const userMsg = document.createElement("div");
            userMsg.setAttribute("data-message-author-role", "user");
            userMsg.setAttribute("data-message-id", "u-" + turnCounter);
            const userBody = document.createElement("div");
            userBody.className = "whitespace-pre-wrap";
            userBody.textContent = text;
            userMsg.appendChild(userBody);
            userArt.appendChild(userMsg);
            mainEl.appendChild(userArt);

            const asstArt = document.createElement("article");
            asstArt.setAttribute("data-testid", "conversation-turn-" + (turnCounter * 2));
            const asstMsg = document.createElement("div");
            asstMsg.setAttribute("data-message-author-role", "assistant");
            asstMsg.setAttribute("data-message-id", "a-" + turnCounter);
            if (!unstableAnswer) {{
              asstMsg.setAttribute("data-is-streaming", "true");
              asstMsg.innerHTML = '<div class="markdown result-streaming"><p>正在流式生成中...</p></div>';
              stopSlot.innerHTML = '<button id="stop-btn" data-testid="stop-button" aria-label="Stop generating">停止</button>';
            }} else {{
              asstMsg.innerHTML = '<div class="markdown"><p>初始非流式答案 tick-0</p></div>';
            }}
            asstArt.appendChild(asstMsg);
            mainEl.appendChild(asstArt);

            const resp = await fetch("/api/submit", {{
              method: "POST",
              headers: {{ "Content-Type": "application/json" }},
              body: JSON.stringify({{ session_id: currentSessionId, question: text }})
            }});
            const data = await resp.json();
            currentSessionId = data.session_id;
            const targetPath = "/c/" + currentSessionId;
            if (location.pathname !== targetPath) {{
              history.pushState({{}}, "", targetPath);
            }}
            if (unstableAnswer) {{
              asstMsg.removeAttribute("data-is-streaming");
              stopSlot.innerHTML = "";
              let tick = 0;
              const mutate = () => {{
                tick += 1;
                asstMsg.innerHTML = '<div class="markdown"><p>持续变化中的答案 tick-' + tick + '</p></div>';
              }};
              mutate();
              setInterval(mutate, 60);
              return;
            }}
            const delay = typeof data.delay_ms === "number" ? data.delay_ms : defaultDelayMs;
            setTimeout(() => {{
              asstMsg.innerHTML = '<div class="markdown result-streaming"><p>流式中间态内容...</p></div>';
            }}, Math.max(40, Math.floor(delay / 2)));
            setTimeout(() => {{
              asstMsg.removeAttribute("data-is-streaming");
              asstMsg.innerHTML = data.answer_html;
              stopSlot.innerHTML = "";
            }}, delay);
          }}

          if (hydrateMs > 0 && deferredComposerHtml) {{
            setTimeout(() => {{
              const mount = document.getElementById("composer-mount");
              if (mount) mount.innerHTML = deferredComposerHtml;
              wireComposer();
            }}, hydrateMs);
          }} else {{
            wireComposer();
          }}

          if (!historyNever && historyMs > 0 && deferredTurnsHtml) {{
            setTimeout(() => {{
              mainEl.innerHTML = deferredTurnsHtml + mainEl.innerHTML;
            }}, historyMs);
          }}
        </script>
        """

        return f"""<!doctype html>
        <html>
        <head><meta charset="utf-8"><title>ChatGPT Live Sim</title></head>
        <body>
          {decoy_html}
          <main id="conversation-main">{initial_turns_html}</main>
          <div id="stop-slot">{stop_html}</div>
          {initial_composer_html}
          {script}
        </body>
        </html>"""

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


@contextlib.contextmanager
def _isolated_cdp_chrome(initial_urls: list[str]):
    port = _free_port()
    cdp_url = f"http://127.0.0.1:{port}"
    chrome = find_chrome()
    with tempfile.TemporaryDirectory(prefix="mc-cdp-live-submit-", ignore_cleanup_errors=True) as profile_dir:
        argv = [
            str(chrome),
            "--headless=new",
            f"--user-data-dir={profile_dir}",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
        ]
        if is_administrator():
            argv.append("--do-not-de-elevate")
        argv.append("about:blank")
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            deadline = time.monotonic() + 20.0
            browser_ws = ""
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"Test Chrome exited prematurely with code {proc.returncode}")
                try:
                    with opener.open(cdp_url + "/json/version", timeout=1.5) as resp:
                        version = json.load(resp)
                    browser_ws = str(version.get("webSocketDebuggerUrl") or "")
                    if browser_ws:
                        break
                except Exception:
                    pass
                time.sleep(0.15)
            else:
                raise TimeoutError("Timed out waiting for isolated test Chrome CDP endpoint")
            browser = chatgpt_web_reader.cdp_connect(browser_ws, port, timeout=5.0)
            try:
                for url in initial_urls:
                    if url == "about:blank":
                        continue
                    browser.call("Target.createTarget", {"url": url})
            finally:
                browser.close()
            expected = {u for u in initial_urls if u != "about:blank"}
            while expected and time.monotonic() < deadline:
                targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
                seen = {t.get("url") for t in targets if t.get("type") == "page"}
                if expected.issubset(seen):
                    break
                time.sleep(0.1)
            yield cdp_url, port, proc
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass


def _close_tab_by_session(cdp_url: str, port: int, session_id: str) -> None:
    targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
    browser_ws = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/version")["webSocketDebuggerUrl"]
    browser = chatgpt_web_reader.cdp_connect(browser_ws, port, timeout=5.0)
    try:
        for item in targets:
            if item.get("type") == "page" and chatgpt_web_reader.extract_session_id(str(item.get("url") or "")) == session_id:
                browser.call("Target.closeTarget", {"targetId": item["id"]})
    finally:
        browser.close()


def test_probe_and_unready_default_preserves_draft(frame, monkeypatch):
    """Matrix row 1: unconfigured mode with no chatgpt.com page on default CDP keeps draft & legacy notice."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    monkeypatch.delenv("MC_CHATGPT_CDP_URL", raising=False)
    monkeypatch.delenv("MC_CHATGPT_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("MC_CHATGPT_DISABLE_DEFAULT_PROBE", raising=False)
    unused_port = _free_port()
    monkeypatch.setattr(chatgpt_web_reader, "DEFAULT_CDP_URL", f"http://127.0.0.1:{unused_port}")
    web_chat_worker.invalidate_probe_cache()

    probe = chatgpt_web_reader.probe_cdp_chatgpt_ready(timeout=0.15)
    assert not probe["ready"]
    assert probe["reason"] == "cdp_unreachable"
    assert web_chat_worker.mode(force_refresh=True) == ""
    assert "尚未配置获准的页面适配器" in web_chat_worker.unavailable_reason(force_refresh=True)

    # Non-loopback CDP URL must always be rejected.
    bad_probe = chatgpt_web_reader.probe_cdp_chatgpt_ready(cdp_url="http://192.168.1.99:9222", timeout=0.15)
    assert not bad_probe["ready"]
    assert bad_probe["reason"] == "invalid_cdp_config"

    notices = []
    monkeypatch.setattr(wx, "MessageBox", lambda text, *_: notices.append(text))
    choose(frame.tool_combo, "ChatGPT 网页版")
    owner = _new_chat(frame)
    frame.input_edit.SetValue("未就绪草稿")
    assert not frame._on_send_clicked(None)
    assert not notices
    assert "尚未配置获准的页面适配器" in frame.GetStatusBar().GetStatusText()
    assert frame.input_edit.GetValue() == "未就绪草稿"
    assert not frame.chat_store.load_turns(owner)


@pytest.mark.parametrize("variant", ["contenteditable", "textarea"])
def test_live_submit_multiline_markdown_continuation_reopen_and_tab_recreate(
    frame, monkeypatch, wait_for_wx, variant
):
    """Matrix rows 2 & 3: auto-ready, multiline Chinese submit, rich Markdown readback, continuation (open & closed tab)."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.composer_variant = variant
    srv.stream_delay_ms = 350
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, cdp_port, _chrome_proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.12")
            monkeypatch.setenv("MC_CHATGPT_STABILITY_CHECKS", "2")
            web_chat_worker.invalidate_probe_cache()

            assert web_chat_worker.mode(force_refresh=True) == "cdp"
            notices = []
            monkeypatch.setattr(wx, "MessageBox", lambda text, *_: notices.append(text))

            frame.Show()
            choose(frame.tool_combo, "ChatGPT 网页版")
            assert frame.model_combo.GetStringSelection() == "ChatGPT 网页默认"
            assert frame.reasoning_combo.GetStringSelection() == "网页默认"

            # RC remote catalog and tool settings continue excluding desktop web mode.
            status_code, body = frame._remote_api_model_list_ui()
            assert status_code == 200
            assert CHATGPT_WEB_MODEL_ID not in {item["id"] for item in body["models"]}

            chat_id = _new_chat(frame)
            q1 = f"第一行中文问题（{variant}）\n第二行多行细节 [LIVE-Q1]"
            frame.input_edit.ChangeValue(q1)
            assert frame._on_send_clicked(None)

            store = ChatStore(frame.chat_store.db_path)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 1
                and store.load_turns(chat_id)[0]["request_status"] == "done"
                and not frame._desktop_web_workers,
                f"live submit turn 1 ({variant})",
                timeout=30,
            )
            assert frame.input_edit.GetValue() == ""
            first = store.load_turns(chat_id)[0]
            assert first["question"] == q1
            assert first["web_session"]["id"].startswith("live-sess-")
            assert "## 网页直连回复" in first["answer_md"]
            assert f"[使用指南]({srv.origin}/docs/guide)" in first["answer_md"]
            assert "[规范说明](https://example.com/spec%28v1%29)" in first["answer_md"]
            assert "- 列表第一项" in first["answer_md"]
            assert "    - 嵌套子项 1" in first["answer_md"]
            assert "1. 步骤一：确认页面就绪" in first["answer_md"]
            assert "```python\ndef echo(text: str) -> str:\n    return text.strip()\n```" in first["answer_md"]
            assert "复制代码" not in first["answer_md"]
            assert f"{srv.tail_marker}-1" in first["answer_md"]

            # Detail viewer and reopened history both expose full Markdown.
            ans_row = next(i for i, meta in enumerate(frame.answer_meta) if meta[0] == "answer")
            frame.answer_list.SetSelection(ans_row)
            detail_texts = []

            def read_detail():
                dialog = frame._active_answer_text_viewer
                detail_texts.append(dialog.text_ctrl.GetValue())
                dialog.EndModal(wx.ID_OK)

            wx.CallAfter(read_detail)
            assert frame._open_selected_answer_text_viewer()
            assert f"{srv.tail_marker}-1" in detail_texts[0]

            frame._flush_chat_state_save()
            frame._load_state()
            assert frame._show_history_chat(chat_id)
            assert frame._get_view_turns()[0]["answer_md"] == first["answer_md"]

            # Turn 2: continuation reusing the open /c/<session_id> tab.
            q2 = "第二轮同会话续问 [LIVE-Q2]"
            frame.input_edit.ChangeValue(q2)
            assert frame._on_send_clicked(None)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 2
                and store.load_turns(chat_id)[1]["request_status"] == "done"
                and not frame._desktop_web_workers,
                "live submit turn 2 continuation",
                timeout=30,
            )
            second = store.load_turns(chat_id)[1]
            assert second["web_session"]["id"] == first["web_session"]["id"]
            assert "上轮上下文：" in second["answer_md"]
            assert "[LIVE-Q1]" in second["answer_md"]
            assert f"{srv.tail_marker}-2" in second["answer_md"]

            # Turn 3: close the original /c/<session_id> tab, verify auto-reopen & session ID verification.
            _close_tab_by_session(cdp_url, cdp_port, first["web_session"]["id"])
            q3 = "关闭标签页后自动恢复原会话续问 [LIVE-Q3]"
            frame.input_edit.ChangeValue(q3)
            assert frame._on_send_clicked(None)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 3
                and store.load_turns(chat_id)[2]["request_status"] == "done"
                and not frame._desktop_web_workers,
                "live submit turn 3 after tab closed",
                timeout=30,
            )
            third = store.load_turns(chat_id)[2]
            assert third["web_session"]["id"] == first["web_session"]["id"]
            assert "[LIVE-Q2]" in third["answer_md"]
            assert f"{srv.tail_marker}-3" in third["answer_md"]
            assert not notices
    finally:
        srv.close()


def test_new_chat_opens_fresh_tab_without_polluting_existing_conversation(frame, monkeypatch, wait_for_wx):
    """Matrix row 4: existing conversation tab remains untouched when MC starts an independent new chat."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.stream_delay_ms = 250
    old_url = srv.seed_session(
        "existing-old-99",
        "旧标签页里的原始问题",
        '<div class="markdown"><p>旧标签页里的原始回答 KEEP_OLD_INTACT</p></div>',
    )
    try:
        with _isolated_cdp_chrome([old_url]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.1")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            chat_id = _new_chat(frame)
            frame.input_edit.ChangeValue("独立新聊天问题 [FRESH-CHAT]")
            assert frame._on_send_clicked(None)

            store = ChatStore(frame.chat_store.db_path)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 1
                and store.load_turns(chat_id)[0]["request_status"] == "done"
                and not frame._desktop_web_workers,
                "fresh tab independent chat",
                timeout=30,
            )
            turn = store.load_turns(chat_id)[0]
            assert turn["web_session"]["id"] != "existing-old-99"
            # Verify original tab is still open and completely unmodified.
            targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
            old_tabs = [t for t in targets if t.get("type") == "page" and t.get("url") == old_url]
            assert len(old_tabs) == 1
            assert len(srv.sessions["existing-old-99"]) == 1
            assert srv.sessions["existing-old-99"][0]["question"] == "旧标签页里的原始问题"
    finally:
        srv.close()


@pytest.mark.parametrize("gate_mode,expected_text", [
    ("cloudflare", "Cloudflare"),
    ("login", "未登录"),
    ("busy", "正在生成"),
    ("no_composer", "输入框"),
])
def test_prepare_blocks_cloudflare_login_busy_and_missing_composer(
    frame, monkeypatch, wait_for_wx, gate_mode, expected_text
):
    """Matrix row 5: blocked pages fail in prepare; draft preserved, no DB turn created, no submission sent."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.mode = gate_mode
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_PREPARE_TIMEOUT", "4")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            chat_id = _new_chat(frame)
            draft = f"遇到拦截必须保留草稿-{gate_mode}"
            frame.input_edit.ChangeValue(draft)
            assert frame._on_send_clicked(None)

            wait_for_wx(
                lambda: not frame._desktop_web_preparations and not frame._desktop_web_workers,
                f"prepare gate {gate_mode}",
                timeout=20,
            )
            assert expected_text in frame.GetStatusBar().GetStatusText()
            assert frame.input_edit.GetValue() == draft
            assert not frame.chat_store.load_turns(chat_id)
            assert srv.submissions == []
    finally:
        srv.close()


@pytest.mark.parametrize("user_action", ["edit_draft", "switch_chat", "switch_tool"])
def test_prepare_cancel_when_user_edits_draft_or_switches_chat_or_tool(
    frame, monkeypatch, wait_for_wx, user_action
):
    """Matrix row 6: changing draft/chat/tool during prepare cancels worker and never submits to web."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    old_url = srv.seed_session("keep-tab-1", "旧问题", '<div class="markdown"><p>旧答</p></div>')
    try:
        with _isolated_cdp_chrome([old_url]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            owner = _new_chat(frame)

            prep_entered = threading.Event()
            release_prep = threading.Event()
            orig_prepare = web_chat_worker.DesktopWebSubmitWorker.prepare
            cancelled_calls = []
            orig_cancel = web_chat_worker.DesktopWebSubmitWorker.cancel

            def slow_prepare(worker, req):
                res = orig_prepare(worker, req)
                prep_entered.set()
                assert release_prep.wait(10)
                return res

            def track_cancel(worker):
                out = orig_cancel(worker)
                cancelled_calls.append(out)
                return out

            monkeypatch.setattr(web_chat_worker.DesktopWebSubmitWorker, "prepare", slow_prepare)
            monkeypatch.setattr(web_chat_worker.DesktopWebSubmitWorker, "cancel", track_cancel)

            frame.input_edit.ChangeValue("准备期间将被取消的问题")
            assert frame._on_send_clicked(None)
            wait_for_wx(prep_entered.is_set, "worker finished prepare and paused", timeout=15)

            if user_action == "edit_draft":
                frame.input_edit.ChangeValue("用户改写后的新草稿")
            elif user_action == "switch_chat":
                other = _new_chat(frame)
                assert other != owner
                frame.input_edit.ChangeValue("新聊天草稿")
            else:
                choose(frame.tool_combo, "其他")

            release_prep.set()
            wait_for_wx(
                lambda: not frame._desktop_web_preparations and not frame._desktop_web_workers,
                f"cancel on {user_action}",
                timeout=15,
            )

            assert len(cancelled_calls) == 1
            assert cancelled_calls[0] and cancelled_calls[0].get("closed_target") is True
            assert not frame.chat_store.load_turns(owner)
            assert srv.submissions == []
            if user_action == "edit_draft":
                assert frame.input_edit.GetValue() == "用户改写后的新草稿"
            elif user_action == "switch_chat":
                assert frame.input_edit.GetValue() == "新聊天草稿"
            # Original user tab must still exist untouched.
            targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
            assert any(t.get("url") == old_url for t in targets if t.get("type") == "page")
    finally:
        srv.close()


def test_switch_chat_during_generation_preserves_draft_and_focus(frame, monkeypatch, wait_for_wx):
    """Matrix row 7: switching to chat B while A streams preserves B draft and keyboard focus."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.stream_delay_ms = 1200
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.15")
            web_chat_worker.invalidate_probe_cache()

            frame.Show()
            choose(frame.tool_combo, "ChatGPT 网页版")
            chat_a = _new_chat(frame)
            frame.input_edit.ChangeValue("聊天 A 的流式提问 [SWITCH-A]")
            assert frame._on_send_clicked(None)

            store = ChatStore(frame.chat_store.db_path)
            wait_for_wx(lambda: len(store.load_turns(chat_a)) == 1, "chat A admitted", timeout=15)

            # Switch to chat B while chat A is waiting for streaming completion.
            chat_b = _new_chat(frame)
            assert chat_b != chat_a
            frame.input_edit.SetValue("聊天 B 正在编辑的草稿")
            frame.input_edit.SetFocus()
            wx.Yield()

            wait_for_wx(
                lambda: store.load_turns(chat_a)[0]["request_status"] == "done" and not frame._desktop_web_workers,
                "chat A finished in background",
                timeout=30,
            )
            wx.Yield()

            assert frame.active_chat_id == chat_b
            assert frame.input_edit.GetValue() == "聊天 B 正在编辑的草稿"
            assert frame.input_edit.HasFocus()
            assert not store.load_turns(chat_b)

            # Switch back to A and verify full answer is rendered.
            assert frame._show_history_chat(chat_a)
            turn_a = frame._get_view_turns()[0]
            assert f"{srv.tail_marker}-1" in turn_a["answer_md"]
    finally:
        srv.close()


def test_timeout_keeps_unknown_never_resends_and_allows_readback_recovery(frame, monkeypatch, wait_for_wx):
    """Matrix row 8: submit timeout keeps unknown, never resends, and readback reconciles once."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.stream_delay_ms = 2600
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_SUBMIT_TIMEOUT", "0.9")
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.15")
            monkeypatch.setenv("MC_CHATGPT_STABILITY_CHECKS", "2")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            chat_id = _new_chat(frame)
            question = "超时后只读补回测试 [TIMEOUT-RECOVER]"
            frame.input_edit.ChangeValue(question)
            assert frame._on_send_clicked(None)

            store = ChatStore(frame.chat_store.db_path)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 1 and not frame._desktop_web_workers,
                "submit timed out cleanly",
                timeout=20,
            )
            turns = store.load_turns(chat_id)
            assert len(turns) == 1
            assert turns[0]["request_status"] == "unknown"
            # Strictly dispatched ONCE; never auto-resent.
            assert len(srv.submissions) == 1

            # Wait for web page to finish generating, then trigger read-only readback (right-click entry).
            started, err = frame._read_chatgpt_web_answer_for_turn(
                chat_id,
                0,
                cdp_url=cdp_url,
                timeout=15,
                poll_interval=0.2,
                stability_checks=2,
            )
            assert started and not err
            wait_for_wx(
                lambda: store.load_turns(chat_id)[0]["request_status"] == "done" and not frame._desktop_web_reads,
                "readback recovered timed-out turn",
                timeout=20,
            )
            recovered = store.load_turns(chat_id)
            assert len(recovered) == 1
            assert f"{srv.tail_marker}-1" in recovered[0]["answer_md"]
            assert len(srv.submissions) == 1
    finally:
        srv.close()


def test_close_reclaims_inflight_submit_worker_without_closing_chrome(frame, monkeypatch, wait_for_wx):
    """Matrix row 9 & Review #15: real ChatFrame._on_close reclaims in-flight submit worker via Job Object, keeping Chrome & tabs alive."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.stream_delay_ms = 25000
    initial_url = srv.origin + "/"
    try:
        with _isolated_cdp_chrome([initial_url]) as (cdp_url, _port, chrome_proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_SUBMIT_TIMEOUT", "40")
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.2")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            chat_id = _new_chat(frame)
            frame.input_edit.ChangeValue("窗口关闭时在途提交回收 [CLOSE-RECLAIM]")
            assert frame._on_send_clicked(None)

            store = ChatStore(frame.chat_store.db_path)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 1 and len(frame._desktop_web_workers) == 1,
                "in-flight submit worker active",
                timeout=15,
            )
            worker = next(iter(frame._desktop_web_workers))
            worker_pid = worker.process.pid
            handle = ProcessHandle(worker_pid)
            try:
                assert not handle.exited()
                # Exercise the real ChatFrame._on_close -> _start_close_producers path.
                close_event = wx.CloseEvent(wx.wxEVT_CLOSE_WINDOW)
                close_event.SetCanVeto(True)
                frame._on_close(close_event)
                wait_for_wx(
                    lambda: handle.exited() and bool(getattr(frame, "_close_complete", False)),
                    "real ChatFrame._on_close reclaimed submit worker",
                    timeout=12,
                )
            finally:
                handle.cleanup()

            # Shared Chrome instance and its page tab must remain alive and reachable.
            assert chrome_proc.poll() is None
            targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
            assert any(t.get("type") == "page" for t in targets)
    finally:
        srv.close()


def test_conftest_default_isolation_and_blank_cdp_url_fallback(monkeypatch):
    """Review #7 & #17: default fixture isolates 127.0.0.1:9222, probe key includes DEFAULT_CDP_URL, blank env falls back."""
    import os

    assert os.environ.get("MC_CHATGPT_DISABLE_DEFAULT_PROBE") == "1"
    assert chatgpt_web_reader.DEFAULT_CDP_URL != "http://127.0.0.1:9222"
    probe_disabled = chatgpt_web_reader.probe_cdp_chatgpt_ready(timeout=0.1)
    assert not probe_disabled["ready"]
    assert probe_disabled["reason"] == "default_probe_disabled"

    # _probe_env_key must track DEFAULT_CDP_URL changes so cache never returns stale results.
    k1 = web_chat_worker._probe_env_key()
    unused_port = _free_port()
    monkeypatch.setattr(chatgpt_web_reader, "DEFAULT_CDP_URL", f"http://127.0.0.1:{unused_port}")
    k2 = web_chat_worker._probe_env_key()
    assert k1 != k2

    # Review #17: whitespace-only MC_CHATGPT_CDP_URL falls back to DEFAULT_CDP_URL instead of invalid_cdp_config.
    monkeypatch.delenv("MC_CHATGPT_DISABLE_DEFAULT_PROBE", raising=False)
    monkeypatch.setenv("MC_CHATGPT_CDP_URL", "   \t  ")
    base, host, port = chatgpt_web_reader.validate_cdp_url(None)
    assert base == f"http://127.0.0.1:{unused_port}"
    assert host == "127.0.0.1" and port == unused_port
    probe_blank = chatgpt_web_reader.probe_cdp_chatgpt_ready(timeout=0.1)
    assert probe_blank["explicit"] is False
    assert probe_blank["reason"] == "cdp_unreachable"
    assert probe_blank["cdp_url"] == f"http://127.0.0.1:{unused_port}"


def test_undispatched_pre_dispatch_failure_marks_failed_restores_draft_and_allows_retry_and_continuation(
    frame, monkeypatch, wait_for_wx
):
    """Review #1: pre-dispatch failure (dispatched=False) marks turn failed+web_undispatched, restores draft, never locks chat."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.stream_delay_ms = 250
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, cdp_port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.1")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            chat_id = _new_chat(frame)
            store = ChatStore(frame.chat_store.db_path)

            # Intercept send() once to close the prepared tab right before send dispatches -> dispatched=False.
            orig_send = web_chat_worker.DesktopWebSubmitWorker.send
            close_before_send = {"arm": True}

            def close_tab_then_send(worker, req):
                if close_before_send["arm"]:
                    close_before_send["arm"] = False
                    # Close all open sim pages so target_id disappears before send precheck.
                    targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
                    browser_ws = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/version")["webSocketDebuggerUrl"]
                    browser = chatgpt_web_reader.cdp_connect(browser_ws, cdp_port, timeout=5.0)
                    try:
                        for item in targets:
                            if item.get("type") == "page" and str(item.get("url") or "").startswith(srv.origin):
                                browser.call("Target.closeTarget", {"targetId": item["id"]})
                    finally:
                        browser.close()
                return orig_send(worker, req)

            monkeypatch.setattr(web_chat_worker.DesktopWebSubmitWorker, "send", close_tab_then_send)

            draft_1 = "未派发前关闭标签页的问题 [UNDISPATCHED-1]"
            frame.input_edit.ChangeValue(draft_1)
            assert frame._on_send_clicked(None)

            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 1
                and store.load_turns(chat_id)[0]["request_status"] == "failed"
                and not frame._desktop_web_workers,
                "first undispatched failure marked failed",
                timeout=20,
            )
            failed_turn = store.load_turns(chat_id)[0]
            assert failed_turn["web_undispatched"] is True
            assert failed_turn.get("request_error")
            assert srv.submissions == []
            # Draft restored because we stayed in same chat and input_edit was empty.
            assert frame.input_edit.GetValue() == draft_1

            # Verify _merge_web_snapshot preserves web_undispatched on UI snapshot saves.
            stale_copy = dict(failed_turn)
            stale_copy.pop("web_undispatched", None)
            stale_copy["request_status"] = "unknown"
            store.replace_turns(chat_id, [stale_copy], snapshot_revision=1)
            persisted = store.load_turns(chat_id)[0]
            assert persisted["request_status"] == "failed"
            assert persisted["web_undispatched"] is True

            # Retry in the SAME chat: must skip the undispatched failed turn and succeed as first live turn!
            assert frame._on_send_clicked(None)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 2
                and store.load_turns(chat_id)[1]["request_status"] == "done"
                and not frame._desktop_web_workers,
                "retry succeeded after undispatched failed turn",
                timeout=25,
            )
            done_turn_1 = store.load_turns(chat_id)[1]
            sid_1 = done_turn_1["web_session"]["id"]
            assert sid_1.startswith("live-sess-")

            # Now test continuation (turn 2) hitting an undispatched pre-dispatch failure, then turn 3 still continuing sid_1!
            close_before_send["arm"] = True
            draft_2 = "续聊未派发失败后继续 [UNDISPATCHED-2]"
            frame.input_edit.ChangeValue(draft_2)
            assert frame._on_send_clicked(None)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 3
                and store.load_turns(chat_id)[2]["request_status"] == "failed"
                and not frame._desktop_web_workers,
                "continuation undispatched failure marked failed",
                timeout=20,
            )
            assert store.load_turns(chat_id)[2]["web_undispatched"] is True
            assert frame.input_edit.GetValue() == draft_2

            # Retry turn 2 (becomes turn index 3): must skip index 2 and inherit sid_1 from index 1!
            assert frame._on_send_clicked(None)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 4
                and store.load_turns(chat_id)[3]["request_status"] == "done"
                and not frame._desktop_web_workers,
                "continuation succeeded after skipping undispatched failed turn",
                timeout=25,
            )
            done_turn_2 = store.load_turns(chat_id)[3]
            assert done_turn_2["web_session"]["id"] == sid_1
            assert "[UNDISPATCHED-1]" in done_turn_2["answer_md"]
    finally:
        srv.close()


@pytest.mark.parametrize("variant", ["prosemirror_strict", "decoy_controls"])
def test_prosemirror_no_duplicate_and_decoy_selector_scoping(frame, monkeypatch, wait_for_wx, variant):
    """Review #2 & #9: ProseMirror never duplicates text; findComposer/findSendButton ignore nav/aside/dialog/message decoys."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.composer_variant = variant
    srv.stream_delay_ms = 250
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.1")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            chat_id = _new_chat(frame)
            q = f"第一行校验文本（{variant}）\n第二行绝不能重复两遍 [NO-DUP]"
            frame.input_edit.ChangeValue(q)
            assert frame._on_send_clicked(None)

            store = ChatStore(frame.chat_store.db_path)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 1
                and store.load_turns(chat_id)[0]["request_status"] == "done"
                and not frame._desktop_web_workers,
                f"submit finished for {variant}",
                timeout=25,
            )
            assert len(srv.submissions) == 1
            assert srv.submissions[0]["question"] == q
            assert srv.decoy_submits == 0
    finally:
        srv.close()


@pytest.mark.parametrize("variant", ["voice_then_async_send", "insert_text_only", "enter_only"])
def test_async_send_button_insert_text_multiline_and_enter_fallbacks(frame, monkeypatch, wait_for_wx, variant):
    """Review #3, #8 & #15: async send-button replacing voice button, Input.insertText + Shift+Enter multiline, and Enter fallback."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.composer_variant = variant
    srv.stream_delay_ms = 250
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.1")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            chat_id = _new_chat(frame)
            q = f"多行首行-{variant}\n多行第二行\n多行第三行 [FALLBACK-OK]"
            frame.input_edit.ChangeValue(q)
            assert frame._on_send_clicked(None)

            store = ChatStore(frame.chat_store.db_path)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 1
                and store.load_turns(chat_id)[0]["request_status"] == "done"
                and not frame._desktop_web_workers,
                f"fallback submit finished for {variant}",
                timeout=25,
            )
            assert len(srv.submissions) == 1
            # Verify multiline newlines were preserved intact even through Input.insertText + Shift+Enter fallback!
            submitted_lines = [line for line in srv.submissions[0]["question"].splitlines() if line]
            assert submitted_lines == [f"多行首行-{variant}", "多行第二行", "多行第三行 [FALLBACK-OK]"]
            turn = store.load_turns(chat_id)[0]
            assert "[FALLBACK-OK]" in turn["answer_md"]
    finally:
        srv.close()


def test_concurrent_two_chats_claim_separate_tabs_without_cross_talk(frame, monkeypatch, wait_for_wx):
    """Review #4 & #15: two chats submitted concurrently from a single blank home tab open separate tabs with zero cross-talk."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.stream_delay_ms = 800
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.12")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            store = ChatStore(frame.chat_store.db_path)

            chat_a = _new_chat(frame)
            frame.input_edit.ChangeValue("并发聊天A的问题 [CONC-A]")
            assert frame._on_send_clicked(None)
            # Wait only until A is admitted (tab is claimed & streaming, still not finished).
            wait_for_wx(lambda: len(store.load_turns(chat_a)) == 1, "chat A admitted", timeout=15)

            chat_b = _new_chat(frame)
            assert chat_b != chat_a
            frame.input_edit.ChangeValue("并发聊天B的问题 [CONC-B]")
            assert frame._on_send_clicked(None)

            wait_for_wx(
                lambda: len(store.load_turns(chat_a)) == 1
                and store.load_turns(chat_a)[0]["request_status"] == "done"
                and len(store.load_turns(chat_b)) == 1
                and store.load_turns(chat_b)[0]["request_status"] == "done"
                and not frame._desktop_web_workers,
                "both concurrent chats finished cleanly",
                timeout=35,
            )
            turn_a = store.load_turns(chat_a)[0]
            turn_b = store.load_turns(chat_b)[0]
            assert turn_a["web_session"]["id"] != turn_b["web_session"]["id"]
            assert "[CONC-A]" in turn_a["answer_md"] and "[CONC-B]" not in turn_a["answer_md"]
            assert "[CONC-B]" in turn_b["answer_md"] and "[CONC-A]" not in turn_b["answer_md"]
            assert not frame._desktop_web_active_targets
    finally:
        srv.close()


def test_send_precheck_blocks_new_chat_navigated_to_existing_session_and_syncs_prior_turns(monkeypatch):
    """Review #5: send precheck rejects new-chat tab that navigated to an existing session and syncs prior_turn_count."""
    srv = _InteractiveChatGPTServer()
    srv.stream_delay_ms = 200
    old_url = srv.seed_session("precheck-old-1", "旧会话问题", '<div class="markdown"><p>旧会话回答</p></div>')
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, cdp_port, _proc):
            prep = chatgpt_web_reader.prepare_chatgpt_web_target(
                cdp_url=cdp_url,
                allowed_origins=[srv.origin],
                timeout=10.0,
                poll_interval=0.1,
            )
            assert prep["status"] == "prepared"
            assert prep["prior_turn_count"] == 0

            # Navigate the prepared blank tab to an existing session BEFORE send() runs.
            page = chatgpt_web_reader.cdp_connect(prep["ws_url"], cdp_port, timeout=5.0)
            try:
                page.call("Page.navigate", {"url": old_url}, timeout=5.0)
            finally:
                page.close()
            # Wait for navigation to settle.
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                target = chatgpt_web_reader._find_target_by_id(cdp_url, prep["target_id"])
                if target and "/c/precheck-old-1" in str(target.get("url") or ""):
                    break
                time.sleep(0.1)

            res = chatgpt_web_reader.send_and_read_chatgpt_web_turn(
                prepared=prep,
                receipt={"chat_id": "c1", "revision": 1, "device_id": "mc-desktop", "client_send_id": "s1", "turn_index": 0, "turn_id": "t1"},
                question="绝不能污染旧会话",
                cdp_url=cdp_url,
                expected_session_id=None,
                allowed_origins=[srv.origin],
                timeout=10.0,
                poll_interval=0.1,
            )
            assert res["status"] == "not_ready"
            assert res["reason"] == "unexpected_existing_session"
            assert res["dispatched"] is False
            assert srv.submissions == []

            # Now verify prior_turn_count sync when a continuation tab has 1 turn on pre_info even if prepared had 0.
            prep_cont = chatgpt_web_reader.prepare_chatgpt_web_target(
                cdp_url=cdp_url,
                expected_session_id="precheck-old-1",
                allowed_origins=[srv.origin],
                timeout=10.0,
                poll_interval=0.1,
            )
            assert prep_cont["status"] == "prepared"
            assert prep_cont["prior_turn_count"] == 1
            stale_prep = dict(prep_cont, prior_turn_count=0)
            # Send the exact same question as the old turn: because pre_info syncs prior_turn_count to 1,
            # it must match ONLY the newly appended turn and never return the old turn's answer!
            res_cont = chatgpt_web_reader.send_and_read_chatgpt_web_turn(
                prepared=stale_prep,
                receipt={"chat_id": "c2", "revision": 1, "device_id": "mc-desktop", "client_send_id": "s2", "turn_index": 1, "turn_id": "t2"},
                question="旧会话问题",
                cdp_url=cdp_url,
                expected_session_id="precheck-old-1",
                allowed_origins=[srv.origin],
                timeout=15.0,
                poll_interval=0.1,
                stability_checks=2,
            )
            assert res_cont["status"] == "ok"
            assert res_cont["dispatched"] is True
            assert f"{srv.tail_marker}-2" in res_cont["answer"]
            assert "旧会话回答" not in res_cont["answer"]
    finally:
        srv.close()


def test_spa_slow_hydrate_and_async_continuation_history_loading():
    """Review #6: cold tab slow hydrate (>0.8s) succeeds; continuation waits for async history or rejects history_not_loaded."""
    srv = _InteractiveChatGPTServer()
    srv.hydrate_delay_ms = 1150  # Exceeds old 0.8s composer_grace
    srv.history_delay_ms = 550
    old_url = srv.seed_session("spa-hist-1", "异步历史旧问", '<div class="markdown"><p>异步历史旧答</p></div>')
    try:
        # 1) Cold-opened new tab with 1.15s SPA hydrate delay must succeed.
        with _isolated_cdp_chrome(["about:blank"]) as (cdp_url, _port, _proc):
            prep_cold = chatgpt_web_reader.prepare_chatgpt_web_target(
                cdp_url=cdp_url,
                allowed_origins=[srv.origin],
                timeout=10.0,
                poll_interval=0.1,
            )
            assert prep_cold["status"] == "prepared"
            assert prep_cold["created_target"] is True
            assert prep_cold["prior_turn_count"] == 0

            # 2) Continuation reopening /c/spa-hist-1 where composer renders immediately and history arrives 550ms later.
            srv.hydrate_delay_ms = 0
            prep_hist = chatgpt_web_reader.prepare_chatgpt_web_target(
                cdp_url=cdp_url,
                expected_session_id="spa-hist-1",
                expected_session_url=old_url,
                allowed_origins=[srv.origin],
                timeout=10.0,
                poll_interval=0.1,
            )
            assert prep_hist["status"] == "prepared"
            assert prep_hist["prior_turn_count"] == 1

            # 3) Continuation where history never renders must fail cleanly with history_not_loaded (never prior_turn_count=0).
            srv.history_never_loads = True
            prep_missing_hist = chatgpt_web_reader.prepare_chatgpt_web_target(
                cdp_url=cdp_url,
                expected_session_id="spa-hist-1",
                expected_session_url=old_url,
                allowed_origins=[srv.origin],
                timeout=2.0,
                poll_interval=0.1,
            )
            # Close existing tab first so it reopens with history_never_loads
            chatgpt_web_reader.cancel_prepared_target(prep_hist, cdp_url=cdp_url)
            prep_missing_hist = chatgpt_web_reader.prepare_chatgpt_web_target(
                cdp_url=cdp_url,
                expected_session_id="spa-hist-1",
                expected_session_url=old_url,
                allowed_origins=[srv.origin],
                timeout=2.0,
                poll_interval=0.1,
            )
            assert prep_missing_hist["status"] == "not_ready"
            assert prep_missing_hist["reason"] == "history_not_loaded"
    finally:
        srv.close()


def test_non_home_subpaths_gpts_and_library_open_fresh_home_tab(frame, monkeypatch, wait_for_wx):
    """Review #10: /gpts and /library are skipped as non-home pages and MC opens a fresh / tab."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.stream_delay_ms = 250
    try:
        with _isolated_cdp_chrome([srv.origin + "/gpts", srv.origin + "/library"]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.1")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            chat_id = _new_chat(frame)
            frame.input_edit.ChangeValue("从非对话子页自动新开首页 [NON-HOME-SKIP]")
            assert frame._on_send_clicked(None)

            store = ChatStore(frame.chat_store.db_path)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 1
                and store.load_turns(chat_id)[0]["request_status"] == "done"
                and not frame._desktop_web_workers,
                "new chat opened fresh home tab skipping /gpts and /library",
                timeout=25,
            )
            assert "[NON-HOME-SKIP]" in store.load_turns(chat_id)[0]["answer_md"]
            targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
            urls = {t.get("url") for t in targets if t.get("type") == "page"}
            assert (srv.origin + "/gpts") in urls
            assert (srv.origin + "/library") in urls
    finally:
        srv.close()


def test_main_thread_zero_sync_probe_default_cdp_autodiscovery_and_no_toctou_leak(frame, monkeypatch, wait_for_wx):
    """Review #11, #12 & #15: zero sync urllib on wx main thread, default DEFAULT_CDP_URL autodiscovery, no local_fixture TOCTOU leak."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    monkeypatch.delenv("MC_CHATGPT_CDP_URL", raising=False)
    monkeypatch.delenv("MC_CHATGPT_DISABLE_DEFAULT_PROBE", raising=False)

    srv = _InteractiveChatGPTServer()
    srv.stream_delay_ms = 250
    main_thread_calls = []
    orig_http_json = chatgpt_web_reader.cdp_http_json

    def guarded_http_json(*args, **kwargs):
        if threading.current_thread() is threading.main_thread():
            main_thread_calls.append(args)
        return orig_http_json(*args, **kwargs)

    monkeypatch.setattr(chatgpt_web_reader, "cdp_http_json", guarded_http_json)

    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, _port, _proc):
            # Ignore the test harness setup call above; guard only MC main-thread calls below.
            main_thread_calls.clear()
            # Rely purely on DEFAULT_CDP_URL autodiscovery (NO MC_CHATGPT_CDP_URL env var).
            monkeypatch.setattr(chatgpt_web_reader, "DEFAULT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.1")
            web_chat_worker.invalidate_probe_cache()

            # Switch tool, focus model combo, simulate window activate — ZERO main-thread network probes!
            choose(frame.tool_combo, "ChatGPT 网页版")
            focus_evt = wx.FocusEvent(wx.wxEVT_SET_FOCUS)
            frame._on_tool_model_focus(focus_evt)
            act_evt = wx.ActivateEvent(wx.wxEVT_ACTIVATE, True)
            frame._on_application_activate(act_evt)
            assert main_thread_calls == []

            # Background async probe completes and updates combo to ChatGPT 网页默认 / 网页默认.
            wait_for_wx(
                lambda: frame.model_combo.GetStringSelection() == "ChatGPT 网页默认"
                and frame.reasoning_combo.GetStringSelection() == "网页默认",
                "async default-CDP autodiscovery updated combo",
                timeout=10,
            )
            assert main_thread_calls == []

            # Exercise dynamic refresh branch in _submit_desktop_web (empty choices dict on ready cdp).
            chat_id = _new_chat(frame)
            frame.input_edit.ChangeValue("无环境变量默认端口自动发现 [DEFAULT-CDP-AUTO]")
            ok, err = frame._submit_desktop_web(
                frame._current_chat_state,
                "无环境变量默认端口自动发现 [DEFAULT-CDP-AUTO]",
                {"model": "", "effort": ""},
                [],
            )
            assert ok and not err
            assert main_thread_calls == []

            store = ChatStore(frame.chat_store.db_path)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 1
                and store.load_turns(chat_id)[0]["request_status"] == "done"
                and not frame._desktop_web_workers,
                "default-CDP autodiscovery submit completed",
                timeout=25,
            )
            assert "[DEFAULT-CDP-AUTO]" in store.load_turns(chat_id)[0]["answer_md"]
            assert main_thread_calls == []

        # Review #12: simulate cache-expiry TOCTOU (cached ready entry expired, CDP now down, MC_LOCAL_WEB_CHAT_TEST unset).
        env_key = web_chat_worker._probe_env_key()
        with web_chat_worker._PROBE_LOCK:
            web_chat_worker._PROBE_CACHE = (
                env_key,
                time.monotonic() - 1.0,
                {"ready": True, "reason": "ready", "cdp_url": cdp_url, "explicit": False},
            )
        st = web_chat_worker.status(force_refresh=True)
        cat = web_chat_worker.catalog(force_refresh=True)
        assert "本机 Chrome 测试页" not in st
        assert all(m[0] != "basic" for m in cat["models"])
        assert "尚未配置获准的页面适配器" in st
    finally:
        srv.close()


def test_prepare_clear_generation_isolation_and_admit_slot_ownership(frame, monkeypatch, wait_for_wx):
    """Review #13, #14 & #15: clearing chat during prepare prevents stale failure from polluting new generation status bar."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.mode = "no_composer"
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_PREPARE_TIMEOUT", "3")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            owner = _new_chat(frame)
            store = ChatStore(frame.chat_store.db_path)

            prep_started = threading.Event()
            release_prep = threading.Event()
            orig_prepare = web_chat_worker.DesktopWebSubmitWorker.prepare

            def blocked_fail_prepare(worker, req):
                prep_started.set()
                assert release_prep.wait(10)
                return {
                    "status": "not_ready",
                    "reason": "composer_missing",
                    "message": "旧代次失败提示_STALE_GEN_SHOULD_NOT_APPEAR",
                }

            monkeypatch.setattr(web_chat_worker.DesktopWebSubmitWorker, "prepare", blocked_fail_prepare)

            frame.input_edit.ChangeValue("清空前发起的问题")
            assert frame._on_send_clicked(None)
            wait_for_wx(prep_started.is_set, "prepare started", timeout=10)

            # Advance chat revision (simulating completed clear operation during prepare).
            new_rev = store.allocate_chat_revision(owner)
            assert new_rev > 1
            frame._current_chat_state["revision"] = new_rev
            frame.SetStatusText("新代次干净状态栏")

            release_prep.set()
            wait_for_wx(
                lambda: not frame._desktop_web_preparations and not frame._desktop_web_workers,
                "stale prepare finished",
                timeout=10,
            )
            wx.Yield()
            # Status bar must NOT be polluted by the stale generation's prepare failure!
            assert frame.GetStatusBar().GetStatusText() == "新代次干净状态栏"

            # Review #14: verify admit() finally does not pop a newer preparation slot owned by a newer request.
            prep2_started = threading.Event()
            release_prep2 = threading.Event()
            newer_gate = threading.Event()

            def pause_then_succeed_prepare(worker, req):
                prep2_started.set()
                assert release_prep2.wait(10)
                return {
                    "status": "prepared",
                    "reason": "ready",
                    "target_id": "mock-slot-target",
                    "prior_turn_count": 0,
                    "created_target": False,
                }

            monkeypatch.setattr(web_chat_worker.DesktopWebSubmitWorker, "prepare", pause_then_succeed_prepare)
            monkeypatch.setattr(web_chat_worker.DesktopWebSubmitWorker, "cancel", lambda worker: {"status": "cancelled"})
            frame.input_edit.ChangeValue("验证占位归属")
            assert frame._on_send_clicked(None)
            wait_for_wx(prep2_started.is_set, "second prepare started", timeout=10)
            old_gate = frame._desktop_web_preparations[owner]
            # Replace the slot with a newer request's gate before old admit() runs.
            frame._desktop_web_preparations[owner] = newer_gate
            release_prep2.set()
            wait_for_wx(old_gate.is_set, "old admit finished", timeout=10)
            # Newer gate must still be intact (not popped by old admit's finally)!
            assert frame._desktop_web_preparations.get(owner) is newer_gate
            frame._desktop_web_preparations.pop(owner, None)
            wait_for_wx(lambda: not frame._desktop_web_workers, "second worker cleaned up", timeout=10)
    finally:
        srv.close()


def test_same_session_repeated_identical_question_and_worker_watchdog_budget(frame, monkeypatch, wait_for_wx):
    """Review #15 & #18: repeating the exact same question in one session matches only the new turn; worker timeout includes prepare_timeout."""
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    srv = _InteractiveChatGPTServer()
    srv.stream_delay_ms = 250
    recorded_timeouts = []
    orig_init = web_chat_worker.DesktopWebSubmitWorker.__init__

    def track_init(self, *, timeout=180):
        recorded_timeouts.append(timeout)
        return orig_init(self, timeout=timeout)

    monkeypatch.setattr(web_chat_worker.DesktopWebSubmitWorker, "__init__", track_init)

    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, _port, _proc):
            monkeypatch.setenv("MC_CHATGPT_CDP_URL", cdp_url)
            monkeypatch.setenv("MC_CHATGPT_ALLOWED_ORIGINS", srv.origin)
            monkeypatch.setenv("MC_CHATGPT_PREPARE_TIMEOUT", "11")
            monkeypatch.setenv("MC_CHATGPT_SUBMIT_TIMEOUT", "23")
            monkeypatch.setenv("MC_CHATGPT_POLL_INTERVAL", "0.1")
            web_chat_worker.invalidate_probe_cache()

            choose(frame.tool_combo, "ChatGPT 网页版")
            chat_id = _new_chat(frame)
            same_q = "完全相同的问题重复发送 [DUP-SAME-Q]"

            frame.input_edit.ChangeValue(same_q)
            assert frame._on_send_clicked(None)
            store = ChatStore(frame.chat_store.db_path)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 1
                and store.load_turns(chat_id)[0]["request_status"] == "done"
                and not frame._desktop_web_workers,
                "repeated question turn 1",
                timeout=25,
            )
            assert recorded_timeouts and recorded_timeouts[-1] == pytest.approx(34.0)

            frame.input_edit.ChangeValue(same_q)
            assert frame._on_send_clicked(None)
            wait_for_wx(
                lambda: len(store.load_turns(chat_id)) == 2
                and store.load_turns(chat_id)[1]["request_status"] == "done"
                and not frame._desktop_web_workers,
                "repeated question turn 2",
                timeout=25,
            )
            t1, t2 = store.load_turns(chat_id)
            assert t1["web_session"]["id"] == t2["web_session"]["id"]
            assert f"{srv.tail_marker}-1" in t1["answer_md"]
            assert f"{srv.tail_marker}-2" in t2["answer_md"]
            assert t1["answer_md"] != t2["answer_md"]
    finally:
        srv.close()


def test_answer_unstable_timeout_reason_reachable():
    """Review #16: saw_incomplete starts False so non-streaming changing answers report reason='answer_unstable'."""
    srv = _InteractiveChatGPTServer()
    srv.unstable_answer = True
    try:
        with _isolated_cdp_chrome([srv.origin + "/"]) as (cdp_url, _port, _proc):
            prep = chatgpt_web_reader.prepare_chatgpt_web_target(
                cdp_url=cdp_url,
                allowed_origins=[srv.origin],
                timeout=10.0,
                poll_interval=0.1,
            )
            assert prep["status"] == "prepared"
            res = chatgpt_web_reader.send_and_read_chatgpt_web_turn(
                prepared=prep,
                receipt={"chat_id": "cu", "revision": 1, "device_id": "mc-desktop", "client_send_id": "su", "turn_index": 0, "turn_id": "tu"},
                question="持续变化的非流式答案 [UNSTABLE]",
                cdp_url=cdp_url,
                allowed_origins=[srv.origin],
                timeout=2.2,
                poll_interval=0.15,
                stability_checks=2,
            )
            assert res["status"] == "pending_verification"
            assert res["reason"] == "answer_unstable"
            assert res["dispatched"] is True
    finally:
        srv.close()
