"""Helpers for listing and activating desktop windows on Windows."""

from __future__ import annotations

import ctypes
import logging
import platform
import time
from dataclasses import dataclass
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

_IGNORED_WINDOW_TITLES = {
    "Program Manager",
    "Start",
    "Task Switching",
    "Task View",
    "Windows Input Experience",
}


# Title fragments of windows that are browsers, terminals or other tools. An app
# finder that matches on a word in the title ("Claude", "Antigravity") must skip
# these, or automation keystrokes land in a browser tab or the bot's own terminal.
NON_APP_TITLE_MARKERS = (
    "google chrome", "microsoft edge", "mozilla firefox", "brave", "opera",
    "claude cli", "command prompt", "powershell", "windows terminal",
    "cmd.exe", "git bash", "build:",
)


def title_looks_like_browser_or_terminal(title: str) -> bool:
    """True when ``title`` belongs to a browser/terminal rather than a desktop app."""
    # Edge writes "Microsoft\u200b Edge", with an invisible mark in the middle.
    lowered = (title or "").replace("\u200b", "").lower()
    return any(marker in lowered for marker in NON_APP_TITLE_MARKERS)


# A website installed as an app runs in its browser's program, in a window
# whose title doesn't name the browser.
WEB_APP_BROWSERS = ("chrome", "msedge", "brave")


@dataclass(frozen=True)
class WindowInfo:
    """Metadata for a switchable top-level window."""

    handle: int
    title: str
    is_active: bool
    is_minimized: bool


def list_open_windows() -> list[WindowInfo]:
    """Return visible top-level windows that can be selected by the user."""
    if platform.system() != "Windows":
        raise NotImplementedError("Window switching is currently only supported on Windows.")

    try:
        import pygetwindow as gw
    except ImportError as exc:
        raise ImportError("pygetwindow is required for window switching.") from exc

    active_window = gw.getActiveWindow()
    active_handle = _window_handle(active_window)
    return build_window_inventory(gw.getAllWindows(), active_handle)


def build_window_inventory(
    windows: Iterable[object],
    active_handle: Optional[int],
) -> list[WindowInfo]:
    """Normalize raw window objects into a sorted inventory."""
    inventory: list[WindowInfo] = []
    seen_handles: set[int] = set()

    for window in windows:
        handle = _window_handle(window)
        if handle is None or handle in seen_handles:
            continue

        title = str(getattr(window, "title", "") or "").strip()
        is_visible = bool(getattr(window, "visible", True))
        is_minimized = bool(getattr(window, "isMinimized", False))
        if not _is_switchable_window(title, is_visible, is_minimized):
            continue

        inventory.append(
            WindowInfo(
                handle=handle,
                title=title,
                is_active=handle == active_handle,
                is_minimized=is_minimized,
            )
        )
        seen_handles.add(handle)

    inventory.sort(key=lambda item: (not item.is_active, item.is_minimized))
    return inventory


def format_window_inventory(windows: list[WindowInfo]) -> str:
    """Build a readable numbered list for Telegram messages."""
    lines = []
    for index, window in enumerate(windows, start=1):
        flags = []
        if window.is_active:
            flags.append("active")
        if window.is_minimized:
            flags.append("minimized")
        suffix = f" ({', '.join(flags)})" if flags else ""
        # A browser tab's title can be hundreds of characters long.
        title = window.title if len(window.title) <= 80 else window.title[:79] + "…"
        lines.append(f"{index}. {title}{suffix}")
    return "\n".join(lines)


def activate_window(handle: int) -> bool:
    """Restore and focus a window by native handle."""
    if platform.system() != "Windows":
        raise NotImplementedError("Window switching is currently only supported on Windows.")

    user32 = ctypes.windll.user32
    if not user32.IsWindow(handle):
        return False

    sw_restore = 9
    sw_show = 5
    if user32.IsIconic(handle):
        user32.ShowWindow(handle, sw_restore)
    else:
        user32.ShowWindow(handle, sw_show)

    user32.BringWindowToTop(handle)
    user32.SetActiveWindow(handle)
    user32.SetForegroundWindow(handle)
    if _is_in_front(user32, handle):
        return True

    _nudge_foreground_lock(user32)
    user32.BringWindowToTop(handle)
    user32.SetForegroundWindow(handle)
    if _is_in_front(user32, handle):
        return True

    if not _activate_window_with_pygetwindow(handle):
        return False

    return _is_in_front(user32, handle)


_FRONT_WAIT_SECS = 0.4


def _is_in_front(user32, handle: int) -> bool:
    """Whether the window gets the focus. Windows switches a moment after it was asked."""
    deadline = time.monotonic() + _FRONT_WAIT_SECS
    while user32.GetForegroundWindow() != handle:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


def foreground_window_handle() -> Optional[int]:
    """Native handle of the current foreground window (None off Windows / on error)."""
    if platform.system() != "Windows":
        return None
    try:
        handle = ctypes.windll.user32.GetForegroundWindow()
    except Exception:
        return None
    return int(handle) if handle else None


def window_process_name(handle: Optional[int]) -> str:
    """The program a window belongs to ("claude", "code"), or "" when unknown."""
    if platform.system() != "Windows" or not handle:
        return ""
    try:
        import psutil
        from ctypes import wintypes

        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(wintypes.HWND(handle), ctypes.byref(pid))
        return psutil.Process(pid.value).name().lower().removesuffix(".exe") if pid.value else ""
    except Exception:
        return ""


def window_program(window: object) -> str:
    """The program a window belongs to ("claude" for claude.exe), or "" when it can't be told."""
    return window_process_name(_window_handle(window))


def is_console_window(window: object) -> bool:
    """True for a classic console. Windows names the program running in it as its owner."""
    handle = _window_handle(window)
    if handle is None or platform.system() != "Windows":
        return False
    try:
        from ctypes import wintypes

        name = ctypes.create_unicode_buffer(64)
        ctypes.windll.user32.GetClassNameW(wintypes.HWND(handle), name, 64)
        return name.value == "ConsoleWindowClass"
    except Exception:
        return False


def window_is_from(window: object, *programs: str) -> bool:
    """False when the window is known to belong to a program other than ``programs``.

    A title alone can mislead: "CLAUDE.md - Notepad" starts like Claude.
    """
    name = window_process_name(_window_handle(window))
    return not name or any(name == program or name.startswith(program + " ") for program in programs)


def bring_window_to_front(window: object) -> bool:
    """Restore a window and give it the focus. True only when it really is in front."""
    handle = _window_handle(window)
    if handle is not None and platform.system() == "Windows":
        try:
            return activate_window(handle)
        except Exception as exc:
            logger.warning("Couldn't bring a window to the front: %s", exc)
            return False
    try:
        if getattr(window, "isMinimized", False):
            window.restore()
            time.sleep(0.4)
        window.activate()
        time.sleep(0.3)
        return True
    except Exception as exc:
        logger.warning("Couldn't bring a window to the front: %s", exc)
        return False


def _window_handle(window: object) -> Optional[int]:
    """Best-effort extraction of a platform window handle."""
    if window is None:
        return None
    handle = getattr(window, "_hWnd", None)
    if handle is None:
        handle = getattr(window, "hWnd", None)
    if handle is None:
        return None
    try:
        return int(handle)
    except (TypeError, ValueError):
        return None


def _is_switchable_window(title: str, is_visible: bool, is_minimized: bool) -> bool:
    """Filter out shell/tool windows that should not be shown to the user."""
    cleaned = title.strip()
    if not cleaned:
        return False
    if cleaned in _IGNORED_WINDOW_TITLES:
        return False
    if not is_visible and not is_minimized:
        return False
    return True


def _nudge_foreground_lock(user32) -> None:
    """Temporarily send ALT to satisfy Windows foreground rules."""
    vk_menu = 0x12
    keyeventf_keyup = 0x0002
    try:
        user32.keybd_event(vk_menu, 0, 0, 0)
        user32.keybd_event(vk_menu, 0, keyeventf_keyup, 0)
    except Exception:
        logger.debug("Failed to nudge Windows foreground lock", exc_info=True)


def _activate_window_with_pygetwindow(handle: int) -> bool:
    """Fallback activation path through pygetwindow helpers."""
    try:
        import pygetwindow as gw
    except ImportError:
        return False

    for window in gw.getAllWindows():
        if _window_handle(window) != handle:
            continue
        try:
            if getattr(window, "isMinimized", False):
                window.restore()
            window.activate()
            return True
        except Exception:
            logger.debug("pygetwindow activation fallback failed", exc_info=True)
            return False
    return False
