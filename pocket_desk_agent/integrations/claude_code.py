"""Claude Code through Anthropic's Claude Agent SDK (``claude-agent-sdk``).

The SDK runs Claude Code on this PC with the user's own Claude sign-in. Every
tool use that Claude Code's permission rules don't already allow goes through
``can_use_tool``; this module turns it into Telegram Approve / Decline buttons.
When Claude asks a multiple-choice question (``AskUserQuestion``), the
choices become buttons too.

The SDK is optional: ``pip install claude-agent-sdk``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

from pocket_desk_agent.integrations import tools
from pocket_desk_agent.integrations.approvals import turn_timeout
from pocket_desk_agent.integrations.base import Approve, Choose, OnText, TurnResult

logger = logging.getLogger(__name__)

TURN_TIMEOUT_SECS = 60 * 60


def describe_tool(tool_name: str, input_data: dict) -> str:
    """One readable line or block for an approval message."""
    if tool_name in {"Bash", "PowerShell"}:
        text = f"Run this command?\n\n{input_data.get('command', '')}"
        if input_data.get("description"):
            text += f"\n\nWhy: {input_data['description']}"
        return text
    if tool_name in {"Write", "Edit", "MultiEdit", "NotebookEdit"}:
        path = input_data.get("file_path") or input_data.get("notebook_path") or ""
        verb = "Create or overwrite" if tool_name == "Write" else "Edit"
        return f"{verb} this file?\n\n{path}"
    if tool_name == "WebFetch":
        return f"Fetch this page?\n\n{input_data.get('url', '')}"
    try:
        detail = json.dumps(input_data, ensure_ascii=False, indent=1)
    except (TypeError, ValueError):
        detail = str(input_data)
    return f"Use {tool_name}?\n\n{detail}"


def _norm(path) -> str:
    return os.path.normcase(str(path)).replace("\\", "/").rstrip("/") or "/"


def folder_trusted(cwd: str, config_path: Optional[Path] = None) -> bool:
    """Whether the user already trusted ``cwd`` (or a folder above it) in Claude Code.

    Project settings can run hooks, so they are only loaded for folders the
    user said yes to in Claude Code's own trust prompt on the PC.
    """
    path = config_path or (Path.home() / ".claude.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return False
    trusted = {
        _norm(Path(p).absolute()) for p, v in projects.items() if isinstance(v, dict) and v.get("hasTrustDialogAccepted")
    }
    here = Path(cwd).absolute()
    return any(_norm(folder) in trusted for folder in (here, *here.parents))


UNTRUSTED_NOTE = (
    "This folder isn't trusted in Claude Code yet, so its project settings and CLAUDE.md weren't loaded. "
    "Open the folder once in Claude Code on the PC and say yes to trust it."
)


class ClaudeCodeBackend:
    name = "Claude Code"

    def __init__(self) -> None:
        self._clients: dict[int, Any] = {}
        self._running: set[int] = set()
        self._stop_requested: set[int] = set()

    @staticmethod
    def available() -> bool:
        return tools.claude_sdk_available()

    async def run(
        self,
        prompt: str,
        *,
        cwd: str,
        session_id: Optional[str],
        continue_last: bool = False,
        on_text: OnText,
        approve: Approve,
        choose: Choose,
        user_id: int = 0,
    ) -> TurnResult:
        from claude_agent_sdk import (  # type: ignore
            AssistantMessage,
            ClaudeAgentOptions,
            ClaudeSDKClient,
            ResultMessage,
            TextBlock,
        )
        from claude_agent_sdk.types import (  # type: ignore
            HookMatcher,
            PermissionResultAllow,
            PermissionResultDeny,
        )

        async def can_use_tool(tool_name: str, input_data: dict, context: Any):
            if tool_name == "AskUserQuestion":
                answers: dict[str, Any] = {}
                for question in input_data.get("questions") or []:
                    labels = [str(o.get("label")) for o in question.get("options") or [] if o.get("label")]
                    text = str(question.get("question") or "")
                    picked = await choose(text, labels) if labels else None
                    if picked is None:
                        return PermissionResultDeny(message="The user didn't answer the question.")
                    answers[text] = picked
                return PermissionResultAllow(
                    updated_input={"questions": input_data.get("questions") or [], "answers": answers}
                )
            if await approve(describe_tool(tool_name, input_data)):
                return PermissionResultAllow(updated_input=input_data)
            return PermissionResultDeny(message="The user declined this in Telegram.")

        async def keep_stream_open(_input, _tool_use_id, _context):
            # Needed by the SDK so can_use_tool is consulted in streaming mode.
            return {"continue_": True}

        trusted = folder_trusted(cwd)
        options = ClaudeAgentOptions(
            cwd=cwd,
            # Behave like Claude Code on the PC: its own system prompt and tools,
            # and the user's settings and CLAUDE.md files (project ones only in
            # folders already trusted there). Anything those settings don't
            # already allow comes to Telegram.
            system_prompt={"type": "preset", "preset": "claude_code"},
            setting_sources=["user", "project", "local"] if trusted else ["user"],
            permission_mode="default",
            can_use_tool=can_use_tool,
            resume=session_id or None,
            # The SDK adds these to the bot's own environment, so the bot's
            # keys can only be blanked, not left out.
            env={name: "" for name in tools.secret_names(from_bot_files=True) if os.environ.get(name)},
            continue_conversation=bool(continue_last and not session_id),
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[keep_stream_open])]},
        )
        text_parts: list[str] = []
        result = TurnResult(session_id=session_id, text="", notes=[] if trusted else [UNTRUSTED_NOTE])

        async def drive() -> None:
            async with ClaudeSDKClient(options=options) as client:
                self._clients[user_id] = client
                try:
                    await client.query(prompt)
                    if user_id in self._stop_requested:
                        await client.interrupt()
                    async for message in client.receive_response():
                        if isinstance(message, AssistantMessage):
                            for block in message.content:
                                if isinstance(block, TextBlock) and block.text:
                                    text_parts.append(block.text)
                                    await on_text("\n\n".join(text_parts))
                        elif isinstance(message, ResultMessage):
                            result.session_id = getattr(message, "session_id", None) or result.session_id
                            if getattr(message, "is_error", False):
                                result.status = "failed"
                            final = getattr(message, "result", None)
                            if final and not text_parts:
                                text_parts.append(str(final))
                finally:
                    self._clients.pop(user_id, None)

        self._running.add(user_id)
        self._stop_requested.discard(user_id)
        try:
            await asyncio.wait_for(drive(), turn_timeout(TURN_TIMEOUT_SECS))
        except asyncio.TimeoutError:
            result.status = "interrupted"
        except Exception as exc:
            if type(exc).__name__ == "CLINotFoundError":
                raise RuntimeError(
                    "Claude Code itself isn't installed on this PC. Install it and sign in once with: claude"
                ) from exc
            raise
        finally:
            self._running.discard(user_id)
            if user_id in self._stop_requested:
                self._stop_requested.discard(user_id)
                if result.status == "completed":
                    result.status = "interrupted"
        result.text = "\n\n".join(text_parts)
        return result

    async def stop(self, user_id: int) -> bool:
        client = self._clients.get(user_id)
        if client is None:
            if user_id in self._running:
                # Still connecting: stop as soon as the session is up.
                self._stop_requested.add(user_id)
                return True
            return False
        self._stop_requested.add(user_id)
        try:
            await client.interrupt()
        except Exception as exc:
            logger.debug("Claude interrupt failed: %s", exc)
            return False
        return True


backend = ClaudeCodeBackend()
