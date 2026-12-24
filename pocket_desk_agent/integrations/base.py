"""Shared types for the agent backends."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

# approve(summary) -> True to allow. Always shown to the user as Approve/Decline.
Approve = Callable[[str], Awaitable[bool]]
# choose(question, options) -> the chosen option, or None.
Choose = Callable[[str, list[str]], Awaitable[Optional[str]]]
# on_text(full_text_so_far) — called as the reply streams in.
OnText = Callable[[str], Awaitable[None]]


@dataclass
class TurnResult:
    session_id: Optional[str]
    text: str
    status: str = "completed"  # completed | interrupted | failed
    notes: list[str] = field(default_factory=list)


@dataclass
class Job:
    """One message being worked on, from the moment it was sent."""

    session_id: Optional[str] = None  # known once the agent has started
    stop_requested: bool = False


@dataclass
class SessionInfo:
    id: str
    title: str


def short(text: str, limit: int = 60) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
