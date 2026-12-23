"""Talk to the Claude, Codex and Antigravity desktop apps themselves.

Needs only the desktop app and agent-desktop (Windows UI Automation), no
separate command line tool: the message is typed into the app's chat box and
sent, the reply is read back from the window as it appears, and any approval
prompt the app shows meanwhile comes to Telegram as Approve / Decline buttons
(the same handling as /watchperm ask mode, so "Always allow" is never pressed).

The chat box names below were seen with agent-desktop 1.4.1 for Claude;
for Codex and Antigravity the single text field in the window is used when no
known name matches. That is what the PC test plan checks.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 8000
POLL_SECS = 3.0
QUIET_SECS = 20.0  # no change for this long, and no prompt showing: the reply is done
MAX_WAIT_SECS = 30 * 60


@dataclass(frozen=True)
class AppSpec:
    key: str
    app: str  # agent-desktop's --app name
    title: str
    box_names: tuple[str, ...]


APPS: dict[str, AppSpec] = {
    "claude": AppSpec("claude", "Claude", "Claude", ("Prompt",)),
    "codex": AppSpec("codex", "Codex", "Codex", ("Ask Codex anything", "Message Codex", "Prompt", "Message")),
    "antigravity": AppSpec("antigravity", "Antigravity", "Antigravity", ("Ask anything", "Message", "Prompt", "Chat input")),
}
ALIASES = {"agy": "antigravity", "cdx": "codex", "claudeapp": "claude"}


def resolve(name: str) -> Optional[AppSpec]:
    key = (name or "").strip().lower()
    return APPS.get(ALIASES.get(key, key))


def any_app(name: str) -> Optional[AppSpec]:
    """Any other app by its agent-desktop name: its single text field is used."""
    name = (name or "").strip()
    if not name or len(name) > 60 or name.startswith("-"):
        return None
    return AppSpec(name.lower(), name, name, ())


def find_chat_box(spec: AppSpec):
    """The app's message box: a known name first, else the only text field."""
    from pocket_desk_agent import agent_desktop

    # One look for all of them: in a long chat each look takes seconds.
    fields = agent_desktop.find_elements(spec.app, role="textfield", limit=0)
    for name in spec.box_names:
        exact = [f for f in fields if f.name.strip().lower() == name.lower()]
        if len(exact) == 1:
            return exact[0]
    return fields[0] if len(fields) == 1 else None


def send(spec: AppSpec, text: str) -> tuple[bool, str]:
    """Type ``text`` into the app's chat box and send it. Blocking."""
    from pocket_desk_agent import agent_desktop

    if not agent_desktop.is_available():
        return False, "This needs agent-desktop. Send /setup agent-desktop and I'll install it."
    text = (text or "").strip()
    if not text:
        return False, "There's no message to send."
    if len(text) > MAX_MESSAGE_CHARS:
        return False, f"That message is too long for the app's chat box (over {MAX_MESSAGE_CHARS} characters)."
    box = find_chat_box(spec)
    if box is None:
        hint = " Open Antigravity with /openantigravity so its window can be read." if spec.key == "antigravity" else ""
        return False, f"I couldn't find {spec.title}'s message box. Check that the app is open with a chat showing.{hint}"
    ok, error = agent_desktop.click(box.ref)
    if not ok:
        return False, f"Couldn't select {spec.title}'s message box: {error}"
    # Enter sends in these apps, so a line break is typed as Shift+Enter.
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if line:
            ok, error = agent_desktop.type_text(box.ref, line)
            if not ok:
                return False, f"Couldn't type into {spec.title}: {error}"
        if index < len(lines) - 1:
            agent_desktop.press("shift+return", app=spec.app)
    ok, error = agent_desktop.press("return", app=spec.app)
    if not ok:
        return False, f"Typed the message, but couldn't send it: {error}"
    return True, ""


def new_text(before: str, after: str) -> str:
    """What appeared after the message was sent (the reply, as far as the window shows)."""
    if not before:
        return after
    # Text that always stands at the bottom (a footer, the message box) is no reply.
    old, new = before.rstrip().splitlines(), after.rstrip().splitlines()
    while old and new and old[-1] == new[-1]:
        old.pop()
        new.pop()
    before, after = "\n".join(old), "\n".join(new)
    if after.startswith(before):
        return after[len(before):].strip()
    # The window scrolled: keep what follows the last line we had seen.
    tail = before.strip().splitlines()[-1] if before.strip() else ""
    if tail and tail in after:
        return after[after.rindex(tail) + len(tail):].strip()
    return after


async def follow_reply(
    spec: AppSpec,
    before: str,
    *,
    on_text: Callable[[str], Awaitable[None]],
    check_prompts: Callable[[], Awaitable[bool]],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    quiet_secs: float = QUIET_SECS,
    max_wait_secs: float = MAX_WAIT_SECS,
    stop: Optional[asyncio.Event] = None,
) -> tuple[str, str]:
    """Read the reply as it grows. Returns (reply, status).

    ``check_prompts`` surfaces approval prompts and returns True while one is
    showing; the reply isn't treated as finished while the app waits on one.
    """
    from pocket_desk_agent import agent_desktop

    start = last_change = clock()
    shown = ""
    while True:
        await sleep(POLL_SECS)
        if stop is not None and stop.is_set():
            return shown, "interrupted"
        now_text = await asyncio.to_thread(agent_desktop.last_text, spec.app, max_chars=6000)
        # An empty answer means the window couldn't be read just now, not that the reply is gone.
        reply = new_text(before, now_text) if now_text else shown
        waiting_on_prompt = await check_prompts()
        if reply != shown:
            shown = reply
            last_change = clock()
            await on_text(reply)
        elif waiting_on_prompt or not now_text:
            last_change = clock()
        if shown and clock() - last_change >= quiet_secs:
            return shown, "completed"
        if clock() - start >= max_wait_secs:
            return shown, "interrupted" if shown else "failed"
