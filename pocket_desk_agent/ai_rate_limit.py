"""Stays inside an AI provider's request limit, and stops asking once it's hit.

NVIDIA's hosted models are a trial service whose limits vary by model and by
how busy it is, and its "429 Too Many Requests" answers usually don't say how
long to wait. Asking again and again uses up more of the same allowance, so:

* ``wait_for_slot`` spaces requests out over a sliding minute;
* ``note_limited`` pauses the provider after a 429 that one retry didn't
  clear. Until the pause ends nothing is sent, so the next message goes to
  another provider (or tells the user) at once instead of waiting.

State is kept per key and model, because the limits are: another key or
another model starts fresh. It is used from worker threads, hence the lock.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Optional

_WINDOW_SECS = 60.0
_FIRST_PAUSE_SECS = 60.0
_MAX_PAUSE_SECS = 15 * 60.0


def retry_after_seconds(headers: Any) -> Optional[float]:
    """The wait a ``Retry-After`` header asks for (seconds or a date), or None."""
    value = str((headers or {}).get("Retry-After") or "").strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    # "nan" and "inf" parse as floats but aren't a wait.
    return seconds if 0 <= seconds < float("inf") else (0.0 if seconds < 0 else None)


def wait_text(seconds: float) -> str:
    """"40 seconds", "1 minute", "15 minutes": rounded up, for people."""
    if seconds < 55:
        return f"{max(1, int(-(-seconds // 1)))} seconds"
    minutes = max(1, int(-(-(seconds - 5) // 60)))
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


class ProviderLimiter:
    """One provider's sliding window and pauses."""

    def __init__(self, requests_per_minute: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.requests_per_minute = max(1, int(requests_per_minute))
        self._clock = clock
        self._lock = threading.Lock()
        self._sent: dict[str, deque[float]] = {}
        self._paused_until: dict[str, float] = {}
        self._strikes: dict[str, int] = {}

    @staticmethod
    def key(api_key: str, model: str) -> str:
        # Only a digest: the API key itself never sits in another structure.
        return hashlib.sha256(f"{api_key}\n{model}".encode("utf-8")).hexdigest()

    def paused_for(self, key: str) -> float:
        """Seconds left of a pause; 0 when requests may be sent."""
        with self._lock:
            return max(0.0, self._paused_until.get(key, 0.0) - self._clock())

    def was_limited(self, key: str) -> bool:
        """True while the last answer for this key was "too many requests"."""
        with self._lock:
            return self._strikes.get(key, 0) > 0

    def reserve(self, key: str) -> float:
        """Take the next free place in the window; seconds to wait for it."""
        with self._lock:
            now = self._clock()
            sent = self._sent.setdefault(key, deque())
            while sent and now - sent[0] >= _WINDOW_SECS:
                sent.popleft()
            at = now
            if len(sent) >= self.requests_per_minute:
                at = max(now, sent[-self.requests_per_minute] + _WINDOW_SECS)
            sent.append(at)
            return at - now

    def note_limited(self, key: str, retry_after: Optional[float]) -> float:
        """Pause after a 429; returns the pause. It doubles while 429s go on."""
        with self._lock:
            strikes = self._strikes.get(key, 0)
            self._strikes[key] = strikes + 1
            pause = min(_FIRST_PAUSE_SECS * (2 ** min(strikes, 10)), _MAX_PAUSE_SECS)
            if retry_after is not None:
                # The server knows better, but a wrong or huge value must not
                # switch the provider off for the day.
                pause = min(max(retry_after, 1.0), _MAX_PAUSE_SECS)
            self._paused_until[key] = self._clock() + pause
            return pause

    def note_ok(self, key: str) -> None:
        with self._lock:
            self._strikes.pop(key, None)
            self._paused_until.pop(key, None)

    def clear_pause(self, key: str) -> None:
        """Let one request through now (the user pressed Test)."""
        with self._lock:
            self._paused_until.pop(key, None)
