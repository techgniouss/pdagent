"""One-time Yes/No confirmations for risky Telegram buttons.

A fixed ``callback_data`` such as ``confirm_shutdown`` stays tappable forever:
a "Yes, shutdown" button scrolled up from last week would still power the PC
off. Each confirmation now carries a random nonce that works once, only for
the user who asked, and only for a few minutes.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

CONFIRM_TTL_SECS = 300
_PREFIX = "cfm"


@dataclass
class _Pending:
    action: str
    user_id: int
    expires_at: float


_pending: dict[str, _Pending] = {}


def _purge() -> None:
    now = time.time()
    for nonce in [n for n, p in _pending.items() if p.expires_at < now]:
        _pending.pop(nonce, None)


def confirm_keyboard(action: str, user_id: int, yes_label: str, no_label: str = "❌ Cancel") -> InlineKeyboardMarkup:
    """Yes/No keyboard whose Yes works once, for ``user_id``, for CONFIRM_TTL_SECS."""
    _purge()
    nonce = secrets.token_urlsafe(9)
    _pending[nonce] = _Pending(action=action, user_id=user_id, expires_at=time.time() + CONFIRM_TTL_SECS)
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(yes_label, callback_data=f"{_PREFIX}:y:{action}:{nonce}"),
            InlineKeyboardButton(no_label, callback_data=f"{_PREFIX}:n:{action}:{nonce}"),
        ]]
    )


def is_confirm_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(f"{_PREFIX}:")


def parse_confirm_callback(data: str, user_id: int) -> tuple[Optional[str], Optional[bool], str]:
    """Return ``(action, approved, error)``; ``action`` is None when invalid.

    The nonce is consumed by either button, so a confirmation runs at most once.
    """
    _purge()
    parts = data.split(":", 3)
    if len(parts) != 4:
        return None, None, "This button is not valid anymore."
    _, choice, action, nonce = parts
    pending = _pending.get(nonce)
    if pending is None or pending.action != action:
        return None, None, "This confirmation expired. Run the command again."
    if pending.user_id != user_id:
        return None, None, "Only the person who asked can confirm this."
    _pending.pop(nonce, None)
    return action, choice == "y", ""
