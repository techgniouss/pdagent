"""Antigravity through Google's official ACP agent (``agy acp``).

ACP (Agent Client Protocol) is JSON-RPC over stdio. Unlike ``agy -p``
(headless), it lets the agent ask the client for permission mid-task with
``session/request_permission``, so every Antigravity approval goes to
Telegram as Approve / Decline buttons. T3 Code drives Antigravity the same
way.

The user's normal Antigravity CLI sign-in is used (sign in once with ``agy``).
We advertise no file-system or terminal capabilities, so the agent uses its
own tools and asks before acting as its settings require.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from pocket_desk_agent.integrations import tools
from pocket_desk_agent.integrations.base import Approve, OnText, TurnResult
from pocket_desk_agent.integrations.rpc import RpcError, StdioJsonRpc

logger = logging.getLogger(__name__)

TURN_TIMEOUT_SECS = 60 * 60
ACP_PROTOCOL_VERSION = 1


class _Prompt:
    def __init__(self, on_text: OnText, approve: Approve) -> None:
        self.on_text = on_text
        self.approve = approve
        self.text = ""
        self.tool_titles: dict[str, str] = {}


def pick_option(options: list[dict], approved: bool) -> Optional[str]:
    """The one-time allow/reject option id. Never an "always" option."""
    wanted = "allow_once" if approved else "reject_once"
    for option in options:
        if option.get("kind") == wanted and option.get("optionId"):
            return str(option["optionId"])
    if not approved:
        for option in options:
            if option.get("kind") == "reject_always" and option.get("optionId"):
                return str(option["optionId"])
    return None


class AntigravityBackend:
    name = "Antigravity"

    def __init__(self) -> None:
        self.rpc: Optional[StdioJsonRpc] = None
        self.cwd: Optional[str] = None
        self._start_lock = asyncio.Lock()
        self._prompts: dict[str, _Prompt] = {}
        self._active: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self.can_load = False

    @staticmethod
    def available() -> bool:
        return tools.which("agy") is not None

    async def _ensure(self, cwd: str) -> StdioJsonRpc:
        async with self._start_lock:
            # One agy process serves every folder: each session names its own
            # cwd, so a second folder must not restart (and cut off) a running one.
            if self.rpc is not None and self.rpc.running:
                return self.rpc
            if self.rpc is not None:
                await self.rpc.close()
            # Sessions belonged to the old process.
            self._prompts.clear()
            self._active.clear()
            exe = tools.which("agy")
            if not exe:
                raise RpcError("The Antigravity CLI (agy) isn't installed on this PC.")
            self.rpc = StdioJsonRpc(
                tools.checked_argv(exe, ["acp"]),
                cwd=cwd,
                with_jsonrpc_field=True,
                on_notification=self._on_notification,
                on_request=self._on_request,
                name="agy acp",
            )
            self.cwd = cwd
            await self.rpc.start()
            result = await self.rpc.request(
                "initialize",
                {
                    "protocolVersion": ACP_PROTOCOL_VERSION,
                    "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                },
                timeout=60,
            )
            self.can_load = bool(((result or {}).get("agentCapabilities") or {}).get("loadSession"))
            return self.rpc

    async def close(self) -> None:
        if self.rpc is not None:
            await self.rpc.close()
        self.rpc = None

    async def run(
        self,
        prompt: str,
        *,
        cwd: str,
        session_id: Optional[str],
        on_text: OnText,
        approve: Approve,
    ) -> TurnResult:
        rpc = await self._ensure(cwd)
        notes: list[str] = []
        if session_id and session_id in self._active:
            raise RpcError("That Antigravity conversation is already working on a message. Wait for it, or stop it first.")
        if session_id and session_id not in self._prompts:
            # Started by an earlier agy process (the bot or agy restarted).
            if self.can_load:
                try:
                    await rpc.request("session/load", {"sessionId": session_id, "cwd": cwd, "mcpServers": []}, timeout=60)
                except RpcError as exc:
                    notes.append(f"Couldn't reopen the earlier conversation ({exc}); started a new one.")
                    session_id = None
            else:
                notes.append("Antigravity restarted and can't reopen the earlier conversation, so this is a new one.")
                session_id = None
        if not session_id:
            try:
                created = await rpc.request("session/new", {"cwd": cwd, "mcpServers": []}, timeout=60)
            except RpcError as exc:
                if "auth" in str(exc).lower():
                    raise RpcError("Antigravity needs you to sign in once on the PC: run agy in a terminal.") from exc
                raise
            session_id = str((created or {}).get("sessionId") or "")
            if not session_id:
                raise RpcError("Antigravity didn't return a session id.")
        state = _Prompt(on_text, approve)
        self._prompts[session_id] = state
        self._active.add(session_id)
        status = "completed"
        try:
            result = await rpc.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]},
                timeout=TURN_TIMEOUT_SECS,
            )
            reason = str((result or {}).get("stopReason") or "end_turn")
            if reason == "cancelled":
                status = "interrupted"
            elif reason not in {"end_turn", "max_tokens", "max_turn_requests"}:
                status = "failed" if reason == "refusal" else "completed"
        except asyncio.TimeoutError:
            await self.stop(session_id)
            status = "interrupted"
        finally:
            self._active.discard(session_id)
            # Keep the session known so the next message continues it.
            self._prompts[session_id] = _Prompt(_noop_text, _deny)
        return TurnResult(session_id=session_id, text=state.text, status=status, notes=notes)

    async def stop(self, session_id: str) -> bool:
        if self.rpc is None or not self.rpc.running:
            return False
        try:
            await self.rpc.notify("session/cancel", {"sessionId": session_id})
        except RpcError:
            return False
        return True

    async def stop_running(self) -> bool:
        stopped = False
        for session_id in list(self._active):
            stopped = await self.stop(session_id) or stopped
        return stopped

    def _on_notification(self, method: str, params: dict) -> None:
        if method != "session/update":
            return
        state = self._prompts.get(str(params.get("sessionId") or ""))
        update = params.get("update") or {}
        if state is None:
            return
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") == "text":
                state.text += str(content.get("text") or "")
                task = asyncio.get_running_loop().create_task(state.on_text(state.text))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        elif kind in {"tool_call", "tool_call_update"} and update.get("toolCallId") and update.get("title"):
            state.tool_titles[str(update["toolCallId"])] = str(update["title"])

    async def _on_request(self, method: str, params: dict) -> Any:
        if method == "session/request_permission":
            state = self._prompts.get(str(params.get("sessionId") or ""))
            options = [o for o in params.get("options") or [] if isinstance(o, dict)]
            tool_call = params.get("toolCall") or {}
            title = tool_call.get("title") or (state.tool_titles.get(str(tool_call.get("toolCallId"))) if state else "")
            summary = str(title or "Antigravity wants to use a tool.")
            raw = tool_call.get("rawInput")
            if isinstance(raw, dict):
                detail = raw.get("command") or raw.get("CommandLine") or raw.get("path") or raw.get("file_path")
                if detail:
                    summary += f"\n\n{detail}"
            approved = await state.approve(summary) if state is not None else False
            option_id = pick_option(options, approved)
            if option_id is None:
                return {"outcome": {"outcome": "cancelled"}}
            return {"outcome": {"outcome": "selected", "optionId": option_id}}
        if method.startswith("fs/") or method.startswith("terminal/"):
            raise RpcError("Pocket Desk Agent doesn't provide this capability.", code=-32601)
        raise RpcError(f"Pocket Desk Agent doesn't handle {method}", code=-32601)


async def _noop_text(_text: str) -> None:
    return None


async def _deny(_summary: str) -> bool:
    return False


backend = AntigravityBackend()
