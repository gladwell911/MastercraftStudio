import threading
import time
from types import SimpleNamespace
from pathlib import Path

import codex_client
import json
import pytest


def test_native_usage_reads_latest_complete_owned_record(tmp_path, monkeypatch):
    path = tmp_path / "rollout.jsonl"
    def record(last, total):
        return {"type": "event_msg", "timestamp": "2026-09-30T01:00:00Z", "payload": {
            "type": "token_count", "info": {"last_token_usage": {"total_tokens": last},
            "total_token_usage": {"total_tokens": total}, "model_context_window": 1000}}}
    rows = [{"type": "session_meta", "payload": {"id": "native"}}, record(300, 800), record(120, 900)]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n" + json.dumps(record(999, 9999)), encoding="utf-8")
    client = codex_client.CodexAppServerClient()
    calls = []
    monkeypatch.setattr(client, "read_thread", lambda thread_id, include_turns: calls.append((thread_id, include_turns)) or {"thread": {"id": "native", "path": str(path)}})
    result = client.read_native_usage("native")
    assert calls == [("native", False)]
    assert result["context_usage"]["used_tokens"] == 120
    assert result["context_usage"]["context_window"] == 1000
    assert result["session_total_tokens"] == 900
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": "other"}}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="session identity"):
        client.read_native_usage("native")


def test_native_usage_missing_and_bounded_malformed_tail(tmp_path, monkeypatch):
    client = codex_client.CodexAppServerClient()
    monkeypatch.setattr(client, "read_thread", lambda *_a, **_k: {"thread": {"id": "native"}})
    assert client.read_native_usage("native") == {}
    path = tmp_path / "rollout.jsonl"
    header = json.dumps({"type": "session_meta", "payload": {"id": "native"}}) + "\n"
    record = {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 900}}}}
    path.write_text(header + json.dumps(record) + "\n" + "broken\n" * 200000, encoding="utf-8")
    monkeypatch.setattr(client, "read_thread", lambda *_a, **_k: {"thread": {"id": "native", "path": str(path)}})
    assert client.read_native_usage("native")["session_total_tokens"] == 900
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")
    result = client.read_native_usage("native")
    assert result["context_usage"] is None
    assert result["session_total_tokens"] == 900


def test_native_usage_skips_nonobject_json_and_reports_scan_limit(tmp_path, monkeypatch):
    client = codex_client.CodexAppServerClient()
    path = tmp_path / "rollout.jsonl"
    header = json.dumps({"type": "session_meta", "payload": {"id": "native"}}) + "\n"
    record = {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 900}}}}
    path.write_text(header + json.dumps(record) + "\nnull\n[]\n\"bad\"\n", encoding="utf-8")
    monkeypatch.setattr(client, "read_thread", lambda *_a, **_k: {"thread": {"id": "native", "path": str(path)}})
    assert client.read_native_usage("native")["session_total_tokens"] == 900
    with path.open("a", encoding="utf-8") as stream:
        stream.write("x" * (9 * 1048576))
    with pytest.raises(ValueError, match="scan limit"):
        client.read_native_usage("native")


class _BrokenAppServerStdin:
    def write(self, _text):
        raise BrokenPipeError("closed app-server pipe")

    def flush(self):
        raise AssertionError("flush must not run after failed write")


def test_codex_model_helper():
    assert codex_client.is_codex_model("codex/main")
    assert codex_client.is_codex_model("codex/gpt-5.4-medium")
    assert not codex_client.is_codex_model("openai/gpt-5.2")


def test_app_server_broken_pipe_reports_exit_code_and_stderr_tail():
    client = codex_client.CodexAppServerClient()
    client._proc = SimpleNamespace(stdin=_BrokenAppServerStdin(), poll=lambda: 17)
    client._stderr_tail.append("authentication expired")

    try:
        client._send_json({"method": "initialized"})
    except RuntimeError as exc:
        text = str(exc)
    else:
        raise AssertionError("closed app-server pipe must be reported as a RuntimeError")

    assert "exit code 17" in text
    assert "authentication expired" in text


def test_codex_model_config_helpers():
    assert codex_client.codex_cli_config_for_model("codex/gpt-5.4-medium") == {
        "model": "gpt-5.4",
        "model_reasoning_effort": "medium",
    }
    assert codex_client.codex_cli_config_for_model("codex/gpt-5.3-codex-spark-high") == {
        "model": "gpt-5.3-codex-spark",
        "model_reasoning_effort": "high",
    }
    assert codex_client.codex_model_label_for_model("codex/gpt-5.4-medium") == "gpt-5.4 medium"
    assert codex_client.codex_model_label_for_model("codex/main") == ""


def test_read_codex_cli_model_label_reads_model_and_effort(tmp_path):
    codex_home = tmp_path / ".codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-5.5"\nmodel_reasoning_effort = "medium"\n', encoding="utf-8")

    assert codex_client.read_codex_cli_model_label(str(tmp_path)) == "gpt-5.5 medium"


def test_read_codex_cli_model_label_without_effort_returns_model(tmp_path):
    codex_home = tmp_path / ".codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-5.4"\n', encoding="utf-8")

    assert codex_client.read_codex_cli_model_label(str(tmp_path)) == "gpt-5.4"


def test_codex_client_start_turn_sends_request_and_returns_result(monkeypatch):
    client = codex_client.CodexAppServerClient()
    sent = []
    seen = {}
    monkeypatch.setattr(client, "_ensure_started", lambda: None)
    monkeypatch.setattr(client, "_send_json", lambda payload: sent.append(payload))

    def _reply():
        time.sleep(0.01)
        client._handle_message({"id": 1, "result": {"turn": {"id": "turn-1"}}})

    threading.Thread(target=_reply, daemon=True).start()
    original_request = client._request_internal

    def _capture_request(method, params=None, timeout=None):
        seen["timeout"] = timeout
        return original_request(method, params=params, timeout=timeout)

    monkeypatch.setattr(client, "_request_internal", _capture_request)
    result = client.start_turn("thread-1", "hello")

    assert result["turn"]["id"] == "turn-1"
    assert seen["timeout"] == codex_client.DEFAULT_CODEX_TURN_TIMEOUT
    assert sent == [
        {
            "id": 1,
            "method": "turn/start",
            "params": {
                "threadId": "thread-1",
                "input": [{"type": "text", "text": "hello"}],
                "serviceTier": None,
            },
        }
    ]


def test_codex_client_steer_turn_sends_expected_payload(monkeypatch):
    client = codex_client.CodexAppServerClient()
    sent = []
    seen = {}
    monkeypatch.setattr(client, "_ensure_started", lambda: None)
    monkeypatch.setattr(client, "_send_json", lambda payload: sent.append(payload))

    def _reply():
        time.sleep(0.01)
        client._handle_message({"id": 1, "result": {"turnId": "turn-1"}})

    threading.Thread(target=_reply, daemon=True).start()
    original_request = client._request_internal

    def _capture_request(method, params=None, timeout=None):
        seen["timeout"] = timeout
        return original_request(method, params=params, timeout=timeout)

    monkeypatch.setattr(client, "_request_internal", _capture_request)
    client.steer_turn("thread-1", "turn-1", "补充信息")

    assert sent[0]["method"] == "turn/steer"
    assert sent[0]["params"]["expectedTurnId"] == "turn-1"
    assert sent[0]["params"]["input"][0]["text"] == "补充信息"
    assert seen["timeout"] == codex_client.DEFAULT_CODEX_TURN_TIMEOUT


def test_codex_client_start_turn_items_sends_structured_input(monkeypatch):
    client = codex_client.CodexAppServerClient()
    sent = []
    monkeypatch.setattr(client, "_ensure_started", lambda: None)
    monkeypatch.setattr(client, "_send_json", lambda payload: sent.append(payload))

    def _reply():
        time.sleep(0.01)
        client._handle_message({"id": 1, "result": {"turn": {"id": "turn-structured"}}})

    threading.Thread(target=_reply, daemon=True).start()
    items = [
        {"type": "text", "text": "请查看图片"},
        {"type": "localImage", "path": r"C:\tmp\shot.png"},
    ]

    result = client.start_turn_items("thread-1", items)

    assert result["turn"]["id"] == "turn-structured"
    assert sent == [
        {
            "id": 1,
            "method": "turn/start",
            "params": {
                "threadId": "thread-1",
                "input": items,
                "serviceTier": None,
            },
        }
    ]


def test_codex_client_start_turn_items_sends_fast_service_tier(monkeypatch):
    client = codex_client.CodexAppServerClient()
    sent = []
    monkeypatch.setattr(client, "_ensure_started", lambda: None)
    monkeypatch.setattr(client, "_send_json", lambda payload: sent.append(payload))

    def _reply():
        time.sleep(0.01)
        client._handle_message({"id": 1, "result": {"turn": {"id": "turn-fast"}}})

    threading.Thread(target=_reply, daemon=True).start()

    result = client.start_turn_items("thread-1", [{"type": "text", "text": "hello"}], service_tier="fast")

    assert result["turn"]["id"] == "turn-fast"
    assert sent[0]["method"] == "turn/start"
    assert sent[0]["params"]["serviceTier"] == "fast"


def test_codex_client_thread_requests_send_service_tier(monkeypatch):
    client = codex_client.CodexAppServerClient()
    seen = []
    monkeypatch.setattr(client, "_ensure_started", lambda: None)

    def _request(method, params=None, timeout=None):
        seen.append((method, params, timeout))
        return {"thread": {"id": "thread-1"}}

    monkeypatch.setattr(client, "_request_internal", _request)

    client.start_thread(r"C:\code\mc", service_tier="fast")
    client.resume_thread("thread-1", service_tier="standard")

    assert seen[0][0] == "thread/start"
    assert seen[0][1]["serviceTier"] == "fast"
    assert seen[1][0] == "thread/resume"
    assert seen[1][1]["serviceTier"] is None


def test_codex_client_read_account_sends_refresh_token_flag(monkeypatch):
    client = codex_client.CodexAppServerClient()
    seen = {}
    monkeypatch.setattr(client, "_ensure_started", lambda: None)

    def _request(method, params=None, timeout=None):
        seen["method"] = method
        seen["params"] = params
        seen["timeout"] = timeout
        return {"account": {"type": "chatgpt"}}

    monkeypatch.setattr(client, "_request_internal", _request)

    assert client.read_account(refresh_token=True)["account"]["type"] == "chatgpt"
    assert seen == {"method": "account/read", "params": {"refreshToken": True}, "timeout": None}


def test_codex_client_read_rate_limits_sends_request(monkeypatch):
    client = codex_client.CodexAppServerClient()
    seen = {}
    monkeypatch.setattr(client, "_ensure_started", lambda: None)

    def _request(method, params=None, timeout=None):
        seen["method"] = method
        seen["params"] = params
        seen["timeout"] = timeout
        return {"rateLimits": {}}

    monkeypatch.setattr(client, "_request_internal", _request)

    assert client.read_rate_limits() == {"rateLimits": {}}
    assert seen == {"method": "account/rateLimits/read", "params": None, "timeout": None}


def test_codex_session_total_tokens_only_reads_authoritative_total():
    parser = codex_client.codex_session_total_tokens_from_payload
    assert parser({"tokenUsage": {"last": {"totalTokens": 9}, "total": {"totalTokens": 123}}}) == 123
    assert parser({"info": {"last_token_usage": {"total_tokens": 9},
                            "total_token_usage": {"total_tokens": 456}}}) == 456
    assert parser({"tokenUsage": {"last": {"totalTokens": 9}}}) is None
    assert parser({"tokenUsage": {"total": {"totalTokens": -1}}}) is None


def test_codex_client_compact_thread_sends_request(monkeypatch):
    client = codex_client.CodexAppServerClient()
    seen = {}
    monkeypatch.setattr(client, "_ensure_started", lambda: None)

    def _request(method, params=None, timeout=None):
        seen["method"] = method
        seen["params"] = params
        seen["timeout"] = timeout
        return {}

    monkeypatch.setattr(client, "_request_internal", _request)

    assert client.compact_thread("thread-1") == {}
    assert seen == {"method": "thread/compact/start", "params": {"threadId": "thread-1"}, "timeout": None}


def test_codex_client_interrupt_turn_sends_request(monkeypatch):
    client = codex_client.CodexAppServerClient()
    seen = {}
    monkeypatch.setattr(client, "_ensure_started", lambda: None)

    def _request(method, params=None, timeout=None):
        seen["method"] = method
        seen["params"] = params
        seen["timeout"] = timeout
        return {}

    monkeypatch.setattr(client, "_request_internal", _request)

    assert client.interrupt_turn("thread-1", "turn-1") == {}
    assert seen == {
        "method": "turn/interrupt",
        "params": {"threadId": "thread-1", "turnId": "turn-1"},
        "timeout": None,
    }


def test_codex_client_maps_server_request_to_event():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "id": 9,
            "method": "item/tool/requestUserInput",
            "params": {"threadId": "th", "turnId": "tu", "questions": [{"id": "q1"}]},
        }
    )

    assert len(seen) == 1
    assert seen[0].type == "server_request"
    assert seen[0].request_id == 9
    assert seen[0].method == "item/tool/requestUserInput"
    assert seen[0].thread_id == "th"
    assert seen[0].turn_id == "tu"


def test_codex_client_maps_agent_message_delta_to_event():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": "th",
                "turnId": "tu",
                "itemId": "msg-1",
                "delta": "hello",
            },
        }
    )

    assert len(seen) == 1
    assert seen[0].type == "agent_message_delta"
    assert seen[0].text == "hello"


def test_codex_item_command_execution_normalizes_display_fields():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "item/completed",
            "params": {
                "threadId": "th",
                "turnId": "tu",
                "item": {
                    "id": "cmd-1",
                    "type": "commandExecution",
                    "title": "Run tests",
                    "command": "pytest -q",
                    "exitCode": 1,
                    "text": "pytest failed",
                },
            },
        }
    )

    assert len(seen) == 1
    assert seen[0].type == "item_completed"
    assert seen[0].status == "commandExecution"
    assert seen[0].title == "Run tests"
    assert seen[0].command == "pytest -q"
    assert seen[0].exit_code == 1
    assert seen[0].text == "pytest failed"
    assert seen[0].raw_text == "pytest failed"
    assert seen[0].display_kind == "command"
    assert seen[0].subtype == "commandExecution"


def test_completed_plan_is_a_public_final_for_live_and_reopened_codex_thread():
    from codex_history import _thread_history

    plan = {"id": "plan-1", "type": "plan", "text": "# Synthetic plan\nUse Yellow."}
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)
    params = {"threadId": "th", "turnId": "tu", "item": plan}
    client._handle_message({"method": "item/started", "params": params})
    client._handle_message({"method": "item/completed", "params": params})

    started, completed = seen
    assert started.phase != "final_answer"
    assert (completed.item_id, completed.phase, completed.text) == ("plan-1", "final_answer", plan["text"])

    turns, _ = _thread_history({"id": "th", "turns": [{
        "id": "tu", "status": "completed", "items": [
            {"id": "input-1", "type": "userMessage", "content": [{"type": "text", "text": "plan"}]},
            plan,
        ],
    }]}, "codex/main")
    final, = turns
    assert final["provider_message_id"] == "plan-1"
    assert final["answer_md"] == plan["text"]
    assert final["native_final_explicit"] is True


def test_codex_client_maps_collab_waiting_end_to_subagent_result_event():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "type": "event_msg",
            "payload": {
                "type": "collab_waiting_end",
                "sender_thread_id": "thread-1",
                "agent_statuses": [
                    {
                        "thread_id": "agent-1",
                        "agent_nickname": "Ada",
                        "agent_role": "worker",
                        "status": {"completed": "DONE\n\nsubagent result"},
                    }
                ],
            },
        }
    )

    assert len(seen) == 1
    event = seen[0]
    assert event.type == "subagent_result"
    assert event.thread_id == "thread-1"
    assert event.subtype == "collab_waiting_end"
    assert event.display_kind == "commentary"
    assert "Ada" in event.text
    assert "DONE\n\nsubagent result" in event.text


def test_codex_agent_message_delta_keeps_text_and_raw_text():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": "th",
                "turnId": "tu",
                "itemId": "msg-1",
                "delta": "hello",
            },
        }
    )

    assert len(seen) == 1
    assert seen[0].text == "hello"
    assert seen[0].raw_text == "hello"
    assert seen[0].display_kind == "commentary"
    assert seen[0].subtype == "agentMessageDelta"


def test_codex_file_change_generates_summary_when_text_missing():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "item/completed",
            "params": {
                "threadId": "th",
                "turnId": "tu",
                "item": {
                    "id": "file-1",
                    "type": "fileChange",
                    "path": "src/main.py",
                },
            },
        }
    )

    assert len(seen) == 1
    assert seen[0].type == "item_completed"
    assert seen[0].display_kind == "artifact"
    assert seen[0].subtype == "fileChange"
    assert seen[0].text == "Changed src/main.py"
    assert seen[0].raw_text == ""


def test_codex_plan_update_keeps_explanation_in_text_and_raw_text():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "turn/plan/updated",
            "params": {
                "threadId": "th",
                "turnId": "tu",
                "explanation": "Implement tests first.",
            },
        }
    )

    assert len(seen) == 1
    assert seen[0].type == "plan_updated"
    assert seen[0].text == "Implement tests first."
    assert seen[0].raw_text == "Implement tests first."
    assert seen[0].display_kind == "plan"
    assert seen[0].subtype == "turnPlanUpdated"


def test_codex_diff_update_keeps_diff_in_text_and_raw_text():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "turn/diff/updated",
            "params": {
                "threadId": "th",
                "turnId": "tu",
                "diff": "@@ -1 +1 @@\n-old\n+new\n",
            },
        }
    )

    assert len(seen) == 1
    assert seen[0].type == "diff_updated"
    assert seen[0].text == "@@ -1 +1 @@\n-old\n+new\n"
    assert seen[0].raw_text == "@@ -1 +1 @@\n-old\n+new\n"
    assert seen[0].display_kind == "artifact"
    assert seen[0].subtype == "turnDiffUpdated"


def test_codex_stderr_event_keeps_full_line_and_marks_error():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._emit_protocol_event("stderr", {"line": "fatal: bad object"}, {"method": "stderr"})

    assert len(seen) == 1
    assert seen[0].type == "stderr"
    assert seen[0].text == "fatal: bad object"
    assert seen[0].raw_text == "fatal: bad object"
    assert seen[0].display_kind == "error"
    assert seen[0].subtype == "stderr"


def test_codex_protocol_token_count_event_normalizes_usage():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "token_count",
            "params": {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "info": {
                    "total_token_usage": {"total_tokens": 44176},
                    "last_token_usage": {"total_tokens": 11891},
                    "model": "gpt-5-codex",
                },
            },
        }
    )

    assert seen[-1].type == "token_count"
    assert seen[-1].usage["used_tokens"] == 11891
    assert seen[-1].usage["context_window"] == 0
    assert seen[-1].usage["source"] == "codex"
    assert seen[-1].usage["exact"] is False
    assert seen[-1].usage["fresh"] is True
    assert seen[-1].usage["model"] == "gpt-5-codex"
    assert seen[-1].data["context_usage"] == seen[-1].usage
    assert seen[-1].data["session_total_tokens"] == 44176
    assert client.last_context_usage == seen[-1].usage


def test_codex_event_msg_token_count_payload_normalizes_usage():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"total_tokens": 68292},
                    "last_token_usage": {"total_tokens": 23096},
                    "model_context_window": 258400,
                },
            },
        }
    )

    assert seen[-1].type == "token_count"
    assert seen[-1].usage["used_tokens"] == 23096
    assert seen[-1].usage["context_window"] == 258400
    assert seen[-1].usage["source"] == "codex"
    assert seen[-1].data["context_usage"] == seen[-1].usage
    assert seen[-1].data["session_total_tokens"] == 68292
    assert client.last_context_usage == seen[-1].usage


def test_codex_token_count_uses_rate_limit_name_as_actual_model():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"total_tokens": 10503},
                    "model_context_window": 258400,
                },
                "rate_limits": {
                    "limit_id": "codex_bengalfox",
                    "limit_name": "GPT-5.3-Codex-Spark",
                },
            },
        }
    )

    assert seen[-1].usage["model"] == "GPT-5.3-Codex-Spark"


def test_codex_token_count_infers_actual_model_from_context_window_when_name_missing():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"total_tokens": 21673},
                    "model_context_window": 121600,
                },
                "rate_limits": {
                    "limit_id": "codex",
                    "limit_name": None,
                },
            },
        }
    )

    assert seen[-1].usage["context_window"] == 121600
    assert seen[-1].usage["model"] == "gpt-5.3-codex-spark"


def test_codex_protocol_namespaced_token_count_event_normalizes_usage():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "codex/event/token_count",
            "params": {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "info": {
                    "last_token_usage": {"total_tokens": 44176},
                    "model": "gpt-5-codex",
                },
            },
        }
    )

    assert seen[-1].type == "token_count"
    assert seen[-1].usage["used_tokens"] == 44176
    assert seen[-1].usage["source"] == "codex"
    assert "session_total_tokens" not in seen[-1].data
    assert client.last_context_usage == seen[-1].usage


def test_codex_thread_token_usage_updated_event_normalizes_usage():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": "thread-1",
                "tokenUsage": {
                    "total": {"totalTokens": 44176},
                    "last": {"totalTokens": 11891},
                    "modelContextWindow": 258400,
                },
            },
        }
    )

    assert seen[-1].type == "token_count"
    assert seen[-1].usage["used_tokens"] == 11891
    assert seen[-1].usage["context_window"] == 258400
    assert seen[-1].usage["source"] == "codex"
    assert seen[-1].data["session_total_tokens"] == 44176
    assert client.last_context_usage == seen[-1].usage


def test_codex_protocol_token_count_without_last_usage_does_not_guess_context():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "token_count",
            "params": {
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cache_read_input_tokens": 30,
                    "cache_creation_input_tokens": 40,
                    "context_window": 1000,
                },
            },
        }
    )

    assert seen[-1].usage == {}


def test_codex_protocol_token_count_with_only_cumulative_usage_is_unknown():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "token_count",
            "params": {
                "info": {
                    "total_token_usage": {
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "cache_read_input_tokens": 30,
                        "cache_creation_input_tokens": 40,
                    },
                    "context_window": 1000,
                },
            },
        }
    )

    assert seen[-1].usage == {}


def test_codex_protocol_token_count_ignores_malformed_usage():
    seen = []
    client = codex_client.CodexAppServerClient(on_event=seen.append)

    client._handle_message(
        {
            "method": "token_count",
            "params": {
                "info": {
                    "total_token_usage": {"total_tokens": "bad"},
                    "context_window": 258400,
                },
            },
        }
    )

    assert seen[-1].type == "token_count"
    assert seen[-1].usage == {}
    assert "context_usage" not in seen[-1].data
    assert client.last_context_usage is None


def test_codex_callback_exception_clears_last_context_usage():
    def _raise(_event):
        raise RuntimeError("callback failed")

    client = codex_client.CodexAppServerClient(on_event=_raise)

    try:
        client._handle_message(
            {
                "method": "token_count",
                "params": {"info": {"total_token_usage": {"total_tokens": 44176}}},
            }
        )
    except RuntimeError:
        pass

    assert client.last_context_usage is None


def test_codex_start_turn_failure_clears_last_context_usage(monkeypatch):
    client = codex_client.CodexAppServerClient()

    def _raise(_method, _params=None, timeout=None):
        client.last_context_usage = {"used_tokens": 44176, "source": "codex"}
        raise RuntimeError("turn failed")

    monkeypatch.setattr(client, "request", _raise)

    try:
        client.start_turn("thread-1", "hello")
    except RuntimeError:
        pass

    assert client.last_context_usage is None


def test_codex_start_thread_failure_clears_last_context_usage(monkeypatch):
    client = codex_client.CodexAppServerClient()

    def _raise(_method, _params=None, timeout=None):
        client.last_context_usage = {"used_tokens": 44176, "source": "codex"}
        raise RuntimeError("thread failed")

    monkeypatch.setattr(client, "request", _raise)

    try:
        client.start_thread(r"C:\code\mc")
    except RuntimeError:
        pass

    assert client.last_context_usage is None


def test_codex_resume_thread_failure_clears_last_context_usage(monkeypatch):
    client = codex_client.CodexAppServerClient()

    def _raise(_method, _params=None, timeout=None):
        client.last_context_usage = {"used_tokens": 44176, "source": "codex"}
        raise RuntimeError("resume failed")

    monkeypatch.setattr(client, "request", _raise)

    try:
        client.resume_thread("thread-1")
    except RuntimeError:
        pass

    assert client.last_context_usage is None


def test_resolve_codex_launch_command_uses_powershell_for_ps1(monkeypatch):
    def _which(name):
        mapping = {
            "codex.ps1": r"C:\Users\test\AppData\Roaming\npm\codex.ps1",
            "powershell.exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        }
        return mapping.get(name)

    monkeypatch.setattr(codex_client.os, "name", "nt")
    monkeypatch.setattr(codex_client.shutil, "which", _which)
    monkeypatch.delenv("CODEX_BIN", raising=False)

    command = codex_client.resolve_codex_launch_command()

    assert command == [
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        r"C:\Users\test\AppData\Roaming\npm\codex.ps1",
    ]


def test_resolve_codex_launch_command_prefers_exe_over_cmd(monkeypatch):
    def _which(name):
        mapping = {
            "codex.exe": r"C:\tools\codex.exe",
            "codex.cmd": r"C:\Users\test\AppData\Roaming\npm\codex.cmd",
            "codex.bat": r"C:\Users\test\AppData\Roaming\npm\codex.bat",
            "codex": r"C:\Users\test\AppData\Roaming\npm\codex.ps1",
        }
        return mapping.get(name)

    monkeypatch.setattr(codex_client.os, "name", "nt")
    monkeypatch.setattr(codex_client.shutil, "which", _which)
    monkeypatch.delenv("CODEX_BIN", raising=False)

    command = codex_client.resolve_codex_launch_command()

    assert command == [r"C:\tools\codex.exe"]


def test_ensure_started_uses_resolved_launch_command(monkeypatch, tmp_path):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    client = codex_client.CodexAppServerClient()
    seen = {}

    class _Proc:
        stdin = None
        stdout = None
        stderr = None

        def poll(self):
            return None

    def _popen(args, **kwargs):
        seen["call"] = {"args": args, "kwargs": kwargs}
        return _Proc()

    monkeypatch.setattr(codex_client, "resolve_codex_launch_command", lambda: ["codex.cmd"])
    monkeypatch.setattr(
        codex_client,
        "build_codex_app_server_env",
        lambda cwd=None: ({"CODEX_HOME": r"C:\\tmp\\codex-home"}, Path(r"C:\\tmp\\codex-home")),
    )
    monkeypatch.setattr(codex_client.subprocess, "Popen", _popen)
    monkeypatch.setattr(codex_client, "start_windows_process", _popen)
    monkeypatch.setattr(codex_client.threading, "Thread", lambda *args, **kwargs: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(client, "_initialize", lambda: seen.setdefault("initialized", True))
    monkeypatch.setattr(client, "_initialize_request", lambda _: seen.setdefault("initialized", True) and {})
    monkeypatch.setattr(client, "_send_windows_json", lambda *_: None)

    client._ensure_started()

    assert seen["call"]["args"] == [
        "codex.cmd",
        "app-server",
        "--listen",
        "stdio://",
        "--analytics-default-enabled",
    ]
    assert seen["call"]["kwargs"]["env"]["CODEX_HOME"] == r"C:\\tmp\\codex-home"
    assert seen["initialized"] is True


def test_ensure_started_hides_windows_console_for_codex(monkeypatch, tmp_path):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    client = codex_client.CodexAppServerClient()
    seen = {}

    class _Proc:
        stdin = None
        stdout = None
        stderr = None

        def poll(self):
            return None

    def _popen(args, **kwargs):
        seen["call"] = {"args": args, "kwargs": kwargs}
        return _Proc()

    monkeypatch.setattr(codex_client, "resolve_codex_launch_command", lambda: [r"C:\tools\codex.exe"])
    monkeypatch.setattr(
        codex_client,
        "build_codex_app_server_env",
        lambda cwd=None: ({"CODEX_HOME": r"C:\\tmp\\codex-home"}, Path(r"C:\\tmp\\codex-home")),
    )
    monkeypatch.setattr(codex_client.os, "name", "nt")
    monkeypatch.setattr(codex_client.subprocess, "Popen", _popen)
    monkeypatch.setattr(codex_client, "start_windows_process", _popen)
    monkeypatch.setattr(codex_client.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(codex_client.threading, "Thread", lambda *args, **kwargs: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(client, "_initialize", lambda: seen.setdefault("initialized", True))
    monkeypatch.setattr(client, "_initialize_request", lambda _: seen.setdefault("initialized", True) and {})
    monkeypatch.setattr(client, "_send_windows_json", lambda *_: None)

    client._ensure_started()

    assert seen["call"]["kwargs"]["creationflags"] == 0x08000000
    assert seen["initialized"] is True


def test_build_codex_app_server_command_uses_app_server_defaults(monkeypatch):
    monkeypatch.setattr(codex_client, "resolve_codex_launch_command", lambda: ["codex.cmd"])

    command = codex_client.build_codex_app_server_command(r"C:\code\codex")

    assert command == [
        "codex.cmd",
        "app-server",
        "--listen",
        "stdio://",
        "--analytics-default-enabled",
    ]


def test_build_codex_app_server_command_adds_model_config(monkeypatch):
    monkeypatch.setattr(codex_client, "resolve_codex_launch_command", lambda: ["codex.cmd"])

    command = codex_client.build_codex_app_server_command(
        r"C:\code\codex",
        codex_model="codex/gpt-5.3-codex-spark-high",
    )

    assert command[:9] == [
        "codex.cmd",
        "app-server",
        "--listen",
        "stdio://",
        "--analytics-default-enabled",
        "-c",
        'model="gpt-5.3-codex-spark"',
        "-c",
        'model_reasoning_effort="high"',
    ]


def test_codex_disabled_features_for_53_spark():
    assert codex_client.codex_disabled_features_for_model(
        "codex/gpt-5.3-codex-spark-high"
    ) == ("image_generation",)


def test_codex_disabled_features_for_non_53_spark_models():
    assert codex_client.codex_disabled_features_for_model("codex/gpt-5.4-medium") == ()
    assert codex_client.codex_disabled_features_for_model("codex/main") == ()


def test_build_codex_app_server_command_disables_image_generation_for_53_spark(monkeypatch):
    monkeypatch.setattr(codex_client, "resolve_codex_launch_command", lambda: ["codex.cmd"])

    command = codex_client.build_codex_app_server_command(
        r"C:\code\codex",
        codex_model="codex/gpt-5.3-codex-spark-high",
    )

    assert command == [
        "codex.cmd",
        "app-server",
        "--listen",
        "stdio://",
        "--analytics-default-enabled",
        "-c",
        'model="gpt-5.3-codex-spark"',
        "-c",
        'model_reasoning_effort="high"',
        "--disable",
        "image_generation",
    ]


def test_build_codex_app_server_command_does_not_disable_image_generation_for_54(monkeypatch):
    monkeypatch.setattr(codex_client, "resolve_codex_launch_command", lambda: ["codex.cmd"])

    command = codex_client.build_codex_app_server_command(
        r"C:\code\codex",
        codex_model="codex/gpt-5.4-medium",
    )

    assert "--disable" not in command
    assert "image_generation" not in command


def test_build_codex_app_server_env_seeds_clean_home(tmp_path, monkeypatch):
    source_home = tmp_path / ".codex"
    source_home.mkdir()
    (source_home / "auth.json").write_text("{\"token\": \"x\"}", encoding="utf-8")
    (source_home / "config.toml").write_text("personality = \"pragmatic\"\n", encoding="utf-8")
    (source_home / "state_5.sqlite").write_text("bad-state", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    env, codex_home = codex_client.build_codex_app_server_env(str(workspace))

    assert codex_home.parent == workspace
    assert codex_home.name == ".codex-home"
    assert env["CODEX_HOME"] == str(codex_home)
    assert (codex_home / "auth.json").read_text(encoding="utf-8") == "{\"token\": \"x\"}"
    assert (codex_home / "config.toml").read_text(encoding="utf-8") == "personality = \"pragmatic\"\n"
    assert not (codex_home / "state_5.sqlite").exists()


def test_build_codex_app_server_env_reuses_persistent_workspace_home(tmp_path, monkeypatch):
    source_home = tmp_path / ".codex"
    source_home.mkdir()
    (source_home / "auth.json").write_text("{\"token\": \"x\"}", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    codex_home = workspace / ".codex-home"
    codex_home.mkdir()
    (codex_home / "rollout.db").write_text("keep", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    env, reused_home = codex_client.build_codex_app_server_env(str(workspace))

    assert reused_home == codex_home
    assert env["CODEX_HOME"] == str(codex_home)
    assert (codex_home / "rollout.db").read_text(encoding="utf-8") == "keep"
    assert (codex_home / "auth.json").read_text(encoding="utf-8") == "{\"token\": \"x\"}"


def test_build_codex_app_server_env_links_whole_user_skills_and_preserves_legacy(tmp_path, monkeypatch):
    source_home = tmp_path / ".codex"
    source_home.mkdir()
    source_skills = source_home / "skills"
    source_skills.mkdir()
    (source_skills / "using-superpowers").mkdir()
    (source_skills / "using-superpowers" / "SKILL.md").write_text("skill", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    codex_home = workspace / ".codex-home"
    codex_home.mkdir()
    target_skills = codex_home / "skills"
    target_skills.mkdir()
    (target_skills / ".system").mkdir()
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    env, reused_home = codex_client.build_codex_app_server_env(str(workspace))

    linked_skill = reused_home / "skills" / "using-superpowers"
    assert reused_home == codex_home
    assert env["CODEX_HOME"] == str(codex_home)
    assert linked_skill.exists()
    assert (linked_skill / "SKILL.md").read_text(encoding="utf-8") == "skill"
    assert codex_client._is_directory_link(reused_home / "skills")
    legacy = list(reused_home.glob("skills.legacy-*"))
    assert len(legacy) == 1
    assert (legacy[0] / ".system").exists()
    codex_client.build_codex_app_server_env(str(workspace))
    assert list(reused_home.glob("skills.legacy-*")) == legacy


def test_build_codex_app_server_env_preserves_global_skill_bytes_including_bom(tmp_path, monkeypatch):
    source_home = tmp_path / ".codex"
    source_home.mkdir()
    source_skills = source_home / "skills"
    source_skills.mkdir()
    planning_skill = source_skills / "planning-with-files-zh"
    planning_skill.mkdir()
    (planning_skill / "SKILL.md").write_bytes(b"\xef\xbb\xbf---\nname: planning-with-files-zh\n---\nbody\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    _, reused_home = codex_client.build_codex_app_server_env(str(workspace))

    merged_skill = reused_home / "skills" / "planning-with-files-zh" / "SKILL.md"
    assert merged_skill.read_bytes() == (planning_skill / "SKILL.md").read_bytes()
    assert merged_skill.read_bytes().startswith(b"\xef\xbb\xbf")


def test_build_codex_app_server_env_keeps_existing_workspace_skill_entries(tmp_path, monkeypatch):
    source_home = tmp_path / ".codex"
    source_home.mkdir()
    source_skills = source_home / "skills"
    source_skills.mkdir()
    (source_skills / "using-superpowers").mkdir()
    (source_skills / "using-superpowers" / "SKILL.md").write_text("user-skill", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    codex_home = workspace / ".codex-home"
    codex_home.mkdir()
    target_skills = codex_home / "skills"
    target_skills.mkdir()
    (target_skills / "using-superpowers").mkdir()
    (target_skills / "using-superpowers" / "SKILL.md").write_text("workspace-skill", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    _, reused_home = codex_client.build_codex_app_server_env(str(workspace))

    assert (reused_home / "skills" / "using-superpowers" / "SKILL.md").read_text(encoding="utf-8") == "user-skill"
    legacy = next(reused_home.glob("skills.legacy-*"))
    assert (legacy / "using-superpowers" / "SKILL.md").read_text(encoding="utf-8") == "workspace-skill"


def test_close_keeps_persistent_codex_home(tmp_path):
    client = codex_client.CodexAppServerClient()

    class _Proc:
        def terminate(self):
            return None

        def wait(self, timeout=None):
            return None

        def poll(self):
            return None

    codex_home = tmp_path / ".codex-home"
    codex_home.mkdir()
    (codex_home / "rollout.db").write_text("keep", encoding="utf-8")
    client._proc = _Proc()
    client._codex_home_dir = codex_home
    client._owns_codex_home_dir = False

    client.close()

    assert codex_home.exists()
    assert (codex_home / "rollout.db").read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("name", ["skills", "plugins"])
def test_global_directory_link_exposes_add_modify_delete_and_keeps_wrong_link_target(tmp_path, monkeypatch, name):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user"))
    source = tmp_path / "user" / ".codex" / name
    source.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep"
    sentinel.write_bytes(b"outside")
    workspace = tmp_path / "workspace"
    target = workspace / ".codex-home" / name
    target.parent.mkdir(parents=True)
    codex_client._create_directory_link(outside, target)
    _, home = codex_client.build_codex_app_server_env(str(workspace))
    item = source / "new"
    item.mkdir()
    (item / "SKILL.md").write_bytes(b"\xef\xbb\xbffirst")
    assert (home / name / "new" / "SKILL.md").read_bytes() == b"\xef\xbb\xbffirst"
    (item / "SKILL.md").write_bytes(b"second")
    assert (target / "new" / "SKILL.md").read_bytes() == b"second"
    (item / "SKILL.md").unlink()
    item.rmdir()
    assert not (target / "new").exists()
    assert sentinel.read_bytes() == b"outside"
    assert not list(home.glob(f"{name}.legacy-*"))


def test_missing_global_source_preserves_old_contents_and_link_failure_restores_legacy(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user"))
    target = tmp_path / "workspace" / ".codex-home" / "skills"
    target.mkdir(parents=True)
    (target / "local").write_bytes(b"unique")
    codex_client.build_codex_app_server_env(str(target.parent.parent))
    assert (target / "local").read_bytes() == b"unique"
    source = tmp_path / "user" / ".codex" / "skills"
    source.mkdir(parents=True)
    monkeypatch.setattr(codex_client, "_create_directory_link", lambda *_: (_ for _ in ()).throw(RuntimeError("denied")))
    with pytest.raises(RuntimeError, match="denied"):
        codex_client.build_codex_app_server_env(str(target.parent.parent))
    assert (target / "local").read_bytes() == b"unique"
    assert not list(target.parent.glob("skills.legacy-*"))


@pytest.mark.skipif(codex_client.os.name != "nt", reason="Windows Junction fallback")
def test_directory_link_falls_back_to_real_junction_without_copying(tmp_path, monkeypatch):
    source, target = tmp_path / "global", tmp_path / "link"
    source.mkdir()
    def denied(*args, **kwargs):
        raise OSError("symlink privilege unavailable")
    monkeypatch.setattr(Path, "symlink_to", denied)
    calls = []
    real_run = codex_client.subprocess.run
    def run(*args, **kwargs):
        calls.append(kwargs)
        return real_run(*args, **kwargs)
    monkeypatch.setattr(codex_client.subprocess, "run", run)
    codex_client._create_directory_link(source, target)
    assert codex_client._is_directory_link(target)
    assert not target.is_symlink()
    assert calls[0]["creationflags"] & codex_client.subprocess.CREATE_NO_WINDOW
    (source / "new").write_bytes(b"live")
    assert (target / "new").read_bytes() == b"live"
    (source / "new").unlink()
    assert not (target / "new").exists()
    target.rmdir()
    assert source.is_dir()


def test_prepare_task_refreshes_native_roots_and_restarts_only_changed_plugin_config(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user"))
    source = tmp_path / "user" / ".codex"
    source.mkdir(parents=True)
    (source / "skills").mkdir()
    (source / "plugins").mkdir()
    agents = tmp_path / "user" / ".agents" / "skills"
    agents.mkdir(parents=True)
    config = source / "config.toml"
    config.write_text('model = "global-model"\n[plugins."old@market"]\nenabled = true\n', encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    client = codex_client.CodexAppServerClient()
    client._build_launch_env()
    home = client._codex_home_dir
    (home / "rollout.db").write_bytes(b"session")
    (home / "config.toml").write_text('model = "local-provider"\n[plugins."old@market"]\nenabled = true\n', encoding="utf-8")
    calls, restarts = [], []
    monkeypatch.setattr(client, "_ensure_started", lambda: None)
    monkeypatch.setattr(client, "_request_internal", lambda method, params=None, timeout=None: calls.append((method, params)) or {})
    monkeypatch.setattr(client, "_stop_process", lambda: restarts.append("restart"))
    client.prepare_task(str(workspace))
    assert calls == [("skills/extraRoots/set", {"extraRoots": [str(agents.resolve()), str(codex_client.bundled_skill_root().resolve())]}),
                     ("skills/list", {"cwds": [str(workspace.resolve())], "forceReload": True})]
    assert restarts == []
    config.write_text('model = "new-global-model"\n[plugins."new@market"]\nenabled = true\n[marketplaces.market]\nsource = "local"\n', encoding="utf-8")
    before = config.read_bytes()
    client.prepare_task(str(workspace))
    assert restarts == ["restart"]
    updated = codex_client.tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert updated["model"] == "local-provider"
    assert updated["plugins"] == {"new@market": {"enabled": True}}
    assert updated["marketplaces"] == {"market": {"source": "local"}}
    assert (home / "rollout.db").read_bytes() == b"session"
    assert config.read_bytes() == before
    client.prepare_task(str(workspace))
    assert restarts == ["restart"]
    agents.rmdir()
    config.write_text('model = "third-model"\n', encoding="utf-8")
    client.prepare_task(str(workspace))
    assert restarts == ["restart", "restart"]
    assert calls[-2] == ("skills/extraRoots/set", {"extraRoots": [str(codex_client.bundled_skill_root().resolve())]})
    assert codex_client.tomllib.loads((home / "config.toml").read_text(encoding="utf-8")) == {"model": "local-provider"}


def test_update_plugin_settings_keeps_other_multiline_values(tmp_path):
    config = tmp_path / "config.toml"
    original = 'model = "local"\nplugins = { old = { enabled = true } }\ntext = """\n[ordinary text]\n"""\n[other]\nitems = [\n  "one",\n]\n[plugins."old"]\n'
    # A valid config with root plugins already defined cannot reopen the same table.
    original = original.replace('[plugins."old"]\n', '[marketplaces.market]\nsource = "old"\n')
    config.write_text(original, encoding="utf-8")
    codex_client._update_plugin_settings(tmp_path, {"plugins": {"new@market": {"enabled": True}}})
    actual = codex_client.tomllib.loads(config.read_text(encoding="utf-8"))
    assert actual == {"model": "local", "text": "[ordinary text]\n", "other": {"items": ["one"]},
                      "plugins": {"new@market": {"enabled": True}}}


def test_stopping_app_server_wakes_old_pending_and_stale_reader_cannot_fail_new_pending(monkeypatch):
    client = codex_client.CodexAppServerClient()
    old = SimpleNamespace(stdout=iter(()), terminate=lambda: None, wait=lambda **_: None)
    client._proc = old
    sent, errors = threading.Event(), []
    monkeypatch.setattr(client, "_send_json", lambda _: sent.set())
    def request():
        try:
            client._request_internal("thread/read", timeout=30)
        except RuntimeError as exc:
            errors.append(str(exc))
    worker = threading.Thread(target=request, daemon=True)
    worker.start()
    assert sent.wait(timeout=1)
    old_state = client._pending_requests[1]
    client._stop_process()
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert errors == ["Codex app-server request failed: thread/read: Codex app-server stopped."]
    assert old_state["event"].is_set()
    assert old_state["error"]["message"] == "Codex app-server stopped."
    client._pending_requests.clear()
    new_waiter = threading.Event()
    client._pending_requests[2] = {"event": new_waiter, "error": None}
    client._proc = SimpleNamespace()
    client._stdout_loop(old)
    assert not new_waiter.is_set()
    assert client._pending_requests[2]["error"] is None


def test_collab_waiting_end_filters_only_not_loaded_agents():
    from codex_client import _collab_waiting_end_text
    text = _collab_waiting_end_text({"statuses": {
        "empty": "notLoaded", "empty-spaced": "Not Loaded", "empty-dict": {"notLoaded": {}},
        "complete": {"completed": "useful answer"}, "failed": {"failed": "notLoaded"},
    }})
    assert "empty" not in text
    assert "useful answer" in text
    assert "failed\nnotLoaded" in text


def test_thread_requests_default_to_auto_reviewer(monkeypatch):
    client = codex_client.CodexAppServerClient()
    sent = []
    monkeypatch.setattr(client, '_ensure_started', lambda: None)
    def send(message):
        sent.append(message)
        client._handle_message({'id': message['id'], 'result': {'thread': {'id': 'thread'}}})
    monkeypatch.setattr(client, '_send_json', send)
    client.start_thread('C:/temporary', **codex_client.codex_approval_parameters('auto-review'))
    client.resume_thread('thread')
    client.start_thread('C:/temporary')
    assert sent[0]['params']['approvalsReviewer'] == 'auto_review'
    for message in sent[1:]:
        assert message['params']['approvalsReviewer'] == 'auto_review'
        assert message['params']['approvalPolicy'] == 'on-request'
        assert message['params']['sandbox'] == 'danger-full-access'


@pytest.mark.parametrize("reuse_home", [False, True])
@pytest.mark.parametrize("layers,expected", [
    ("rUnAsAdMiN DetectorsAdminProtection", None),
    ("WIN8RTM RunAsAdmin HIGHDPIAWARE detectorsadminprotection", "WIN8RTM HIGHDPIAWARE"),
    ("WIN8RTM", "WIN8RTM"),
])
def test_launch_env_only_removes_proven_compatibility_tokens(tmp_path, monkeypatch, reuse_home, layers, expected):
    monkeypatch.setenv("__COMPAT_LAYER", layers)
    monkeypatch.setattr(codex_client, "build_codex_app_server_env",
        lambda: (dict(codex_client.os.environ), tmp_path))
    client = codex_client.CodexAppServerClient()
    if reuse_home:
        client._codex_home_dir = tmp_path
    env = client._build_launch_env()
    assert env.get("__COMPAT_LAYER") == expected
    assert codex_client.os.environ["__COMPAT_LAYER"] == layers


@pytest.mark.parametrize("sandbox,policy_type", [("danger-full-access", "dangerFullAccess"), ("read-only", "readOnly"), ("workspace-write", "workspaceWrite")])
def test_turn_start_explicit_policy_overrides_hot_thread_without_claiming_confirmation(monkeypatch, sandbox, policy_type):
    client = codex_client.CodexAppServerClient()
    confirmed = {"type": policy_type, "networkAccess": False}
    client.thread_configurations = {"thread": {"sandbox": confirmed}}
    calls = []
    monkeypatch.setattr(client, "_request_clearing_context_usage", lambda method, params, **kwargs: calls.append((method, params)) or {"turn": {"id": "turn"}})
    client.start_turn_items("thread", [], approval_policy="on-request", sandbox=sandbox, approvals_reviewer="auto_review")
    assert calls[0][1]["sandboxPolicy"] == confirmed
    assert calls[0][1]["approvalPolicy"] == "on-request"
    assert calls[0][1]["approvalsReviewer"] == "auto_review"
    assert "thread" not in client.thread_configurations
    client.start_turn_items("thread", [])
    assert not {"sandboxPolicy", "approvalPolicy", "approvalsReviewer"}.intersection(calls[1][1])


def test_turn_start_preserves_matching_confirmed_policy(monkeypatch):
    client = codex_client.CodexAppServerClient()
    configuration = {"sandbox": {"type": "workspaceWrite", "writableRoots": ["D:/project"], "networkAccess": False},
                     "approvalPolicy": "on-request", "approvalsReviewer": "auto_review"}
    client.thread_configurations = {"thread": configuration}
    calls = []
    monkeypatch.setattr(client, "_request_clearing_context_usage", lambda method, params, **kwargs: calls.append(params) or {})
    client.start_turn_items("thread", [], approval_policy="on-request", sandbox="workspace-write", approvals_reviewer="auto_review")
    assert client.thread_configurations["thread"] == configuration
    assert calls[0]["sandboxPolicy"] == configuration["sandbox"]
    client.start_turn_items("thread", [], sandbox="danger-full-access")
    assert calls[1]["sandboxPolicy"] == {"type": "dangerFullAccess"}
    assert "thread" not in client.thread_configurations

def test_onedrive_proxy_values_reach_real_codex_child(monkeypatch, tmp_path):
    import sys

    config = tmp_path / "OneDrive" / "code" / "data" / "mc"
    machines = config / "machines"
    machines.mkdir(parents=True)
    (config / "codex-proxy.env").write_text(
        "HTTP_PROXY=shared-http\nHTTPS_PROXY=shared-https\nNO_PROXY=localhost\n"
        "ALL_PROXY=ignored\nKIMI_BIN=ignored\n", encoding="utf-8",
    )
    (machines / "desktop.env").write_text("HTTP_PROXY=desktop-http\n", encoding="utf-8")
    (machines / "laptop.env").write_text("HTTPS_PROXY=laptop-https\n", encoding="utf-8")
    keys = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "KIMI_BIN")
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OneDriveConsumer", str(tmp_path))
    monkeypatch.setenv("HTTP_PROXY", "inherited")
    script = tmp_path / "print_env.py"
    script.write_text(
        "import json, os, sys\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    if 'id' not in request:\n"
        "        continue\n"
        f"    result = {{'values': [os.getenv(key) for key in {keys!r}]}}\n"
        "    print(json.dumps({'id': request['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(codex_client, "build_codex_app_server_command", lambda **_: [sys.executable, str(script)])

    def child_values(machine):
        monkeypatch.setenv("COMPUTERNAME", machine)
        client = codex_client.CodexAppServerClient()
        client._codex_home_dir = tmp_path / "codex-home"
        try:
            return client.request("fixture/read-environment", timeout=5)["values"]
        finally:
            client.close()

    assert child_values("desktop") == ["desktop-http", "shared-https", "localhost", None, None]
    assert child_values("laptop") == ["shared-http", "laptop-https", "localhost", None, None]
    assert child_values("unknown") == ["shared-http", "shared-https", "localhost", None, None]
    (config / "codex-proxy.env").unlink()
    assert child_values("unknown") == ["inherited", None, None, None, None]
