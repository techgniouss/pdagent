"""Translate remote browser events into pyautogui input on the host.

Events are JSON dicts emitted by the viewer on ``/ws/input``. Coordinates
arrive normalized (0..1); we multiply by the live screen size so window
resolution changes mid-session are handled.

Viewer "mouse pad" gestures send relative motion events so mobile users can
drive the pointer like a laptop touchpad without aiming at tiny UI targets.

When the viewer streams a second monitor, normalized coordinates map into
that monitor's rectangle (``session.monitor_rect``, set by the capture loop).

Besides input, the dispatcher answers a few viewer requests: ``ping`` (round
trip time plus capture stats for the on-screen meter), ``clipboard_get`` and
``clipboard_set`` (copy text between the phone and the PC).

Exceptions are swallowed: a bad event must never kill the input loop. Pointer
moves are capped at 200 a second; clicks, keys and releases are never dropped
for that, because a lost release would leave a button held down. pyautogui's
fail-safe (pointer in the top-left corner) would lock the phone out, since every
later event is refused too, so an event it stops is done again without it.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional, Union

from pocket_desk_agent.remote.session import RemoteSession

logger = logging.getLogger(__name__)

_RATE_LIMIT_PER_SEC = 200
_LIMITED_EVENTS = {"move", "relmove", "scroll"}

_MOUSE_BUTTONS = {"left", "right", "middle"}

# apply() runs pyautogui synchronously on the event loop, so one oversized
# event would freeze the whole bot. Cap anything that scales with input size.
_MAX_TEXT_CHARS = 2000
_MAX_HOTKEY_KEYS = 6
_MAX_SCROLL_UNITS = 1000
_MAX_CLIPBOARD_CHARS = 10000

# Events that answer the viewer instead of driving the mouse or keyboard.
REPLY_EVENT_TYPES = {"ping", "clipboard_get", "clipboard_set", "windows", "focus_window"}

Reply = Union[str, dict, None]


def _horizontal_scroll(pyautogui: Any, amount: int) -> None:
    """Scroll sideways; positive moves the view right.

    pyautogui.hscroll() on Windows sends a vertical wheel event, so a sideways
    swipe would scroll up or down. Send a real horizontal wheel event there.
    """
    import sys

    if sys.platform == "win32":
        try:
            import ctypes

            mouseeventf_hwheel = 0x01000
            ctypes.windll.user32.mouse_event(mouseeventf_hwheel, 0, 0, int(amount), 0)
            return
        except Exception as exc:
            logger.debug("[remote] horizontal wheel failed: %s", exc)
            return
    try:
        pyautogui.hscroll(amount, _pause=False)
    except Exception:
        pass


class InputDispatcher:
    """Per-session input dispatcher with rate limit and fail-safe tracking."""

    def __init__(self, session: RemoteSession) -> None:
        self.session = session
        self._window_start = time.time()
        self._count = 0
        self._screen_size: Optional[tuple[int, int]] = None
        self.last_failsafe_at: float = 0.0
        # Mouse buttons this phone holds down right now.
        self.held: set[str] = set()
        # What a slow touchpad move left over (the PC only takes whole pixels).
        self._move_rest = (0.0, 0.0)

    def _check_rate(self) -> bool:
        now = time.time()
        if now - self._window_start >= 1.0:
            self._window_start = now
            self._count = 0
        if self._count >= _RATE_LIMIT_PER_SEC:
            return False
        self._count += 1
        return True

    def _screen(self) -> tuple[int, int]:
        if self._screen_size is None:
            try:
                import pyautogui  # type: ignore

                self._screen_size = pyautogui.size()
            except Exception:
                self._screen_size = (1920, 1080)
        return self._screen_size

    def apply(self, event: dict[str, Any]) -> Reply:
        """Apply a single event.

        Returns ``"failsafe"``, a dict to send back to the viewer, or None.
        This blocks (pyautogui, clipboard), so the server runs it in a worker
        thread, one event at a time to keep their order.
        """
        if not isinstance(event, dict):
            return None
        etype = str(event.get("type", "")).lower()
        if etype in _LIMITED_EVENTS and not self._check_rate():
            return None

        try:
            if etype == "ping":
                return self._pong(event)
            if etype == "config":
                self.session.update_config(
                    fps=event.get("fps"),
                    quality=event.get("quality"),
                    max_width=event.get("width"),
                    monitor=event.get("monitor"),
                    window=event.get("window"),
                )
                self.session.touch()
                changed_view = event.get("monitor") is not None or event.get("window") is not None
                return self._pong(event) if changed_view else None
            if etype == "clipboard_get":
                return self._clipboard_get()
            if etype == "windows":
                from pocket_desk_agent.remote import winstate

                return {"type": "windows", "items": winstate.open_windows()}
            if etype == "focus_window":
                from pocket_desk_agent.remote import winstate

                ok = winstate.focus_window(int(event.get("id", 0)))
                self.session.touch()
                return {"type": "focus_window", "ok": ok}
        except Exception as exc:
            # A malformed value (e.g. fps "abc") must not end the input loop.
            logger.debug("[remote] %s event ignored: %s", etype, exc)
            return None

        try:
            import pyautogui  # type: ignore
        except Exception as exc:
            logger.warning("[remote] pyautogui import failed: %s", exc)
            return "pyautogui unavailable"

        fail_safe = getattr(pyautogui, "FailSafeException", None)
        try:
            return self._drive(pyautogui, etype, event)
        except Exception as exc:
            if fail_safe is None or not isinstance(exc, fail_safe):
                logger.debug("[remote] input event %s failed: %s", etype, exc)
                return None
        # The pointer sits in the top-left corner. pyautogui refuses every
        # event there, the move out of the corner included.
        before = getattr(pyautogui, "FAILSAFE", True)
        pyautogui.FAILSAFE = False
        try:
            return self._drive(pyautogui, etype, event)
        except Exception as exc:
            self.last_failsafe_at = time.time()
            logger.info("[remote] input event %s stopped in the screen corner: %s", etype, exc)
            return "failsafe"
        finally:
            pyautogui.FAILSAFE = before

    def release_held(self) -> None:
        """Let go of mouse buttons a phone was holding when it went away. Blocking."""
        for button in sorted(self.held):
            self.apply({"type": "up", "button": button})
        self.held.clear()

    def _drive(self, pyautogui: Any, etype: str, event: dict[str, Any]) -> Reply:
        """Do one mouse, keyboard or clipboard event."""
        if etype == "clipboard_set":
            return self._clipboard_set(pyautogui, event)

        if etype == "move":
            x, y = self._coords(event)
            pyautogui.moveTo(x, y, _pause=False)
        elif etype == "relmove":
            gain = float(event.get("gain", 1.0))
            dx = float(event.get("dx", 0.0)) * gain
            dy = float(event.get("dy", 0.0)) * gain
            # Clamp large jumps from noisy touch hardware.
            dx = max(-300.0, min(300.0, dx))
            dy = max(-300.0, min(300.0, dy))
            dx, dy = dx + self._move_rest[0], dy + self._move_rest[1]
            self._move_rest = (dx - int(dx), dy - int(dy))
            pyautogui.moveRel(int(dx), int(dy), _pause=False)
        elif etype == "down":
            button = self._button(event)
            self.held.add(button)
            if "x" in event and "y" in event:
                x, y = self._coords(event)
                pyautogui.mouseDown(x, y, button=button, _pause=False)
            else:
                # Mouse-pad drag: press where the pointer already is.
                pyautogui.mouseDown(button=button, _pause=False)
        elif etype == "up":
            button = self._button(event)
            if "x" in event and "y" in event:
                x, y = self._coords(event)
                pyautogui.mouseUp(x, y, button=button, _pause=False)
            else:
                pyautogui.mouseUp(button=button, _pause=False)
            self.held.discard(button)
        elif etype == "click":
            x, y = self._coords(event)
            button = self._button(event)
            pyautogui.click(x, y, button=button, _pause=False)
        elif etype == "pointer_click":
            button = self._button(event)
            pyautogui.click(button=button, _pause=False)
        elif etype == "scroll":
            dy = max(-_MAX_SCROLL_UNITS, min(_MAX_SCROLL_UNITS, int(event.get("dy", 0))))
            dx = max(-_MAX_SCROLL_UNITS, min(_MAX_SCROLL_UNITS, int(event.get("dx", 0))))
            if dy:
                pyautogui.scroll(dy, _pause=False)
            if dx:
                _horizontal_scroll(pyautogui, dx)
        elif etype == "key":
            key = str(event.get("key", "")).strip()
            if not key:
                return None
            pyautogui.press(key, _pause=False)
        elif etype == "hotkey":
            keys = event.get("keys") or []
            if not isinstance(keys, list) or not keys:
                return None
            pyautogui.hotkey(*[str(k) for k in keys[:_MAX_HOTKEY_KEYS]], _pause=False)
        elif etype == "text":
            text = str(event.get("text", ""))[:_MAX_TEXT_CHARS]
            if text and text.isascii():
                pyautogui.write(text, interval=0.0, _pause=False)
            elif text:
                # pyautogui.write silently drops anything it can't type with a
                # US keyboard (accents, Cyrillic, emoji); paste those instead.
                from pocket_desk_agent.automation_utils import write_text

                write_text(pyautogui, text, interval=0.0)
        else:
            return None

        self.session.touch()
        return None

    def _pong(self, event: dict[str, Any]) -> dict:
        stats = dict(self.session.stats or {})
        return {
            "type": "pong",
            "t": event.get("t"),
            "stats": stats,
            "fps": self.session.fps,
            "quality": self.session.target_quality,
            "width": self.session.max_width,
            "monitor": self.session.monitor_index,
            "monitors": self.session.monitor_count,
            # Host pixels of the streamed monitor, so the viewer can move its
            # drawn pointer by the right amount in touchpad mode.
            "screen": list(self._rect()[2:]),
            "view": "window" if self.session.window_mode else "screen",
            "title": self.session.capture_title if self.session.capture_rect else "",
            # Why Windows would ignore clicks right now (admin app in front,
            # locked PC), so the viewer can say so instead of looking broken.
            "blocked": self._input_block(),
        }

    @staticmethod
    def _input_block() -> Optional[dict]:
        try:
            from pocket_desk_agent.remote import winstate

            return winstate.input_block()
        except Exception:
            return None

    def _clipboard_get(self) -> dict:
        try:
            import pyperclip  # type: ignore

            text = pyperclip.paste() or ""
        except Exception as exc:
            logger.debug("[remote] clipboard read failed: %s", exc)
            return {"type": "clipboard", "ok": False, "text": ""}
        self.session.touch()
        text = str(text)
        return {
            "type": "clipboard",
            "ok": True,
            "text": text[:_MAX_CLIPBOARD_CHARS],
            "truncated": len(text) > _MAX_CLIPBOARD_CHARS,
        }

    def _clipboard_set(self, pyautogui: Any, event: dict[str, Any]) -> dict:
        text = str(event.get("text", ""))[:_MAX_CLIPBOARD_CHARS]
        if not text:
            return {"type": "clipboard_set", "ok": False}
        try:
            import pyperclip  # type: ignore

            pyperclip.copy(text)
        except Exception as exc:
            logger.debug("[remote] clipboard write failed: %s", exc)
            return {"type": "clipboard_set", "ok": False}
        pasted = False
        if event.get("paste"):
            import sys

            modifier = "command" if sys.platform == "darwin" else "ctrl"
            pyautogui.hotkey(modifier, "v", _pause=False)
            pasted = True
        self.session.touch()
        return {"type": "clipboard_set", "ok": True, "pasted": pasted}

    def cursor_norm(self) -> Optional[dict[str, float]]:
        """Current host cursor position normalized to 0..1, or None if unavailable.

        The viewer draws a synthetic pointer from this because ``mss`` screen
        capture does not include the OS cursor in the JPEG frames.
        """
        try:
            import pyautogui  # type: ignore

            x, y = pyautogui.position()
        except Exception:
            return None
        left, top, width, height = self._rect()
        return {
            "x": max(0.0, min(1.0, (x - left) / max(1, width - 1))),
            "y": max(0.0, min(1.0, (y - top) / max(1, height - 1))),
        }

    def _rect(self) -> tuple[int, int, int, int]:
        """What the viewer shows (a window or the monitor) as (left, top, width, height)."""
        rect = self.session.input_rect()
        if rect:
            return rect
        width, height = self._screen()
        return 0, 0, width, height

    def _coords(self, event: dict[str, Any]) -> tuple[int, int]:
        left, top, width, height = self._rect()
        x_norm = float(event.get("x", 0.0))
        y_norm = float(event.get("y", 0.0))
        x = left + int(max(0.0, min(1.0, x_norm)) * (width - 1))
        y = top + int(max(0.0, min(1.0, y_norm)) * (height - 1))
        return x, y

    def _button(self, event: dict[str, Any]) -> str:
        button = str(event.get("button", "left")).lower()
        return button if button in _MOUSE_BUTTONS else "left"
