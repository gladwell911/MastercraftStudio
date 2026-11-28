"""Isolated JSON-RPC provider for the Codex settings loopback."""

import json
from pathlib import Path
import sys
import threading
import time


workspace = Path(sys.argv[1])
trace = workspace / "codex-wire.jsonl"
write_lock = threading.Lock()


def record(message):
    with write_lock:
        with trace.open("a", encoding="utf-8") as file:
            print(json.dumps(message), file=file)


def send(message):
    with write_lock:
        print(json.dumps(message), flush=True)


def complete(thread, turn, release):
    deadline = time.monotonic() + 25
    while not (workspace / release).exists():
        if time.monotonic() > deadline:
            return
        time.sleep(.02)
    send({"method": "item/completed", "params": {
        "threadId": thread, "turnId": turn, "item": {
            "id": f"answer-{turn}", "type": "agentMessage", "phase": "final_answer", "text": "Fixture answer",
        },
    }})
    event = {"method": "turn/completed", "params": {
        "threadId": thread, "turn": {"id": turn, "status": "completed"},
    }}
    record(event)
    send(event)


record({"argv": sys.argv[2:]})
started = 0
for line in sys.stdin:
    request = json.loads(line)
    record(request)
    if "id" not in request:
        continue
    action = request["method"]
    params = request.get("params", {})
    thread = params.get("threadId", "cold-thread")
    result = {}
    if action in {"thread/start", "thread/read", "thread/resume"}:
        result = {"thread": {"id": thread, "cwd": str(workspace)}}
    if action == "turn/start":
        question = params["input"][-1]["text"]
        if thread == "cold-thread":
            turn, release = "cold-turn", "release-cold-turn"
        elif question == "Prior busy-codex":
            turn, release = "busy-running-turn", "release-busy-turn"
        else:
            started += 1
            turn, release = f"busy-next-{started}", f"release-next-{started}"
        result = {"turn": {"id": turn}}
        threading.Thread(target=complete, args=(thread, turn, release), daemon=True).start()
        (workspace / f"started-{turn}").touch()
    if action == "turn/steer":
        turn = params["expectedTurnId"]
        result = {"turnId": turn}
        (workspace / f"steered-{turn}").touch()
    send({"id": request["id"], "result": result})
    if action == "turn/steer":
        send({"method": "item/started", "params": {
            "threadId": thread, "turnId": turn, "item": {
                "id": f"steered-input-{turn}", "type": "userMessage", "content": params["input"],
            },
        }})
