"""A stand-in for `codex app-server`: just enough JSON-RPC for the tests.

A turn streams "Hello" in two deltas, asks to run `npm test`, and finishes
with a reply that says whether the command was approved. The prompt "crash"
makes it exit mid-turn; "ask twice and wait" sends two approval requests at
once and then waits to be interrupted.
"""
import json
import os
import sys
import time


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
    if method == "initialize" and os.getenv("FAKE_FAIL_ONCE") and not os.path.exists(os.environ["FAKE_FAIL_ONCE"]):
        open(os.environ["FAKE_FAIL_ONCE"], "w").close()
        send({"id": message["id"], "error": {"code": -32000, "message": "still updating"}})
    elif method == "initialize":
        send({"id": message["id"], "result": {"userAgent": "fake"}})
    elif method == "initialized":
        continue
    elif method == "thread/list":
        send({"id": message["id"], "result": {"data": [
            {"id": "thr_a", "preview": "Fix the login bug", "cwd": "C:/work/app"},
            {"id": "thr_b", "preview": "", "name": "Release notes"},
        ], "nextCursor": None}})
    elif method == "thread/start":
        time.sleep(float(os.getenv("FAKE_SLOW_START", "0")))
        assert message["params"]["approvalPolicy"] == "on-request"
        assert message["params"]["sandbox"] == "workspace-write"
        send({"id": message["id"], "result": {"thread": {"id": "thr_new"}}})
    elif method == "thread/resume":
        assert message["params"]["approvalPolicy"] == "on-request"
        send({"id": message["id"], "result": {"thread": {"id": message["params"]["threadId"]}}})
    elif method == "turn/start":
        thread = message["params"]["threadId"]
        text = (message["params"].get("input") or [{}])[0].get("text", "")
        send({"id": message["id"], "result": {"turn": {"id": "turn_1"}}})
        send({"method": "turn/started", "params": {"threadId": thread, "turn": {"id": "turn_1"}}})
        if text == "crash":
            sys.stderr.write("fatal: signed out\n")
            sys.stderr.flush()
            sys.exit(3)
        if text in ("fail", "show the token"):
            if text == "fail":
                turn = {"id": "turn_1", "status": "failed", "error": {"message": "You've hit your usage limit."}}
            else:
                send({"method": "item/completed", "params": {"threadId": thread, "turnId": "turn_1", "item": {
                    "type": "agentMessage", "id": "m1", "text": "token=" + os.getenv("TELEGRAM_BOT_TOKEN", "none")}}})
                turn = {"id": "turn_1", "status": "completed"}
            send({"method": "turn/completed", "params": {"threadId": thread, "turn": turn}})
            continue
        if text == "ask twice and wait":
            # Two approvals at once, then wait for an interrupt.
            for request_id, command in ((901, "npm test"), (902, "npm run build")):
                send({"id": request_id, "method": "item/commandExecution/requestApproval", "params": {
                    "threadId": thread, "turnId": "turn_1", "itemId": f"c{request_id}", "command": command}})
            while True:
                incoming = read()
                if incoming.get("method") == "turn/interrupt":
                    send({"id": incoming["id"], "result": {}})
                    send({"method": "turn/completed", "params": {"threadId": thread, "turn": {"id": "turn_1", "status": "interrupted"}}})
                    break
            continue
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
