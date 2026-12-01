import base64
import json

import pytest
import requests

import chat_client
from chat_client import ChatClient


class _DummyStreamResponse:
    def __init__(self, *, status_code=200, lines=None, json_data=None, text=""):
        self.status_code = status_code
        self._lines = lines or []
        self._json_data = json_data
        self.text = text

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def iter_lines(self, decode_unicode=False):
        for item in self._lines:
            yield item

    def json(self):
        if self._json_data is not None:
            return self._json_data
        raise ValueError("no json")


def test_build_messages_with_history_context():
    client = ChatClient(api_key="test")
    history = [
        {"question": "Q1", "answer_md": "A1"},
        {"question": "Q2", "answer_md": "A2"},
    ]

    msgs = client._build_messages("Q3", history_turns=history)

    assert msgs[0]["role"] == "system"
    assert msgs[1] == {"role": "user", "content": "Q1"}
    assert msgs[2] == {"role": "assistant", "content": "A1"}
    assert msgs[3] == {"role": "user", "content": "Q2"}
    assert msgs[4] == {"role": "assistant", "content": "A2"}
    assert msgs[5] == {"role": "user", "content": "Q3"}


def test_empty_api_key_uses_configured_openrouter_fallback(monkeypatch):
    monkeypatch.setattr(chat_client, "DEFAULT_OPENROUTER_API_KEY", "fallback-key")
    client = ChatClient(api_key="")

    assert client._headers()["Authorization"] == "Bearer fallback-key"


class _StreamingResponse:
    status_code = 200
    text = ""

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def iter_lines(self, decode_unicode=False):
        chunks = [
            {"choices": [{"delta": {"content": "你好"}}]},
            {"choices": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 1500}},
        ]
        for chunk in chunks:
            yield ("data: " + json.dumps(chunk)).encode("utf-8")
        yield b"data: [DONE]"


def test_stream_chat_records_provider_usage(monkeypatch):
    monkeypatch.setattr(chat_client.requests, "post", lambda *args, **kwargs: _StreamingResponse())
    client = ChatClient(api_key="key", model="openai/gpt-5.2")

    result = client.stream_chat("你好", lambda _delta: None)

    assert result == "你好"
    assert client.last_context_usage["used_tokens"] == 1500
    assert client.last_context_usage["context_window"] == 128000
    assert client.last_context_usage["exact"] is True
    assert client.last_context_usage["source"] == "api"


def test_openrouter_claude_stream_sends_selected_file_contents(tmp_path, monkeypatch):
    bodies = []
    monkeypatch.setattr(chat_client.requests, "post", lambda *a, **kw: bodies.append(kw["json"]) or _StreamingResponse())
    files = {"probe.pdf": b"%PDF-1.4\nPDF_MARKER", "probe.png": b"\x89PNG\r\n\x1a\nIMAGE_MARKER",
             "probe.txt": "文本样本".encode()}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    client = ChatClient(api_key="dummy", model="anthropic/claude-sonnet-4.6")
    attachments = chat_client.read_openrouter_claude_attachments(
        client.model, [{"name": name, "path": tmp_path / name} for name in files],
    )
    assert client.stream_chat("读取附件", lambda _: None, attachments=attachments) == "你好"
    parts = next(body for body in bodies if body["stream"])["messages"][-1]["content"]
    assert parts[0] == {"type": "text", "text": "读取附件"}
    assert parts[1]["file"]["filename"] == "probe.pdf"
    assert parts[1]["file"]["file_data"].startswith("data:application/pdf;base64,")
    assert base64.b64decode(parts[1]["file"]["file_data"].split(",", 1)[1]) == files["probe.pdf"]
    assert parts[2]["image_url"]["url"].startswith("data:image/png;base64,")
    assert base64.b64decode(parts[2]["image_url"]["url"].split(",", 1)[1]) == files["probe.png"]
    assert parts[3] == {"type": "text", "text": "附件：probe.txt\n\n文本样本"}


def test_openrouter_claude_history_replays_attachment_only_turn_and_names_unavailable_file(tmp_path):
    doc = tmp_path / "original.txt"
    doc.write_text("HISTORY_MARKER", encoding="utf-8")
    client = ChatClient(api_key="dummy", model="anthropic/claude-sonnet-4.6")
    turns = [{"question": "", "answer_md": "previous answer", "attachments": [
        {"path": str(doc)}, {"path": str(tmp_path / "missing.txt")},
    ]}]
    messages = client._build_messages("follow-up", turns)
    assert [item["role"] for item in messages] == ["system", "user", "assistant", "user"]
    assert "HISTORY_MARKER" in messages[1]["content"][1]["text"]
    assert "missing.txt 不可读取" in messages[1]["content"][2]["text"]
    with pytest.raises(ValueError, match="容量"):
        chat_client.read_openrouter_claude_attachments(client.model, [{"path": str(doc)}], byte_budget=1)


def test_capture_usage_ignores_empty_usage():
    client = ChatClient(api_key="key", model="openai/gpt-5.2")

    client._capture_usage({"usage": {}})

    assert client.last_context_usage is None


def test_capture_usage_falls_back_to_prompt_completion_when_total_malformed():
    client = ChatClient(api_key="key", model="openai/gpt-5.2")

    client._capture_usage(
        {
            "usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 300,
                "total_tokens": "not-a-number",
            }
        }
    )

    assert client.last_context_usage["used_tokens"] == 1500
    assert client.last_context_usage["source"] == "api"


def test_model_404_no_endpoints_detected():
    err = "请求失败：HTTP 404。错误信息：No endpoints found for deepseek/deepseek-r1-0528-qwen3-8b."
    assert ChatClient.is_no_endpoint_error(err, model="deepseek/deepseek-r1-0528-qwen3-8b")
    assert not ChatClient.is_no_endpoint_error("请求失败：HTTP 500。", model="deepseek/deepseek-r1-0528-qwen3-8b")


def test_first_choice_handles_empty_or_missing_choices():
    assert ChatClient._first_choice({}) == {}
    assert ChatClient._first_choice({"choices": []}) == {}
    assert ChatClient._first_choice({"choices": [None]}) == {}
    assert ChatClient._first_choice({"choices": [{"message": {"content": "ok"}}]}) == {"message": {"content": "ok"}}


def test_doubao_model_detection_and_mapping():
    assert chat_client.is_doubao_model("doubao-2.0-pro")
    assert chat_client.is_doubao_model("doubao-2.0-lite")
    assert chat_client.is_doubao_model("doubao-2.0-mini")
    assert not chat_client.is_doubao_model("openai/gpt-5.2")
    assert chat_client.resolve_doubao_model("doubao-2.0-pro") == "doubao-seed-2-0-pro-260215"
    assert chat_client.resolve_doubao_model("doubao-2.0-lite") == "doubao-seed-2-0-lite-260215"
    assert chat_client.resolve_doubao_model("doubao-2.0-mini") == "doubao-seed-2-0-mini-260215"


def test_doubao_stream_chat_uses_ark_request_and_skips_web_detection(monkeypatch):
    monkeypatch.setenv("ARK_API_KEY", "synthetic-ark-key")
    client = ChatClient(api_key="ignored", model="doubao-2.0-pro")
    seen = {}
    deltas = []
    json_module = json

    def fail_should_use_web(_text):
        raise AssertionError("doubao models should not call _should_use_web")

    def fake_post(url, headers=None, json=None, timeout=None, stream=None):
        seen["url"] = url
        seen["headers"] = headers
        seen["json"] = json
        seen["timeout"] = timeout
        seen["stream"] = stream
        payload1 = {"choices": [{"delta": {"content": "你"}}]}
        payload2 = {"choices": [{"delta": {"content": "好"}}]}
        return _DummyStreamResponse(
            lines=[
                f"data: {json_module.dumps(payload1)}".encode("utf-8"),
                f"data: {json_module.dumps(payload2)}".encode("utf-8"),
                b"data: [DONE]",
            ]
        )

    monkeypatch.setattr(client, "_should_use_web", fail_should_use_web)
    monkeypatch.setattr(chat_client.requests, "post", fake_post)

    out = client.stream_chat("测试问题", deltas.append, history_turns=[{"question": "Q1", "answer_md": "A1"}])

    assert out == "你好"
    assert deltas == ["你", "好"]
    assert seen["url"] == f"{chat_client.DOUBAO_BASE_URL}{chat_client.CHAT_COMPLETIONS_PATH}"
    assert seen["headers"]["Authorization"] == "Bearer synthetic-ark-key"
    assert seen["json"]["model"] == "doubao-seed-2-0-pro-260215"
    assert seen["json"]["messages"][1] == {"role": "user", "content": "Q1"}
    assert seen["json"]["messages"][-1] == {"role": "user", "content": "测试问题"}
    assert seen["stream"] is True


def test_doubao_stream_chat_raises_for_unauthorized(monkeypatch):
    monkeypatch.setenv("ARK_API_KEY", "synthetic-ark-key")
    client = ChatClient(api_key="ignored", model="doubao-2.0-lite")
    monkeypatch.setattr(
        chat_client.requests,
        "post",
        lambda *args, **kwargs: _DummyStreamResponse(status_code=401, json_data={"error": {"message": "bad key"}}),
    )

    with pytest.raises(RuntimeError, match="401 未授权，ARK_API_KEY 无效或未启用"):
        client.stream_chat("测试", lambda _delta: None)


def test_doubao_stream_chat_raises_for_timeout(monkeypatch):
    monkeypatch.setenv("ARK_API_KEY", "synthetic-ark-key")
    client = ChatClient(api_key="ignored", model="doubao-2.0-mini")

    def raise_timeout(*args, **kwargs):
        raise requests.Timeout("slow")

    monkeypatch.setattr(chat_client.requests, "post", raise_timeout)

    with pytest.raises(RuntimeError, match="豆包请求超时"):
        client.stream_chat("测试", lambda _delta: None)


def test_doubao_stream_chat_raises_for_network_error(monkeypatch):
    monkeypatch.setenv("ARK_API_KEY", "synthetic-ark-key")
    client = ChatClient(api_key="ignored", model="doubao-2.0-mini")

    def raise_error(*args, **kwargs):
        raise requests.RequestException("boom")

    monkeypatch.setattr(chat_client.requests, "post", raise_error)

    with pytest.raises(RuntimeError, match="豆包网络请求失败"):
        client.stream_chat("测试", lambda _delta: None)


def test_doubao_stream_chat_raises_for_empty_response(monkeypatch):
    monkeypatch.setenv("ARK_API_KEY", "synthetic-ark-key")
    client = ChatClient(api_key="ignored", model="doubao-2.0-mini")
    monkeypatch.setattr(chat_client.requests, "post", lambda *args, **kwargs: _DummyStreamResponse(lines=[b"data: [DONE]"]))

    with pytest.raises(RuntimeError, match="豆包未返回任何内容"):
        client.stream_chat("测试", lambda _delta: None)


@pytest.mark.parametrize("status,code,description,retryable", [
    (401, "AuthenticationError", "未授权", False),
    (403, "AccountOverdueError", "账户欠费", False),
    (403, "AccessDenied", "访问被拒绝", False),
    (429, "RateLimitExceeded", "HTTP 429", True),
    (503, "ServiceUnavailable", "HTTP 503", True),
])
def test_doubao_title_classifies_provider_response_without_exposing_body(
        monkeypatch, status, code, description, retryable):
    monkeypatch.setenv("ARK_API_KEY", "synthetic-ark-key")
    monkeypatch.setattr(chat_client.requests, "post", lambda *_args, **_kwargs:
                        _DummyStreamResponse(status_code=status, json_data={
                            "error": {"code": code, "message": "synthetic-ark-key"}}))
    with pytest.raises(chat_client.DoubaoError, match=description) as error:
        ChatClient(api_key="ignored", model="doubao-2.0-mini").generate_chat_title("测试")
    assert "synthetic-ark-key" not in str(error.value)
    assert error.value.retryable is retryable


def test_doubao_title_requires_private_environment_key(monkeypatch):
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    def unexpected_request(*_args, **_kwargs):
        pytest.fail("A missing key should not make an HTTP request")
    monkeypatch.setattr(chat_client.requests, "post", unexpected_request)
    with pytest.raises(chat_client.DoubaoError, match="未配置 ARK_API_KEY"):
        ChatClient(api_key="no-fallback", model="doubao-2.0-mini").generate_chat_title("测试")
