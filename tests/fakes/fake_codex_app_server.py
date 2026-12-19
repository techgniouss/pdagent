"""A stand-in for `codex app-server`: just enough JSON-RPC for the tests.

A turn streams "Hello" in two deltas, asks to run `npm test`, and finishes
with a reply that says whether the command was approved.
"""
import json
import sys


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    return json.loads(line)


while True:
    message = read()
    method = message.get("method")
    if method == "initialize":
        send({"id": message["id"], "result": {"userAgent": "fake"}})
    elif method == "initialized":
        continue
    elif method == "thread/list":
        send({"id": message["id"], "result": {"data": [
            {"id": "thr_a", "preview": "Fix the login bug", "cwd": "C:/work/app"},
            {"id": "thr_b", "preview": "", "name": "Release notes"},
        ], "nextCursor": None}})
    elif method == "thread/start":
        assert message["params"]["approvalPolicy"] == "on-request"
        assert message["params"]["sandbox"] == "workspace-write"
        send({"id": message["id"], "result": {"thread": {"id": "thr_new"}}})
    elif method == "thread/resume":
        send({"id": message["id"], "result": {"thread": {"id": message["params"]["threadId"]}}})
    elif method == "turn/start":
        thread = message["params"]["threadId"]
        send({"id": message["id"], "result": {"turn": {"id": "turn_1"}}})
        send({"method": "turn/started", "params": {"threadId": thread, "turn": {"id": "turn_1"}}})
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread, "turnId": "turn_1", "itemId": "m1", "delta": "Hel"}})
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread, "turnId": "turn_1", "itemId": "m1", "delta": "lo"}})
        send({"id": 900, "method": "item/commandExecution/requestApproval", "params": {
            "threadId": thread, "turnId": "turn_1", "itemId": "c1", "command": "npm test", "cwd": "C:/work/app"}})
        answer = read()
        assert answer["id"] == 900
        decision = answer["result"]["decision"]
        send({"method": "item/completed", "params": {"threadId": thread, "turnId": "turn_1",
              "item": {"type": "agentMessage", "id": "m2", "text": f"Command {decision}."}}})
        send({"method": "turn/completed", "params": {"threadId": thread, "turn": {"id": "turn_1", "status": "completed"}}})
    elif "id" in message:
        send({"id": message["id"], "error": {"code": -32601, "message": "unknown"}})
