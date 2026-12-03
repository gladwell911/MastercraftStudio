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

    allowed = chatgpt_web_reader.validate_allowed_origins(["http://127.0.0.1:18080"])
    assert chatgpt_web_reader.is_allowed_page_url("https://chatgpt.com/c/abc-123", allowed)
    assert chatgpt_web_reader.is_allowed_page_url("http://127.0.0.1:18080/c/abc-123", allowed)
    assert not chatgpt_web_reader.is_allowed_page_url("http://chatgpt.com/c/abc-123", allowed)
    assert not chatgpt_web_reader.is_allowed_page_url("https://example.com/c/abc-123", allowed)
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

    right_session_second = dict(
        wrong_session_second,
        session=dict(wrong_session_second["session"], id="conv-abc-1"),
    )
    assert store.reconcile_desktop_web_answer(second_receipt, right_session_second)["outcome"] == "saved"
    assert len(store.load_turns("chat-a")) == 2
    assert store.load_turns("chat-a")[1]["request_status"] == "done"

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

            # 3. Clear chat while readback is in flight: late result is rejected and does not revive cleared turns.
            chat_clear = _new_chat(frame)
            frame.chat_store.admit_chatgpt_web_request(
                chat_id=chat_clear,
                revision=1,
                device_id="mc-desktop",
                client_send_id="fence-clear-1",
                text="清空前的提问 [FENCE-CLEAR]",
                settings={"model": "gpt-5", "effort": "low"},
                desktop=True,
            )
            started_late, _ = frame._read_chatgpt_web_answer_for_turn(
                chat_clear, 0, cdp_url=cdp_url, page_url=delayed_url, timeout=15,
                allowed_origins=[srv.origin], poll_interval=0.2, stability_checks=2,
            )
            assert started_late
            clear_op = peer.begin_clear_operation(chat_clear, idempotency_key="clear-in-flight")
            assert clear_op["revision"] == 2
            wait_for_wx(lambda: not frame._desktop_web_reads, "late readback finished", timeout=20)
            wx.Yield()
            assert peer.load_turns(chat_clear) == []
    finally:
        srv.close()
