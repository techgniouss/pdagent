"""A stand-in for `agy acp` (Agent Client Protocol over stdio)."""
import json
import sys


def send(message):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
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
        send({"id": message["id"], "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": False}}})
    elif method == "session/new":
        send({"id": message["id"], "result": {"sessionId": "ses_1"}})
    elif method == "session/prompt":
        sid = message["params"]["sessionId"]
        send({"method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Working. "}}}})
        send({"id": 77, "method": "session/request_permission", "params": {
            "sessionId": sid,
            "toolCall": {"toolCallId": "t1", "title": "Run shell command", "rawInput": {"command": "rm -rf build"}},
            "options": [
                {"optionId": "always", "name": "Always allow", "kind": "allow_always"},
                {"optionId": "once", "name": "Allow", "kind": "allow_once"},
                {"optionId": "no", "name": "Reject", "kind": "reject_once"},
            ]}})
        answer = read()
        if answer.get("method") == "session/cancel":
            answer = read()  # a cancelled turn ends once its open question is answered
        outcome = answer["result"]["outcome"]
        picked = outcome.get("optionId", outcome["outcome"])
        send({"method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"Picked {picked}."}}}})
        send({"id": message["id"], "result": {"stopReason": "cancelled" if picked == "cancelled" else "end_turn"}})
    elif method == "session/cancel":
        continue
    elif "id" in message:
        send({"id": message["id"], "error": {"code": -32601, "message": "unknown"}})
