import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import sqlite3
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
from chat_store import CHATGPT_WEB_MODEL_ID, ChatStore, V2_MIGRATION_KEY
from test_chat_tool_settings_ui_automation import choose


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


def _build_rich_answer_html(tail_marker: str) -> str:
    return f"""
    <div class="markdown prose">
      <h2>读取结果总览</h2>
      <p>第一段正文：保留 <strong>加粗</strong>、<em>斜体</em> 与行内代码 <code>read_web_answer()</code>。</p>
      <p>第二段正文：参考 <a href="https://example.com/docs/spec">规范文档</a> 获取详情。</p>
      <ul>
        <li>无序第一项</li>
        <li>无序第二项
          <ul>
            <li>嵌套无序子项 A</li>
            <li>嵌套无序子项 B</li>
          </ul>
        </li>
      </ul>
      <ol>
        <li>有序步骤一</li>
        <li>有序步骤二</li>
      </ol>
      <blockquote><p>引用段落：不得改写原文。</p></blockquote>
      <pre><div><span>python</span><button data-testid="copy-code-button">复制代码</button></div><code class="language-python">def greet(name: str) -&gt; str:
    return f"hello {{name}}"
</code></pre>
      <p>结尾标记：{tail_marker}</p>
    </div>
    """


class _SimulatedChatGPTServer:
    """Local loopback HTTP server emulating chatgpt.com conversation DOM states."""

    def __init__(self):
        self.pages: dict[str, str] = {}
        self.lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlsplit(self.path)
                params = parse_qs(parsed.query)
                with parent.lock:
                    html = parent.pages.get(parsed.path)
                if html is None:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"not found")
                    return
                if callable(html):
                    body = html(params)
                else:
                    body = html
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

    def set_page(self, path: str, html: str) -> str:
        with self.lock:
            self.pages[path] = html
        return self.origin + path

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


@contextlib.contextmanager
def _isolated_cdp_chrome(initial_urls: list[str]):
    port = _free_port()
    cdp_url = f"http://127.0.0.1:{port}"
    chrome = find_chrome()
    with tempfile.TemporaryDirectory(prefix="mc-cdp-readback-", ignore_cleanup_errors=True) as profile_dir:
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
            # Wait briefly until opened pages appear in /json/list.
            expected = {u for u in initial_urls if u != "about:blank"}
            while expected and time.monotonic() < deadline:
                targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
                seen = {t.get("url") for t in targets if t.get("type") == "page"}
                if expected.issubset(seen):
                    break
                time.sleep(0.1)
            yield cdp_url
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


def _conversation_html(title: str, turns_html: str, *, extra_body: str = "", script: str = "") -> str:
    return f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>{title}</title></head>
<body>
  <main>{turns_html}</main>
  {extra_body}
  {script}
</body>
</html>"""


def test_cdp_and_origin_validation_enforces_loopback_only():
    assert chatgpt_web_reader.validate_cdp_url("http://127.0.0.1:9222") == ("http://127.0.0.1:9222", "127.0.0.1", 9222)
    assert chatgpt_web_reader.validate_cdp_url("http://localhost:9333") == ("http://localhost:9333", "localhost", 9333)
    for bad in (
        "http://192.168.1.5:9222",
        "http://example.com:9222",
        "http://user:pass@127.0.0.1:9222",
        "http://127.0.0.1:9222/json",
        "ftp://127.0.0.1:9222",
        "http://127.0.0.1:9222\n",
    ):
        with pytest.raises(ValueError):
            chatgpt_web_reader.validate_cdp_url(bad)

    with pytest.raises(ValueError):
        chatgpt_web_reader.validate_allowed_origins(["https://evil.example.com"])
    for bad_origin in (
        "http://127.0.0.1:0",
        "https://127.0.0.1:0",
        "http://localhost:0",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:abc",
    ):
        with pytest.raises(ValueError):
            chatgpt_web_reader.validate_allowed_origins([bad_origin])

    allowed = chatgpt_web_reader.validate_allowed_origins(["http://127.0.0.1:18080", "http://127.0.0.1"])
    assert ("http", "127.0.0.1", 80) in allowed
    assert chatgpt_web_reader.is_allowed_page_url("https://chatgpt.com/c/abc-123", allowed)
    assert chatgpt_web_reader.is_allowed_page_url("http://127.0.0.1:18080/c/abc-123", allowed)
    assert not chatgpt_web_reader.is_allowed_page_url("http://chatgpt.com/c/abc-123", allowed)
    assert not chatgpt_web_reader.is_allowed_page_url("https://example.com/c/abc-123", allowed)
    # Port 0 and invalid ports must be rejected safely without raising ValueError or normalizing to 80/443.
    for bad_page in (
        "http://127.0.0.1:0/c/abc-123",
        "https://chatgpt.com:0/c/abc-123",
        "http://127.0.0.1:99999/c/abc-123",
        "https://chatgpt.com:99999/c/abc-123",
        "http://127.0.0.1:notaport/c/abc-123",
    ):
        assert not chatgpt_web_reader.is_allowed_page_url(bad_page, allowed)
    res_bad_page = chatgpt_web_reader.read_chatgpt_web_answer(
        receipt=None,
        question="port check",
        cdp_url="http://127.0.0.1:9222",
        page_url="http://127.0.0.1:99999/c/abc-123",
        allowed_origins=["http://127.0.0.1:18080"],
    )
    assert res_bad_page["status"] == "unverified"
    assert res_bad_page["reason"] == "disallowed_page_url"
    assert chatgpt_web_reader.extract_session_id("https://chatgpt.com/c/6789_abc-def") == "6789_abc-def"
    assert chatgpt_web_reader.extract_session_id("https://chatgpt.com/g/g-123/c/sess_99") == "sess_99"


def test_store_reconcile_desktop_web_answer_idempotency_conflict_and_fencing(tmp_path):
    store = ChatStore(tmp_path / "readback.db")
    store.initialize()
    store.set_meta(V2_MIGRATION_KEY, "enable-v2")
    store.upsert_chat({"id": "chat-a", "model": CHATGPT_WEB_MODEL_ID})
    settings = {"model": "basic", "effort": "low"}
    receipt = store.admit_chatgpt_web_request(
        chat_id="chat-a",
        revision=1,
        device_id="mc-desktop",
        client_send_id="send-1",
        text="请总结核心要点 [TAG-001]",
        settings=settings,
        desktop=True,
    )
    loaded_receipt = store.load_desktop_web_receipt("chat-a", 0)
    assert loaded_receipt is not None
    assert loaded_receipt["turn_id"] == receipt["turn_id"]
    assert loaded_receipt["question"] == "请总结核心要点 [TAG-001]"

    good_result = {
        **receipt,
        "answer": "第一段正文。\n\n- 要点一\n- 要点二\n\n尾标: END-001",
        "session": {
            "id": "conv-abc-1",
            "owner": "chat-a",
            "revision": 1,
            "last": "请总结核心要点 [TAG-001]",
            "url": "https://chatgpt.com/c/conv-abc-1",
            "source": "chatgpt_web",
        },
        "confirmed_web_settings": {
            "confirmed": False,
            "model": None,
            "effort": None,
            "reason": "web_settings_unverified",
        },
    }

    # Wrong identity fields or mismatched question must be rejected.
    for field in ("chat_id", "revision", "device_id", "client_send_id", "turn_index", "turn_id"):
        bad = dict(good_result, **{field: "wrong"})
        assert store.reconcile_desktop_web_answer(receipt, bad)["outcome"] == "rejected"
    bad_q = dict(good_result, session=dict(good_result["session"], last="另一条问题"))
    assert store.reconcile_desktop_web_answer(receipt, bad_q)["outcome"] == "rejected"
    assert store.load_turns("chat-a")[0]["request_status"] == "unknown"

    stale_unknown = store.load_turns("chat-a")

    # First valid reconciliation succeeds once.
    outcome = store.reconcile_desktop_web_answer(receipt, good_result)
    assert outcome["outcome"] == "saved"
    turns = store.load_turns("chat-a")
    assert len(turns) == 1
    saved = turns[0]
    assert saved["request_status"] == "done"
    assert saved["answer_md"] == good_result["answer"]
    assert saved["web_session"]["id"] == "conv-abc-1"
    assert saved["confirmed_web_settings"]["confirmed"] is False
    assert saved["answer_at"] >= saved["created_at"]
    saved_answer_at = saved["answer_at"]

    # Stale snapshot cannot roll back reconciled answer.
    store.replace_turns("chat-a", stale_unknown, snapshot_revision=1)
    assert store.load_turns("chat-a")[0]["request_status"] == "done"
    assert store.load_turns("chat-a")[0]["answer_md"] == good_result["answer"]

    # Repeat readback with identical session and answer returns already_saved without duplicating or mutating.
    repeat = store.reconcile_desktop_web_answer(receipt, good_result)
    assert repeat["outcome"] == "already_saved"
    turns_after_repeat = store.load_turns("chat-a")
    assert len(turns_after_repeat) == 1
    assert turns_after_repeat[0]["answer_at"] == saved_answer_at

    # Repeat readback with different answer or session reports conflict and preserves original answer.
    conflict_answer = store.reconcile_desktop_web_answer(receipt, dict(good_result, answer="被篡改的正文"))
    assert conflict_answer["outcome"] == "conflict"
    conflict_session = store.reconcile_desktop_web_answer(
        receipt, dict(good_result, session=dict(good_result["session"], id="conv-other"))
    )
    assert conflict_session["outcome"] == "conflict"
    assert store.load_turns("chat-a")[0]["answer_md"] == good_result["answer"]
    assert store.load_turns("chat-a")[0]["web_session"]["id"] == "conv-abc-1"

    # Second turn must match prior web_session.id.
    second_receipt = store.admit_chatgpt_web_request(
        chat_id="chat-a",
        revision=1,
        device_id="mc-desktop",
        client_send_id="send-2",
        text="追问第二轮 [TAG-002]",
        settings=settings,
        desktop=True,
    )
    wrong_session_second = {
        **second_receipt,
        "answer": "第二轮回答",
        "session": {
            "id": "conv-different",
            "owner": "chat-a",
            "revision": 1,
            "last": "追问第二轮 [TAG-002]",
        },
    }
    assert store.reconcile_desktop_web_answer(second_receipt, wrong_session_second)["outcome"] == "rejected"
    assert store.load_turns("chat-a")[1]["request_status"] == "unknown"

    # Turn index > 0 must strictly require receipt["session"] == prior (missing or None is rejected).
    missing_session_receipt = {k: v for k, v in second_receipt.items() if k != "session"}
    none_session_receipt = dict(second_receipt, session=None)
    right_session_second = dict(
        wrong_session_second,
        session=dict(wrong_session_second["session"], id="conv-abc-1"),
    )
    assert store.reconcile_desktop_web_answer(missing_session_receipt, right_session_second)["outcome"] == "rejected"
    assert store.reconcile_desktop_web_answer(none_session_receipt, right_session_second)["outcome"] == "rejected"
    assert store.load_turns("chat-a")[1]["request_status"] == "unknown"

    assert store.reconcile_desktop_web_answer(second_receipt, right_session_second)["outcome"] == "saved"
    assert len(store.load_turns("chat-a")) == 2
    assert store.load_turns("chat-a")[1]["request_status"] == "done"

    # Repeat readback on already-done turn index > 0: identical returns already_saved,
    # different session ID returns conflict (not rejected) and preserves original data.
    assert store.reconcile_desktop_web_answer(second_receipt, right_session_second)["outcome"] == "already_saved"
    conflict_second = store.reconcile_desktop_web_answer(second_receipt, wrong_session_second)
    assert conflict_second["outcome"] == "conflict"
    assert conflict_second["reason"] == "session_mismatch"
    assert store.load_turns("chat-a")[1]["web_session"]["id"] == "conv-abc-1"
    assert store.load_turns("chat-a")[1]["answer_md"] == "第二轮回答"

    # After clear (revision increments), late reconciliation from old revision must be rejected.
    clear_op = store.begin_clear_operation("chat-a", idempotency_key="clear-1")
    assert clear_op["revision"] == 2
    assert store.reconcile_desktop_web_answer(receipt, good_result)["outcome"] == "rejected"
    assert store.load_turns("chat-a") == []


def test_real_cdp_edge_cases_challenge_login_streaming_timeout_and_ambiguity():
    srv = _SimulatedChatGPTServer()
    try:
        q = "边界测试提问 [EDGE-900]"
        cf_url = srv.set_page(
            "/c/sess-cf",
            _conversation_html(
                "Just a moment...",
                "",
                extra_body='<div id="challenge-running">Checking if the site connection is secure...</div>',
            ),
        )
        login_url = srv.set_page(
            "/c/sess-login",
            _conversation_html(
                "ChatGPT",
                "",
                extra_body='<button data-testid="login-button">Log in</button>',
            ),
        )
        stuck_url = srv.set_page(
            "/c/sess-stuck",
            _conversation_html(
                "ChatGPT",
                f"""
                <article data-testid="conversation-turn-1">
                  <div data-message-author-role="user"><div class="whitespace-pre-wrap">{q}</div></div>
                </article>
                <article data-testid="conversation-turn-2">
                  <div data-message-author-role="assistant" data-is-streaming="true">
                    <div class="markdown result-streaming"><p>正在输出中...</p></div>
                  </div>
                </article>
                """,
                extra_body='<button data-testid="stop-button" aria-label="Stop generating">停止生成</button>',
            ),
        )
        ambiguous_url = srv.set_page(
            "/c/sess-dup",
            _conversation_html(
                "ChatGPT",
                f"""
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">{q}</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>第一次回答</p></div></div>
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">{q}</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>第二次回答</p></div></div>
                """,
            ),
        )
        mismatch_url = srv.set_page(
            "/c/sess-other",
            _conversation_html(
                "ChatGPT",
                """
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">完全不同的问题</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>无关回答</p></div></div>
                """,
            ),
        )

        with _isolated_cdp_chrome([cf_url, login_url, stuck_url, ambiguous_url, mismatch_url]) as cdp_url:
            base_receipt = {
                "chat_id": "chat-edge",
                "revision": 1,
                "device_id": "mc-desktop",
                "client_send_id": "edge-1",
                "turn_index": 0,
                "turn_id": "turn-edge-1",
            }
            origins = [srv.origin]

            cf_res = chatgpt_web_reader.read_chatgpt_web_answer(
                receipt=base_receipt, question=q, cdp_url=cdp_url, page_url=cf_url,
                allowed_origins=origins, timeout=5.0, poll_interval=0.1, stability_checks=1,
            )
            assert cf_res["status"] == "needs_manual_action"
            assert cf_res["reason"] == "cloudflare_challenge"

            login_res = chatgpt_web_reader.read_chatgpt_web_answer(
                receipt=base_receipt, question=q, cdp_url=cdp_url, page_url=login_url,
                allowed_origins=origins, timeout=5.0, poll_interval=0.1, stability_checks=1,
            )
            assert login_res["status"] == "needs_manual_action"
            assert login_res["reason"] == "login_required"

            stuck_res = chatgpt_web_reader.read_chatgpt_web_answer(
                receipt=base_receipt, question=q, cdp_url=cdp_url, page_url=stuck_url,
                allowed_origins=origins, timeout=1.2, poll_interval=0.15, stability_checks=2,
            )
            assert stuck_res["status"] == "pending_verification"
            assert stuck_res["reason"] == "still_streaming"

            dup_res = chatgpt_web_reader.read_chatgpt_web_answer(
                receipt=base_receipt, question=q, cdp_url=cdp_url, page_url=ambiguous_url,
                allowed_origins=origins, timeout=5.0, poll_interval=0.1, stability_checks=1,
            )
            assert dup_res["status"] == "unverified"
            assert dup_res["reason"] == "ambiguous_question"

            mismatch_res = chatgpt_web_reader.read_chatgpt_web_answer(
                receipt=base_receipt, question=q, cdp_url=cdp_url, page_url=mismatch_url,
                allowed_origins=origins, timeout=2.0, poll_interval=0.1, stability_checks=1,
            )
            assert mismatch_res["status"] == "unverified"
            assert mismatch_res["reason"] == "question_mismatch"

            # Verify no existing tabs were closed by read-only CDP calls.
            targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
            open_urls = {t.get("url") for t in targets if t.get("type") == "page"}
            for expected_url in (cf_url, login_url, stuck_url, ambiguous_url, mismatch_url):
                assert expected_url in open_urls
    finally:
        srv.close()


def test_desktop_wx_readback_streaming_switch_chat_preserve_focus_reopen_and_dedup(
    frame, monkeypatch, wait_for_wx
):
    # Explicitly disable local fixture test mode to verify real readback works without it,
    # and ordinary sending still preserves unconfigured draft protection.
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    notices = []
    monkeypatch.setattr(wx, "MessageBox", lambda text, *_: notices.append(text))

    frame.Show()
    choose(frame.tool_combo, "ChatGPT 网页版")
    chat_a = _new_chat(frame)
    frame.input_edit.SetValue("普通发送保留草稿")
    assert not frame._on_send_clicked(None)
    assert frame.input_edit.GetValue() == "普通发送保留草稿"
    assert not frame.chat_store.load_turns(chat_a)

    # Seed one pending desktop chatgpt_web turn (unknown) in isolated SQLite.
    question_1 = "请用多段 Markdown 输出项目说明 [READBACK-UNIQUE-01]"
    tail_1 = "MC_TAIL_MARKER_8F2A91"
    receipt_1 = frame.chat_store.admit_chatgpt_web_request(
        chat_id=chat_a,
        revision=1,
        device_id="mc-desktop",
        client_send_id="readback-send-1",
        text=question_1,
        settings={"model": "gpt-5", "effort": "high"},
        desktop=True,
    )
    frame._show_admitted_web_turn(receipt_1)
    wx.Yield()

    # Check context menu helper identifies the chatgpt_web/main turn.
    q_row = next(i for i, meta in enumerate(frame.answer_meta) if meta[0] == "question")
    assert frame._selected_chatgpt_web_readback_target(q_row) == (chat_a, 0)

    srv = _SimulatedChatGPTServer()
    try:
        # Initially streaming; finishes after 1.1s and renders rich Markdown (paragraphs, nested list, link, code).
        streaming_script = f"""
        <script>
          setTimeout(() => {{
            const msg = document.getElementById("assistant-msg");
            msg.removeAttribute("data-is-streaming");
            msg.innerHTML = {json.dumps(_build_rich_answer_html(tail_1))};
            const stopBtn = document.getElementById("stop-btn");
            if (stopBtn) stopBtn.remove();
          }}, 1100);
        </script>
        """
        page_1_url = srv.set_page(
            "/c/real-session-101",
            _conversation_html(
                "ChatGPT - Readback Test",
                f"""
                <article data-testid="conversation-turn-1">
                  <div data-message-author-role="user" data-message-id="u-1">
                    <div class="whitespace-pre-wrap">{question_1}</div>
                  </div>
                </article>
                <article data-testid="conversation-turn-2">
                  <div id="assistant-msg" data-message-author-role="assistant" data-message-id="a-1" data-is-streaming="true">
                    <div class="markdown result-streaming"><p>正在流式生成第一部分...</p></div>
                  </div>
                </article>
                """,
                extra_body='<button id="stop-btn" data-testid="stop-button" aria-label="Stop generating">停止</button>',
                script=streaming_script,
            ),
        )
        wrong_session_url = srv.set_page(
            "/c/wrong-session-999",
            _conversation_html(
                "ChatGPT - Wrong Session",
                """
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">续问第二轮 [READBACK-UNIQUE-02]</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>错会话回答</p></div></div>
                """,
            ),
        )

        with _isolated_cdp_chrome([page_1_url, wrong_session_url, "about:blank"]) as cdp_url:
            # Start background readback for chat A.
            started, err = frame._read_chatgpt_web_answer_for_turn(
                chat_a,
                0,
                cdp_url=cdp_url,
                page_url=page_1_url,
                timeout=20,
                allowed_origins=[srv.origin],
                poll_interval=0.2,
                stability_checks=2,
            )
            assert started and not err

            # Concurrent duplicate trigger for the same turn must be rejected cleanly.
            dup_started, _ = frame._read_chatgpt_web_answer_for_turn(
                chat_a, 0, cdp_url=cdp_url, page_url=page_1_url, allowed_origins=[srv.origin]
            )
            assert not dup_started

            # Immediately switch to chat B, type a draft, and keep keyboard focus in input_edit.
            chat_b = _new_chat(frame)
            assert chat_b != chat_a
            frame.input_edit.SetValue("聊天B正在编辑的草稿")
            frame.input_edit.SetFocus()
            wx.Yield()

            peer = ChatStore(frame.chat_store.db_path)
            wait_for_wx(
                lambda: peer.load_turns(chat_a)[0]["request_status"] == "done" and not frame._desktop_web_reads,
                "chat A web answer readback completed",
                timeout=30,
            )
            wx.Yield()

            # Chat B's active chat, draft, and keyboard focus must remain completely intact.
            assert frame.active_chat_id == chat_b
            assert frame.input_edit.GetValue() == "聊天B正在编辑的草稿"
            assert frame.input_edit.HasFocus()
            assert not peer.load_turns(chat_b)

            # Switch back to in-memory archived chat A directly WITHOUT calling _load_state():
            # _show_admitted_web_turn must have refreshed the in-memory archive in place.
            assert frame._show_history_chat(chat_a)
            wx.Yield()
            in_mem_turns_a = frame._get_view_turns()
            assert len(in_mem_turns_a) == 1
            assert tail_1 in in_mem_turns_a[0]["answer_md"]
            assert any("读取结果总览" in row for row in frame.answer_list.GetStrings())

            # Flush & reload state to simulate reopening history from SQLite.
            frame._flush_chat_state_save()
            frame._load_state()
            assert frame._show_history_chat(chat_a)
            turns_a = frame._get_view_turns()
            assert len(turns_a) == 1
            md = turns_a[0]["answer_md"]

            # Verify structured Markdown fidelity: paragraphs, heading, nested list, link, inline code, fenced code, tail marker.
            assert "## 读取结果总览" in md
            assert "**加粗**" in md and "*斜体*" in md and "`read_web_answer()`" in md
            assert "[规范文档](https://example.com/docs/spec)" in md
            assert "- 无序第一项" in md
            assert "    - 嵌套无序子项 A" in md
            assert "1. 有序步骤一" in md
            assert "> 引用段落：不得改写原文。" in md
            assert "```python\ndef greet(name: str) -> str:\n    return f\"hello {name}\"\n```" in md
            assert "复制代码" not in md
            assert tail_1 in md
            assert turns_a[0]["web_session"]["id"] == "real-session-101"
            assert turns_a[0]["confirmed_web_settings"]["confirmed"] is False

            # Verify answer list points to canonical turn and detail viewer displays full text.
            ans_row = next(i for i, meta in enumerate(frame.answer_meta) if meta[0] == "answer")
            frame.answer_list.SetSelection(ans_row)
            payload = frame._selected_answer_viewer_payload()
            assert payload is not None
            assert payload.answer_md == md
            assert payload.turn_id == peer.canonical_turn_id(chat_a, legacy_turn_index=0)

            shown = []

            def read_detail_dialog():
                dlg = frame._active_answer_text_viewer
                shown.append(dlg.text_ctrl.GetValue())
                dlg.EndModal(wx.ID_OK)

            wx.CallAfter(read_detail_dialog)
            assert frame._open_selected_answer_text_viewer()
            assert tail_1 in shown[0]
            assert "def greet(name: str)" in shown[0]

            # Database must contain exactly one turn/answer record for chat A.
            with sqlite3.connect(frame.chat_store.db_path) as conn:
                assert conn.execute("SELECT COUNT(*) FROM turns WHERE chat_id=?", (chat_a,)).fetchone()[0] == 1

            # Repeat readback on already-done turn: verifies consistency, no duplicate row, keeps original answer_at.
            orig_answer_at = peer.load_turns(chat_a)[0]["answer_at"]
            started_again, err_again = frame._read_chatgpt_web_answer_for_turn(
                chat_a,
                0,
                cdp_url=cdp_url,
                page_url=page_1_url,
                timeout=15,
                allowed_origins=[srv.origin],
                poll_interval=0.15,
                stability_checks=2,
            )
            assert started_again and not err_again
            wait_for_wx(lambda: not frame._desktop_web_reads, "idempotent repeat readback", timeout=20)
            wx.Yield()
            assert "一致" in frame.GetStatusBar().GetStatusText()
            assert len(peer.load_turns(chat_a)) == 1
            assert peer.load_turns(chat_a)[0]["answer_at"] == orig_answer_at

            # Turn 2 targeting a mismatched session ID must be refused and remain unknown.
            frame.chat_store.admit_chatgpt_web_request(
                chat_id=chat_a,
                revision=1,
                device_id="mc-desktop",
                client_send_id="readback-send-2",
                text="续问第二轮 [READBACK-UNIQUE-02]",
                settings={"model": "gpt-5", "effort": "high"},
                desktop=True,
            )
            started_2, _ = frame._read_chatgpt_web_answer_for_turn(
                chat_a,
                1,
                cdp_url=cdp_url,
                page_url=wrong_session_url,
                timeout=10,
                allowed_origins=[srv.origin],
                poll_interval=0.15,
                stability_checks=1,
            )
            assert started_2
            wait_for_wx(lambda: not frame._desktop_web_reads, "mismatched session rejected", timeout=15)
            wx.Yield()
            assert peer.load_turns(chat_a)[1]["request_status"] == "unknown"
            assert peer.load_turns(chat_a)[1]["answer_md"] == ""

            # Verify unrelated tab in Chrome was never closed.
            targets = chatgpt_web_reader.cdp_http_json(cdp_url, "/json/list")
            assert any(t.get("url") == "about:blank" for t in targets if t.get("type") == "page")
            assert not notices
    finally:
        srv.close()


def test_desktop_wx_readback_conflict_and_clear_fencing(frame, monkeypatch, wait_for_wx):
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    frame.Show()
    choose(frame.tool_combo, "ChatGPT 网页版")
    chat_id = _new_chat(frame)
    q = "冲突与清空测试 [FENCE-01]"
    receipt = frame.chat_store.admit_chatgpt_web_request(
        chat_id=chat_id,
        revision=1,
        device_id="mc-desktop",
        client_send_id="fence-send-1",
        text=q,
        settings={"model": "gpt-5", "effort": "low"},
        desktop=True,
    )
    frame._show_admitted_web_turn(receipt)
    frame.input_edit.SetFocus()
    wx.Yield()

    srv = _SimulatedChatGPTServer()
    try:
        orig_url = srv.set_page(
            "/c/sess-fence-1",
            _conversation_html(
                "ChatGPT",
                f"""
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">{q}</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>原始正文 V1</p></div></div>
                """,
            ),
        )
        mutated_url = srv.set_page(
            "/c/sess-fence-2",
            _conversation_html(
                "ChatGPT",
                f"""
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">{q}</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>被改写的正文 V2</p></div></div>
                """,
            ),
        )
        delayed_url = srv.set_page(
            "/c/sess-fence-clear",
            _conversation_html(
                "ChatGPT",
                f"""
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">清空前的提问 [FENCE-CLEAR]</div></div>
                <div id="delayed-ans" data-message-author-role="assistant" data-is-streaming="true">
                  <div class="markdown result-streaming"><p>生成中...</p></div>
                </div>
                """,
                extra_body='<button id="stop-c" data-testid="stop-button">停止</button>',
                script="""
                <script>
                  setTimeout(() => {
                    const el = document.getElementById("delayed-ans");
                    el.removeAttribute("data-is-streaming");
                    el.innerHTML = '<div class="markdown"><p>迟到的旧代次回答</p></div>';
                    const b = document.getElementById("stop-c");
                    if (b) b.remove();
                  }, 1200);
                </script>
                """,
            ),
        )

        with _isolated_cdp_chrome([orig_url, mutated_url, delayed_url]) as cdp_url:
            peer = ChatStore(frame.chat_store.db_path)

            # 1. Read while visible: updates answer list in place without stealing focus from input_edit.
            started, _ = frame._read_chatgpt_web_answer_for_turn(
                chat_id, 0, cdp_url=cdp_url, page_url=orig_url, timeout=15,
                allowed_origins=[srv.origin], poll_interval=0.15, stability_checks=2,
            )
            assert started
            wait_for_wx(lambda: not frame._desktop_web_reads, "first readback done", timeout=20)
            wx.Yield()
            assert peer.load_turns(chat_id)[0]["answer_md"] == "原始正文 V1"
            assert any("原始正文 V1" in row for row in frame.answer_list.GetStrings())
            assert frame.input_edit.HasFocus()

            # 2. Repeat readback against conflicting content/session reports conflict and preserves original.
            started_c, _ = frame._read_chatgpt_web_answer_for_turn(
                chat_id, 0, cdp_url=cdp_url, page_url=mutated_url, timeout=15,
                allowed_origins=[srv.origin], poll_interval=0.15, stability_checks=2,
            )
            assert started_c
            wait_for_wx(lambda: not frame._desktop_web_reads, "conflict readback done", timeout=20)
            wx.Yield()
            assert "不一致" in frame.GetStatusBar().GetStatusText()
            assert peer.load_turns(chat_id)[0]["answer_md"] == "原始正文 V1"
            assert peer.load_turns(chat_id)[0]["web_session"]["id"] == "sess-fence-1"

            # 3. Clear chat while readback is in flight: late result is rejected, does not revive
            # cleared turns, and does not pollute the new generation's status bar.
            chat_clear = _new_chat(frame)
            clear_receipt = frame.chat_store.admit_chatgpt_web_request(
                chat_id=chat_clear,
                revision=1,
                device_id="mc-desktop",
                client_send_id="fence-clear-1",
                text="清空前的提问 [FENCE-CLEAR]",
                settings={"model": "gpt-5", "effort": "low"},
                desktop=True,
            )
            frame._show_admitted_web_turn(clear_receipt)
            wx.Yield()
            started_late, _ = frame._read_chatgpt_web_answer_for_turn(
                chat_clear, 0, cdp_url=cdp_url, page_url=delayed_url, timeout=15,
                allowed_origins=[srv.origin], poll_interval=0.2, stability_checks=2,
            )
            assert started_late
            clear_op = peer.begin_clear_operation(chat_clear, idempotency_key="clear-in-flight")
            assert clear_op["revision"] == 2
            frame.SetStatusText("新代次状态保持不变")
            wait_for_wx(lambda: not frame._desktop_web_reads, "late readback finished", timeout=20)
            wx.Yield()
            assert peer.load_turns(chat_clear) == []
            assert frame.GetStatusBar().GetStatusText() == "新代次状态保持不变"
    finally:
        srv.close()


def test_real_cdp_auto_discovery_mixed_gates_hidden_turnstile_and_complex_markdown():
    srv = _SimulatedChatGPTServer()
    try:
        q_auto = "无参自动发现与复杂排版测试 [AUTO-MD-01]"
        q_dup = "多标签页重复问题 [DUP-TAB-02]"

        cf_url = srv.set_page(
            "/c/sess-mixed-cf",
            _conversation_html(
                "Just a moment...",
                "",
                extra_body='<div id="challenge-running">Checking if the site connection is secure...</div>',
            ),
        )
        login_url = srv.set_page(
            "/c/sess-mixed-login",
            _conversation_html(
                "ChatGPT",
                "",
                extra_body='<button data-testid="login-button">Log in</button>',
            ),
        )
        old_mismatch_url = srv.set_page(
            "/c/sess-old-unrelated",
            _conversation_html(
                "ChatGPT",
                """
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">旧会话中的其他问题</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>旧回答</p></div></div>
                """,
            ),
        )

        # Case A: Mixed Cloudflare + Login tabs with no page_url -> immediate needs_manual_action (no timeout wait).
        with _isolated_cdp_chrome([cf_url, login_url]) as cdp_url:
            t0 = time.monotonic()
            res = chatgpt_web_reader.read_chatgpt_web_answer(
                receipt=None,
                question=q_auto,
                cdp_url=cdp_url,
                allowed_origins=[srv.origin],
                timeout=8.0,
                poll_interval=0.2,
                stability_checks=1,
            )
            elapsed = time.monotonic() - t0
            assert res["status"] == "needs_manual_action"
            assert res["reason"] == "cloudflare_challenge"
            assert elapsed < 4.0

        # Case B: Unrelated old session tab + Login tab -> immediate login_required (not masked by question_mismatch).
        with _isolated_cdp_chrome([old_mismatch_url, login_url]) as cdp_url:
            res = chatgpt_web_reader.read_chatgpt_web_answer(
                receipt=None,
                question=q_auto,
                cdp_url=cdp_url,
                allowed_origins=[srv.origin],
                timeout=8.0,
                poll_interval=0.2,
                stability_checks=1,
            )
            assert res["status"] == "needs_manual_action"
            assert res["reason"] == "login_required"

        # Case C: Auto-discovery (no page_url) + hidden Turnstile input/iframe on normal logged-in chat
        # + complex DOM -> Markdown edges + multi-tab ambiguous_session.
        complex_md_html = """
        <div class="markdown prose">
          <p>Hello<strong> world </strong>again and use <em>fast </em>mode with old<del> value </del>new.</p>
          <p>Links: <a href="https://en.wikipedia.org/wiki/Python_(programming_language)">Python Wiki</a> and <a href="/docs/guide">相对指南</a>.</p>
          <pre data-language="python"><div data-testid="code-header"><span>python</span><button data-testid="copy-code-button">复制代码</button></div><button>Copy</button>def raw_pre():
    return 42
</pre>
          <ul>
            <li>父列表项
              <div>
                <ul>
                  <li>包装嵌套子项 A</li>
                  <li>包装嵌套子项 B</li>
                </ul>
              </div>
            </li>
            <li>含代码块与空行的列表项
              <pre><code class="language-python">x = 1


y = 2
</code></pre>
            </li>
          </ul>
          <table>
            <thead><tr><th>字段</th><th>说明</th></tr></thead>
            <tbody>
              <tr><td>status</td><td>ok | fail</td></tr>
              <tr><td>count</td><td>2</td></tr>
            </tbody>
          </table>
        </div>
        """
        hidden_turnstile_page = srv.set_page(
            "/c/sess-auto-target",
            _conversation_html(
                "ChatGPT - 安全验证讨论",
                f"""
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">{q_auto}</div></div>
                <div data-message-author-role="assistant">{complex_md_html}</div>
                """,
                extra_body=(
                    '<input type="hidden" name="cf-turnstile-response" value="tok">'
                    '<iframe src="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile" style="display:none"></iframe>'
                    '<iframe src="https://challenges.cloudflare.com/turnstile-zero" style="width:0;height:0;border:0"></iframe>'
                ),
            ),
        )
        dup_tab_1 = srv.set_page(
            "/c/sess-dup-a",
            _conversation_html(
                "ChatGPT",
                f"""
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">{q_dup}</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>回答 A</p></div></div>
                """,
            ),
        )
        dup_tab_2 = srv.set_page(
            "/c/sess-dup-b",
            _conversation_html(
                "ChatGPT",
                f"""
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">{q_dup}</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>回答 B</p></div></div>
                """,
            ),
        )

        with _isolated_cdp_chrome([old_mismatch_url, hidden_turnstile_page, dup_tab_1, dup_tab_2]) as cdp_url:
            # Auto-discovery without page_url finds sess-auto-target and is NOT blocked by hidden Turnstile.
            auto_res = chatgpt_web_reader.read_chatgpt_web_answer(
                receipt=None,
                question=q_auto,
                cdp_url=cdp_url,
                allowed_origins=[srv.origin],
                timeout=10.0,
                poll_interval=0.1,
                stability_checks=2,
            )
            assert auto_res["status"] == "ok", auto_res
            assert auto_res["session"]["id"] == "sess-auto-target"
            md = auto_res["answer"]

            # Inline boundary spaces preserved.
            assert "Hello **world** again" in md
            assert "use *fast* mode" in md
            assert "old ~~value~~ new." in md
            # Parenthesized URL escaped and relative URL resolved against page origin.
            assert "[Python Wiki](https://en.wikipedia.org/wiki/Python_%28programming_language%29)" in md
            assert f"[相对指南]({srv.origin}/docs/guide)" in md
            # <pre> without <code> excludes button chrome noise.
            assert "```python\ndef raw_pre():\n    return 42\n```" in md
            assert "复制代码" not in md
            assert "Copy" not in md
            # Wrapped nested list <div><ul> properly indented.
            assert "- 父列表项\n    - 包装嵌套子项 A\n    - 包装嵌套子项 B" in md
            # Code block inside list preserves consecutive blank lines.
            assert "    ```python\n    x = 1\n\n\n    y = 2\n    ```" in md
            # Table rendered with escaped pipe.
            assert "| 字段 | 说明 |" in md
            assert "| --- | --- |" in md
            assert "| status | ok \\| fail |" in md
            assert "| count | 2 |" in md

            # Multi-tab duplicate question without page_url or expected_session_id -> ambiguous_session.
            amb_res = chatgpt_web_reader.read_chatgpt_web_answer(
                receipt=None,
                question=q_dup,
                cdp_url=cdp_url,
                allowed_origins=[srv.origin],
                timeout=5.0,
                poll_interval=0.1,
                stability_checks=1,
            )
            assert amb_res["status"] == "unverified"
            assert amb_res["reason"] == "ambiguous_session"
    finally:
        srv.close()


def test_reader_final_sample_convergence_and_deadline_budget(monkeypatch):
    # 1. Tight window (timeout=0.5, poll_interval=0.4, stability_checks=2): even when sleeping
    # reaches deadline after sample 1, a final sample still runs and converges to ok.
    clock = {"t": 100.0}

    def fake_monotonic():
        return clock["t"]

    def fake_sleep(seconds):
        clock["t"] += max(0.0, seconds)

    inspect_calls = []

    def fake_inspect(_ws, _port, _deadline):
        inspect_calls.append(clock["t"])
        clock["t"] += 0.12  # sample 1 ends at 100.12; sleep(0.38) reaches deadline 100.50
        return {
            "url": "https://chatgpt.com/c/sess-tight",
            "title": "ChatGPT",
            "readyState": "complete",
            "cloudflareChallenge": False,
            "loginRequired": False,
            "isStreaming": False,
            "hasStopButton": False,
            "conversationIdAttr": "sess-tight",
            "messages": [
                {"role": "user", "text": "短窗口问题", "markdown": "", "streaming": False},
                {"role": "assistant", "text": "", "markdown": "收敛回答", "streaming": False},
            ],
        }

    monkeypatch.setattr(chatgpt_web_reader.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(chatgpt_web_reader.time, "sleep", fake_sleep)
    monkeypatch.setattr(
        chatgpt_web_reader,
        "cdp_http_json",
        lambda *_a, **_kw: [
            {"type": "page", "url": "https://chatgpt.com/c/sess-tight", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/page/1"}
        ],
    )
    monkeypatch.setattr(chatgpt_web_reader, "_inspect_target", fake_inspect)

    res = chatgpt_web_reader.read_chatgpt_web_answer(
        receipt=None,
        question="短窗口问题",
        cdp_url="http://127.0.0.1:9222",
        timeout=0.5,
        poll_interval=0.4,
        stability_checks=2,
    )
    assert res["status"] == "ok"
    assert res["answer"] == "收敛回答"
    assert len(inspect_calls) == 2

    # 2. Multiple hanging candidate tabs must respect deadline without exceeding timeout budget.
    clock["t"] = 200.0
    connect_timeouts = []

    def fake_connect(_ws, _port, *, timeout=5.0):
        connect_timeouts.append(timeout)
        clock["t"] += timeout
        raise TimeoutError("simulated connect hang")

    monkeypatch.setattr(chatgpt_web_reader, "cdp_connect", fake_connect)
    monkeypatch.undo()
    monkeypatch.setattr(chatgpt_web_reader.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(chatgpt_web_reader.time, "sleep", fake_sleep)
    monkeypatch.setattr(chatgpt_web_reader, "cdp_connect", fake_connect)
    monkeypatch.setattr(
        chatgpt_web_reader,
        "cdp_http_json",
        lambda *_a, **_kw: [
            {"type": "page", "url": f"https://chatgpt.com/c/hang-{i}", "webSocketDebuggerUrl": f"ws://127.0.0.1:9222/page/{i}"}
            for i in range(4)
        ],
    )

    res_hang = chatgpt_web_reader.read_chatgpt_web_answer(
        receipt=None,
        question="挂起测试",
        cdp_url="http://127.0.0.1:9222",
        timeout=0.6,
        poll_interval=0.2,
        stability_checks=2,
    )
    assert res_hang["status"] == "unverified"
    assert res_hang["reason"] == "page_inspect_failed"
    assert len(connect_timeouts) == 1
    assert connect_timeouts[0] <= 0.61


def test_desktop_wx_repeat_turn0_no_page_url_guards_menu_retry_and_worker_cleanup(
    frame, monkeypatch, wait_for_wx
):
    monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    frame.Show()
    choose(frame.tool_combo, "ChatGPT 网页版")
    chat_id = _new_chat(frame)
    q0 = "第0轮无page_url重复读取 [TURN0-LOCK]"
    receipt = frame.chat_store.admit_chatgpt_web_request(
        chat_id=chat_id,
        revision=1,
        device_id="mc-desktop",
        client_send_id="turn0-lock-1",
        text=q0,
        settings={"model": "gpt-5", "effort": "high"},
        desktop=True,
    )
    frame._show_admitted_web_turn(receipt)
    wx.Yield()

    # 1. Context menu binds to menu (not ChatFrame), destroys menu on PopupMenu error, and honors deferred navigation guard.
    q_row = next(i for i, meta in enumerate(frame.answer_meta) if meta[0] == "question")
    frame.answer_list.SetSelection(q_row)
    frame._chat_navigation_answer_rows_deferred = True
    assert frame._selected_chatgpt_web_readback_target(q_row) is None
    frame._chat_navigation_answer_rows_deferred = False
    assert frame._selected_chatgpt_web_readback_target(q_row) == (chat_id, 0)

    frame_bind_calls = []
    orig_frame_bind = frame.Bind
    monkeypatch.setattr(frame, "Bind", lambda *a, **kw: (frame_bind_calls.append((a, kw)), orig_frame_bind(*a, **kw))[1])
    destroyed_menus = []
    orig_menu_destroy = wx.Menu.Destroy

    def tracked_destroy(menu_self):
        destroyed_menus.append(menu_self)
        return orig_menu_destroy(menu_self)

    monkeypatch.setattr(wx.Menu, "Destroy", tracked_destroy)
    captured_menus = []

    def fake_popup(menu):
        captured_menus.append(menu)
        labels = [item.GetItemLabelText() for item in menu.GetMenuItems()]
        assert "从 ChatGPT 网页读取回答" in labels
        raise RuntimeError("abort popup")

    monkeypatch.setattr(frame, "PopupMenu", fake_popup)
    with pytest.raises(RuntimeError, match="abort popup"):
        frame._show_answer_menu()
    assert not frame_bind_calls
    assert len(captured_menus) == 1
    assert captured_menus[0] in destroyed_menus

    # Verify clicking the menu-bound readback item dispatches to _read_chatgpt_web_answer_for_turn.
    menu_dispatched = []
    orig_read_method = frame._read_chatgpt_web_answer_for_turn
    monkeypatch.setattr(
        frame,
        "_read_chatgpt_web_answer_for_turn",
        lambda cid, tidx, **kw: (menu_dispatched.append((cid, tidx)), (True, ""))[1],
    )

    def fake_popup_click(menu):
        read_item = next(item for item in menu.GetMenuItems() if item.GetItemLabelText() == "从 ChatGPT 网页读取回答")
        evt = wx.CommandEvent(wx.wxEVT_MENU, read_item.GetId())
        assert menu.ProcessEvent(evt)
        return True

    monkeypatch.setattr(frame, "PopupMenu", fake_popup_click)
    frame._show_answer_menu()
    assert menu_dispatched == [(chat_id, 0)]
    assert not frame_bind_calls
    assert len(destroyed_menus) == 2
    monkeypatch.setattr(frame, "_read_chatgpt_web_answer_for_turn", orig_read_method)
    monkeypatch.setattr(wx.Menu, "Destroy", orig_menu_destroy)
    monkeypatch.setattr(frame, "Bind", orig_frame_bind)

    # 2. Entry guards: _closing, _clear_pending_for, and main-thread busy_timeout(0) lock rejection.
    frame._closing = True
    ok_closing, _ = frame._read_chatgpt_web_answer_for_turn(chat_id, 0)
    frame._closing = False
    assert not ok_closing
    assert not frame._desktop_web_workers

    pending_clear = getattr(frame, "_shortcut_clear_pending", None)
    if pending_clear is None:
        pending_clear = frame._shortcut_clear_pending = {}
    pending_clear[chat_id] = "clear-guard-1"
    ok_clear, _ = frame._read_chatgpt_web_answer_for_turn(chat_id, 0)
    pending_clear.pop(chat_id, None)
    assert not ok_clear
    assert not frame._desktop_web_workers

    busy_timeouts_seen = []
    orig_busy_timeout = frame.chat_store.busy_timeout

    @contextlib.contextmanager
    def tracked_busy_timeout(seconds):
        busy_timeouts_seen.append(seconds)
        with orig_busy_timeout(seconds):
            yield

    monkeypatch.setattr(frame.chat_store, "busy_timeout", tracked_busy_timeout)
    blocker = sqlite3.connect(frame.chat_store.db_path, timeout=5.0, isolation_level=None)
    try:
        blocker.execute("PRAGMA locking_mode=EXCLUSIVE")
        blocker.execute("BEGIN EXCLUSIVE")
        blocker.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('__lock_test__', '1')")
        t0 = time.monotonic()
        ok_locked, msg_locked = frame._read_chatgpt_web_answer_for_turn(chat_id, 0)
        elapsed = time.monotonic() - t0
        assert not ok_locked
        assert "回执" in msg_locked
        assert elapsed < 1.0
        assert 0 in busy_timeouts_seen
        assert not frame._desktop_web_workers
    finally:
        try:
            blocker.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        try:
            blocker.execute("PRAGMA locking_mode=NORMAL")
            blocker.execute("SELECT 1").fetchall()
        except sqlite3.Error:
            pass
        blocker.close()
        monkeypatch.setattr(frame.chat_store, "busy_timeout", orig_busy_timeout)

    # 3. Worker process cleanup on close(): real DesktopWebReadWorker terminates cleanly with no orphan.
    real_worker = web_chat_worker.DesktopWebReadWorker(timeout=20)
    frame._desktop_web_workers.add(real_worker)
    try:
        assert real_worker.wait_ready()
        assert real_worker.process.poll() is None
    finally:
        for tracked in list(frame._desktop_web_workers):
            frame._desktop_web_workers.discard(tracked)
            tracked.close()
    assert real_worker.process.poll() is not None
    assert not frame._desktop_web_workers

    # 4. SQLite write-lock retry during background reconcile + repeat readback of turn 0 WITHOUT page_url
    # when Chrome has two tabs containing the same question.
    srv = _SimulatedChatGPTServer()
    try:
        sess_orig_url = srv.set_page(
            "/c/sess-turn0-orig",
            _conversation_html(
                "ChatGPT",
                f"""
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">{q0}</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>第0轮原始回答</p></div></div>
                """,
            ),
        )
        sess_clone_url = srv.set_page(
            "/c/sess-turn0-clone",
            _conversation_html(
                "ChatGPT",
                f"""
                <div data-message-author-role="user"><div class="whitespace-pre-wrap">{q0}</div></div>
                <div data-message-author-role="assistant"><div class="markdown"><p>另一个标签页的同名回答</p></div></div>
                """,
            ),
        )
        with _isolated_cdp_chrome([sess_orig_url, sess_clone_url]) as cdp_url:
            orig_reconcile = frame.chat_store.reconcile_desktop_web_answer
            busy_attempts = {"count": 0}

            def flaky_reconcile(*args, **kwargs):
                if busy_attempts["count"] < 2:
                    busy_attempts["count"] += 1
                    err = sqlite3.OperationalError("database is locked")
                    err.sqlite_errorcode = sqlite3.SQLITE_BUSY
                    raise err
                return orig_reconcile(*args, **kwargs)

            monkeypatch.setattr(frame.chat_store, "reconcile_desktop_web_answer", flaky_reconcile)
            started_first, err_first = frame._read_chatgpt_web_answer_for_turn(
                chat_id,
                0,
                cdp_url=cdp_url,
                page_url=sess_orig_url,
                timeout=15,
                allowed_origins=[srv.origin],
                poll_interval=0.1,
                stability_checks=1,
            )
            assert started_first and not err_first
            wait_for_wx(lambda: not frame._desktop_web_reads, "retry reconcile completed", timeout=20)
            wx.Yield()
            assert busy_attempts["count"] == 2
            assert frame.chat_store.load_turns(chat_id)[0]["request_status"] == "done"
            assert frame.chat_store.load_turns(chat_id)[0]["web_session"]["id"] == "sess-turn0-orig"
            monkeypatch.setattr(frame.chat_store, "reconcile_desktop_web_answer", orig_reconcile)

            # Repeat readback WITHOUT page_url: uses saved web_session.id ("sess-turn0-orig") to lock
            # original session despite the second tab having the same question -> already_saved (not ambiguous_session).
            started_repeat, err_repeat = frame._read_chatgpt_web_answer_for_turn(
                chat_id,
                0,
                cdp_url=cdp_url,
                timeout=15,
                allowed_origins=[srv.origin],
                poll_interval=0.1,
                stability_checks=1,
            )
            assert started_repeat and not err_repeat
            wait_for_wx(lambda: not frame._desktop_web_reads, "turn0 no-page-url repeat", timeout=20)
            wx.Yield()
            assert "一致" in frame.GetStatusBar().GetStatusText()
            assert len(frame.chat_store.load_turns(chat_id)) == 1
    finally:
        srv.close()
