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
        self.composer_variant = "contenteditable"  # contenteditable | textarea
        self.stream_delay_ms = 450
        self.tail_marker = "MC_LIVE_TAIL_9921"
        self.session_seq = 0
        self.sessions: dict[str, list[dict[str, str]]] = {}
        self.submissions: list[dict[str, str]] = []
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
                with parent.lock:
                    mode = params.get("mode", [parent.mode])[0]
                    variant = params.get("variant", [parent.composer_variant])[0]
                    delay_ms = int(params.get("delay", [str(parent.stream_delay_ms)])[0])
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
                self._send_html(parent._render_page(sid=sid, turns=turns, mode=mode, variant=variant, delay_ms=delay_ms))

            def do_POST(self):
                parsed = urlsplit(self.path)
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

    def _render_page(self, *, sid: str, turns: list[dict[str, str]], mode: str, variant: str, delay_ms: int) -> str:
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

        if mode == "no_composer":
            composer_html = '<div id="readonly-banner">输入框暂不可用</div>'
        elif variant == "textarea":
            composer_html = """
            <form id="composer-form">
              <textarea id="prompt-textarea" name="prompt-textarea" placeholder="Ask anything"></textarea>
              <button id="send-btn" type="button" data-testid="send-button" aria-label="Send prompt" disabled>发送</button>
            </form>
            """
        else:
            composer_html = """
            <form id="composer-form">
              <div id="prompt-textarea" class="ProseMirror" contenteditable="true" role="textbox"></div>
              <button id="send-btn" type="button" data-testid="send-button" aria-label="Send prompt" disabled>发送</button>
            </form>
            """

        script = f"""
        <script>
          let currentSessionId = {json.dumps(sid)};
          let turnCounter = {len(turns)};
          const defaultDelayMs = {int(delay_ms)};
          const mainEl = document.getElementById("conversation-main");
          const composer = document.getElementById("prompt-textarea");
          const sendBtn = document.getElementById("send-btn");
          const stopSlot = document.getElementById("stop-slot");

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
            syncButton();
          }}

          function syncButton() {{
            if (!sendBtn) return;
            const hasText = readComposerText().trim().length > 0;
            sendBtn.disabled = !hasText;
          }}

          if (composer) {{
            composer.addEventListener("input", syncButton);
            composer.addEventListener("change", syncButton);
            composer.addEventListener("keydown", (e) => {{
              if (e.key === "Enter" && !e.shiftKey) {{
                e.preventDefault();
                submitPrompt();
              }}
            }});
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
            asstMsg.setAttribute("data-is-streaming", "true");
            asstMsg.innerHTML = '<div class="markdown result-streaming"><p>正在流式生成中...</p></div>';
            asstArt.appendChild(asstMsg);
            mainEl.appendChild(asstArt);

            stopSlot.innerHTML = '<button id="stop-btn" data-testid="stop-button" aria-label="Stop generating">停止</button>';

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

          if (sendBtn) {{
            sendBtn.addEventListener("click", submitPrompt);
          }}
        </script>
        """

        return f"""<!doctype html>
        <html>
        <head><meta charset="utf-8"><title>ChatGPT Live Sim</title></head>
        <body>
          <main id="conversation-main">{"".join(turns_html_parts)}</main>
          <div id="stop-slot">{stop_html}</div>
          {composer_html}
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
    """Matrix row 9: closing window reclaims in-flight submit worker via Job Object, keeping Chrome & tabs alive."""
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
                # Trigger the same worker shutdown path executed during ChatFrame close.
                frame._closing = True
                for gate in frame._desktop_web_preparations.values():
                    gate.set()
                for active_worker in list(frame._desktop_web_workers):
                    active_worker.close()
                assert handle.exited(8.0)
            finally:
                handle.cleanup()

            # Shared Chrome instance and its page tab must remain alive and reachable.
            assert chrome_proc.poll() is None
            targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
            assert any(t.get("type") == "page" for t in targets)
    finally:
        srv.close()
