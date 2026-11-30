"""Deterministic ACP stdio responder for the real NATS parity test."""

import json
from pathlib import Path
import sys
import time
import uuid


sys.stdin.reconfigure(encoding="utf-8")
workspace = Path(sys.argv[1])
options = [
    {"id": "model", "category": "model", "type": "select",
     "currentValue": "gemini-4-neon", "options": [
         {"value": "gemini-4-neon", "name": "Gemini fixture"},
         {"value": "claude-fixture", "name": "Claude fixture"},
     ]},
]


def write(body):
    print(json.dumps({"jsonrpc": "2.0", **body}), flush=True)


def update(session_id, kind, **body):
    write({"method": "session/update", "params": {
        "sessionId": session_id, "update": {"sessionUpdate": kind, **body},
    }})


for line in sys.stdin:
    message = json.loads(line)
    method = message["method"]
    params = message.get("params") or {}
    with (workspace / "acp.jsonl").open("a", encoding="utf-8") as trace:
        trace.write(json.dumps({"method": method, "params": params}) + "\n")
    session_id = params.get("sessionId")
    result = {}
    if method == "initialize":
        result = {
            "protocolVersion": 1,
            "agentInfo": {"name": "agy", "version": "1.5.19"},
            "_meta": {"accountId": "local-fixture-account", "storageId": "local-fixture-storage"},
            "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"resume": {}}},
        }
    elif method in {"session/new", "session/resume", "session/load"}:
        result = {"sessionId": session_id or str(uuid.uuid4()), "configOptions": options}
    elif method == "session/set_config_option":
        for option in options:
            if option["id"] == params["configId"]:
                option["currentValue"] = params["value"]
        result = {"configOptions": options}
    elif method == "session/prompt":
        question = params["prompt"][0]["text"]
        if question == "拒绝追加验收":
            write({"id": message["id"], "error": {"code": -32000, "message": "fixture rejects append"}})
            continue
        if question == "运行中清除验收":
            update(session_id, "agent_message_chunk", content={"type": "text", "text": "旧回合执行中"})
            continue
        update(session_id, "session_info_update", title="English native title")
        first = not (workspace / "first-prompt").exists()
        (workspace / "first-prompt").touch()
        if first:
            update(session_id, "usage_update", used=145, size=2048)
            gate = "release-usage"
        elif (workspace / "desktop-clear").exists():
            gate = "release-desktop-replay"
        else:
            gate = "release-mobile-replay"
        deadline = time.monotonic() + 30
        while not (workspace / gate).exists() and time.monotonic() < deadline:
            time.sleep(.02)
        update(session_id, "usage_update", used=1250 if first else 201, size=2048)
        update(session_id, "agent_message_chunk", content={"type": "text", "text": "ACP " + session_id})
        result = {"stopReason": "end_turn", "usage": {
            "totalTokens": 12345 if first else 321, "inputTokens": 10000, "cachedReadTokens": 2500,
        }}
    if "id" in message:
        write({"id": message["id"], "result": result})
