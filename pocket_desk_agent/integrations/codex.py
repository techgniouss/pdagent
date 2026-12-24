"""Codex through its official app-server (``codex app-server``).

One app-server process serves the bot. Threads are Codex's own: the Windows
Codex app and the Codex CLI keep them in the same ``~/.codex`` folder, so
threads started there can be listed and continued here.

Threads started from Telegram ask for approval (``approvalPolicy:
on-request``) and write only inside the folder (``sandbox: workspace-write``).
Every command or file change Codex wants approved arrives here as an
approval request and goes to Telegram as Approve / Decline buttons.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from pocket_desk_agent.integrations import tools
from pocket_desk_agent.integrations.approvals import turn_timeout
from pocket_desk_agent.integrations.base import Approve, Job, OnText, SessionInfo, TurnResult, short
from pocket_desk_agent.integrations.rpc import RpcError, StdioJsonRpc

logger = logging.getLogger(__name__)

TURN_TIMEOUT_SECS = 60 * 60


class _Turn:
    def __init__(self, thread_id: str, on_text: OnText, approve: Approve) -> None:
        self.thread_id = thread_id
        self.on_text = on_text
        self.approve = approve
        self.turn_id: Optional[str] = None
        self.parts: dict[str, str] = {}  # agent message item id -> text
        self.order: list[str] = []
        self.files: dict[str, list[str]] = {}  # file change item id -> paths
        self.stop_requested = False
        self.failure = ""
        self.done = asyncio.get_running_loop().create_future()
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def show(self) -> None:
        self.spawn(self.on_text(self.text()))

    def text(self) -> str:
        return "\n\n".join(self.parts[i] for i in self.order if self.parts.get(i))


def _error_text(error: Any) -> str:
    if isinstance(error, dict):
        return str(error.get("message") or "").strip()[:600]
    return str(error or "").strip()[:600]


class CodexBackend:
    name = "Codex"

    def __init__(self) -> None:
        self.rpc: Optional[StdioJsonRpc] = None
        self._start_lock = asyncio.Lock()
        self._loaded: set[str] = set()
        self._turns: dict[str, _Turn] = {}
        self._jobs: dict[int, Job] = {}  # user id -> what they have running

    @staticmethod
    def available() -> bool:
        return tools.find_codex() is not None

    async def _ensure(self) -> StdioJsonRpc:
        async with self._start_lock:
            if self.rpc is not None and self.rpc.running:
                return self.rpc
            exe = await asyncio.to_thread(tools.find_codex)
            if not exe:
                raise RpcError("Codex isn't installed on this PC.")
            from pocket_desk_agent import __version__

            rpc = StdioJsonRpc(
                tools.checked_argv(exe, ["app-server"]),
                with_jsonrpc_field=False,
                on_notification=self._on_notification,
                on_request=self._on_request,
                on_exit=self._on_exit,
                name="codex app-server",
            )
            self._loaded.clear()
            try:
                await rpc.start()
                await rpc.request(
                    "initialize",
                    {"clientInfo": {"name": "pocket_desk_agent", "title": "Pocket Desk Agent", "version": __version__}},
                )
                await rpc.notify("initialized")
            except BaseException:
                # A half-started one would refuse every later message.
                await rpc.close()
                raise
            self.rpc = rpc
            return rpc

    async def close(self) -> None:
        if self.rpc is not None:
            await self.rpc.close()
        self.rpc = None

    async def list_sessions(self, limit: int = 8) -> list[SessionInfo]:
        rpc = await self._ensure()
        params: dict[str, Any] = {"limit": limit, "sortKey": "updated_at"}
        try:
            result = await rpc.request("thread/list", params)
        except RpcError:
            result = await rpc.request("thread/list", {"limit": limit})
        threads = []
        for item in (result or {}).get("data") or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            title = item.get("name") or item.get("preview") or "(untitled)"
            folder = str(item.get("cwd") or "")
            label = short(title, 40) + (f" · {folder.replace(chr(92), '/').rstrip('/').split('/')[-1]}" if folder else "")
            threads.append(SessionInfo(id=str(item["id"]), title=label))
        return threads

    async def _start_thread(self, cwd: str) -> str:
        rpc = await self._ensure()
        result = await rpc.request(
            "thread/start",
            {
                "cwd": cwd,
                "approvalPolicy": "on-request",
                "sandbox": "workspace-write",
                "serviceName": "pocket_desk_agent",
            },
        )
        thread_id = str(((result or {}).get("thread") or {}).get("id") or "")
        if not thread_id:
            raise RpcError("Codex didn't return a thread id.")
        self._loaded.add(thread_id)
        return thread_id

    async def _resume(self, thread_id: str) -> None:
        if thread_id in self._loaded:
            return
        rpc = await self._ensure()
        await rpc.request("thread/resume", {
            "threadId": thread_id, "excludeTurns": True,
            # Same rules as a new thread; otherwise the PC's own config decides
            # whether Codex asks at all.
            "approvalPolicy": "on-request", "sandbox": "workspace-write",
        })
        self._loaded.add(thread_id)

    async def run(
        self,
        prompt: str,
        *,
        cwd: str,
        session_id: Optional[str],
        on_text: OnText,
        approve: Approve,
        user_id: int = 0,
    ) -> TurnResult:
        if session_id and session_id in self._turns:
            raise RpcError("That Codex thread is already working on a message. Wait for it, or stop it first.")
        job = self._jobs[user_id] = Job()
        try:
            rpc = await self._ensure()
            thread_id = session_id or await self._start_thread(cwd)
            await self._resume(thread_id)
            if job.stop_requested:
                return TurnResult(session_id=thread_id, text="", status="interrupted", notes=[])
            turn = _Turn(thread_id, on_text, approve)
            self._turns[thread_id] = turn
            job.session_id = thread_id
            try:
                result = await rpc.request(
                    "turn/start",
                    {"threadId": thread_id, "input": [{"type": "text", "text": prompt}]},
                )
                turn.turn_id = str(((result or {}).get("turn") or {}).get("id") or "") or turn.turn_id
                if turn.stop_requested:
                    await self._interrupt(turn)
                status = await asyncio.wait_for(turn.done, turn_timeout(TURN_TIMEOUT_SECS))
            except asyncio.TimeoutError:
                await self.stop(thread_id)
                status = "interrupted"
            finally:
                self._turns.pop(thread_id, None)
        finally:
            if self._jobs.get(user_id) is job:
                self._jobs.pop(user_id, None)
        notes = []
        if status == "failed" and turn.failure:
            notes.append(turn.failure)
        return TurnResult(session_id=thread_id, text=turn.text(), status=status, notes=notes)

    async def _interrupt(self, turn: _Turn) -> bool:
        if self.rpc is None or not turn.turn_id:
            return False
        try:
            await self.rpc.request("turn/interrupt", {"threadId": turn.thread_id, "turnId": turn.turn_id}, timeout=15)
        except (RpcError, asyncio.TimeoutError):
            return False
        return True

    async def stop(self, thread_id: str) -> bool:
        turn = self._turns.get(thread_id)
        if turn is None:
            return False
        if not turn.turn_id:
            # The turn is starting and has no id yet: interrupt it as soon as it has one.
            turn.stop_requested = True
            return True
        return await self._interrupt(turn)

    async def stop_running(self, user_id: int = 0) -> bool:
        """Stop what this user has running, also while it is still starting."""
        job = self._jobs.get(user_id)
        if job is None:
            return False
        job.stop_requested = True
        return await self.stop(job.session_id) if job.session_id else True

    # ── events from app-server ──────────────────────────────────────────
    def _on_exit(self, reason: str) -> None:
        """app-server stopped (crash, sign-out…): end every running turn now."""
        self._loaded.clear()
        for turn in list(self._turns.values()):
            if not turn.done.done():
                turn.failure = f"Codex stopped unexpectedly ({reason})."
                turn.done.set_result("failed")

    def _on_notification(self, method: str, params: dict) -> None:
        if method == "error" and not params.get("threadId") and len(self._turns) == 1:
            params = {**params, "threadId": next(iter(self._turns))}
        turn = self._turns.get(str(params.get("threadId") or ""))
        if turn is None:
            return
        if method == "error":
            # The reason (signed out, limit reached…); the turn's end follows.
            turn.failure = _error_text(params.get("error") or params) or turn.failure
        elif method == "turn/started":
            turn.turn_id = str((params.get("turn") or {}).get("id") or turn.turn_id or "")
            if turn.stop_requested and turn.turn_id:
                turn.spawn(self._interrupt(turn))
        elif method == "item/agentMessage/delta":
            item_id = str(params.get("itemId") or "")
            if item_id not in turn.parts:
                turn.parts[item_id] = ""
                turn.order.append(item_id)
            turn.parts[item_id] += str(params.get("delta") or "")
            turn.show()
        elif method in {"item/started", "item/completed"}:
            item = params.get("item") or {}
            item_type = item.get("type")
            item_id = str(item.get("id") or "")
            if item_type == "agentMessage" and method == "item/completed":
                if item_id not in turn.parts:
                    turn.order.append(item_id)
                turn.parts[item_id] = str(item.get("text") or turn.parts.get(item_id, ""))
                turn.show()
            elif item_type == "fileChange":
                paths = [str(c.get("path")) for c in item.get("changes") or [] if isinstance(c, dict) and c.get("path")]
                if paths:
                    turn.files[item_id] = paths
        elif method == "turn/completed":
            ended = params.get("turn") or {}
            status = str(ended.get("status") or "completed")
            turn.failure = _error_text(ended.get("error")) or turn.failure
            if not turn.done.done():
                turn.done.set_result(status)

    async def _on_request(self, method: str, params: dict) -> Any:
        turn = self._turns.get(str(params.get("threadId") or ""))
        if method == "item/commandExecution/requestApproval":
            command = params.get("command") or ""
            if isinstance(command, list):
                command = " ".join(str(part) for part in command)
            summary = f"Run this command?\n\n{command}"
            if params.get("cwd"):
                summary += f"\n\nIn: {params['cwd']}"
            if params.get("reason"):
                summary += f"\nWhy: {params['reason']}"
            approved = await self._ask(turn, summary)
            return {"decision": "accept" if approved else "decline"}
        if method == "item/fileChange/requestApproval":
            paths = (turn.files.get(str(params.get("itemId") or "")) if turn else None) or []
            summary = "Change these files?\n\n" + ("\n".join(paths[:15]) if paths else "(file list not available)")
            if len(paths) > 15:
                summary += f"\n…and {len(paths) - 15} more"
            if params.get("grantRoot"):
                summary += f"\n\nIt also asks to write anywhere under: {params['grantRoot']}"
            if params.get("reason"):
                summary += f"\nWhy: {params['reason']}"
            approved = await self._ask(turn, summary)
            return {"decision": "accept" if approved else "decline"}
        # Older protocol names, still sent by some Codex versions.
        if method in {"execCommandApproval", "applyPatchApproval"}:
            command = params.get("command") or params.get("fileChanges") or ""
            if isinstance(command, list):
                command = " ".join(str(part) for part in command)
            elif isinstance(command, dict):
                command = "\n".join(str(path) for path in command)
            approved = await self._ask(turn, f"{'Run this command' if method == 'execCommandApproval' else 'Apply these changes'}?\n\n{command}")
            return {"decision": "approved" if approved else "denied"}
        raise RpcError(f"Pocket Desk Agent doesn't handle {method}", code=-32601)

    @staticmethod
    async def _ask(turn: Optional[_Turn], summary: str) -> bool:
        if turn is None:
            return False  # not a turn started from Telegram: never approve blindly
        return await turn.approve(summary)


backend = CodexBackend()
