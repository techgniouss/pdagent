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
from typing import Any, Optional

from pocket_desk_agent.integrations import tools
from pocket_desk_agent.integrations.base import Approve, Choose, OnText, TurnResult

logger = logging.getLogger(__name__)

TURN_TIMEOUT_SECS = 60 * 60


def describe_tool(tool_name: str, input_data: dict) -> str:
    """One readable line or block for an approval message."""
    if tool_name == "Bash":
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
        detail = json.dumps(input_data, ensure_ascii=False)[:600]
    except (TypeError, ValueError):
        detail = str(input_data)[:600]
    return f"Use {tool_name}?\n\n{detail}"


class ClaudeCodeBackend:
    name = "Claude Code"

    def __init__(self) -> None:
        self._clients: dict[int, Any] = {}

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

        options = ClaudeAgentOptions(
            cwd=cwd,
            permission_mode="default",
            can_use_tool=can_use_tool,
            resume=session_id or None,
            continue_conversation=bool(continue_last and not session_id),
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[keep_stream_open])]},
        )
        text_parts: list[str] = []
        result = TurnResult(session_id=session_id, text="")

        async def drive() -> None:
            async with ClaudeSDKClient(options=options) as client:
                self._clients[user_id] = client
                try:
                    await client.query(prompt)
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

        try:
            await asyncio.wait_for(drive(), TURN_TIMEOUT_SECS)
        except asyncio.TimeoutError:
            result.status = "interrupted"
        result.text = "\n\n".join(text_parts)
        return result

    async def stop(self, user_id: int) -> bool:
        client = self._clients.get(user_id)
        if client is None:
            return False
        try:
            await client.interrupt()
        except Exception as exc:
            logger.debug("Claude interrupt failed: %s", exc)
            return False
        return True


backend = ClaudeCodeBackend()
