"""Windows facts the remote viewer needs: the app in front, the open apps,
and whether Windows will ignore remote clicks right now.

Windows drops simulated input in two cases the user can't see from the phone:

* the app in front runs as administrator and the bot doesn't (User
  Interface Privilege Isolation), so clicks and keys into it are ignored;
* the PC is locked or showing a UAC prompt (the secure desktop), which no
  normal program can see or control.

Everything here is best effort and returns a neutral answer off Windows or
when a call fails, so the viewer never breaks because of it.
"""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import time
from typing import Optional

logger = logging.getLogger(__name__)

_IS_WINDOWS = platform.system() == "Windows"
_MIN_WINDOW_SIDE = 120
_BLOCK_CACHE_SECS = 1.0
_block_cache: tuple[float, Optional[dict]] = (0.0, None)
_self_elevated: Optional[bool] = None


def _user32():
    return ctypes.windll.user32  # type: ignore[attr-defined]


def foreground_window() -> Optional[tuple[int, tuple[int, int, int, int], str]]:
    """(handle, (left, top, width, height), title) of the app in front, or None.

    The frame bounds from DWM leave out the invisible resize border that
    GetWindowRect includes, so the crop doesn't show a strip of desktop.
    Desktop, taskbar and tiny windows return None: the viewer then shows the
    whole monitor.
    """
    if not _IS_WINDOWS:
        return None
    try:
        from ctypes import wintypes

        user32 = _user32()
        hwnd = user32.GetForegroundWindow()
        if not hwnd or user32.IsIconic(hwnd):
            return None
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if cls.value in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
            return None
        rect = wintypes.RECT()
        got = False
        try:
            dwmwa_extended_frame_bounds = 9
            got = ctypes.windll.dwmapi.DwmGetWindowAttribute(  # type: ignore[attr-defined]
                hwnd, dwmwa_extended_frame_bounds, ctypes.byref(rect), ctypes.sizeof(rect)
            ) == 0
        except Exception:
            got = False
        if not got and not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width < _MIN_WINDOW_SIDE or height < _MIN_WINDOW_SIDE:
            return None
        length = user32.GetWindowTextLengthW(hwnd)
        title = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title, length + 1)
        return int(hwnd), (int(rect.left), int(rect.top), int(width), int(height)), title.value
    except Exception as exc:
        logger.debug("[remote] foreground window lookup failed: %s", exc)
        return None


def clip_rect(
    rect: tuple[int, int, int, int], bounds: tuple[int, int, int, int]
) -> Optional[tuple[int, int, int, int]]:
    """``rect`` cut to ``bounds`` (both left, top, width, height), or None if too small.

    A maximized window reaches a few pixels past its monitor; capturing those
    would fail or show another screen's edge.
    """
    left = max(rect[0], bounds[0])
    top = max(rect[1], bounds[1])
    right = min(rect[0] + rect[2], bounds[0] + bounds[2])
    bottom = min(rect[1] + rect[3], bounds[1] + bounds[3])
    if right - left < _MIN_WINDOW_SIDE or bottom - top < _MIN_WINDOW_SIDE:
        return None
    # Even sizes keep JPEG blocks and scaling clean.
    return left, top, (right - left) & ~1, (bottom - top) & ~1


def open_windows(limit: int = 30) -> list[dict]:
    """Apps the user can switch to: [{"id", "title", "active", "minimized"}]."""
    if not _IS_WINDOWS:
        return []
    try:
        from pocket_desk_agent.window_utils import list_open_windows

        windows = list_open_windows()
    except Exception as exc:
        logger.debug("[remote] window list failed: %s", exc)
        return []
    items = []
    for window in windows[:limit]:
        items.append({
            "id": int(window.handle),
            "title": str(window.title)[:120],
            "active": bool(window.is_active),
            "minimized": bool(window.is_minimized),
        })
    return items


def focus_window(handle: int) -> bool:
    """Bring an open app to the front. Only handles from ``open_windows`` are accepted."""
    if not _IS_WINDOWS:
        return False
    try:
        known = {item["id"] for item in open_windows(limit=200)}
        if int(handle) not in known:
            return False
        from pocket_desk_agent.window_utils import activate_window

        return bool(activate_window(int(handle)))
    except Exception as exc:
        logger.debug("[remote] focus window failed: %s", exc)
        return False


def _process_elevated(pid: Optional[int] = None) -> Optional[bool]:
    """True/False for the process's elevation, None when Windows won't say.

    ``None`` for another process usually means it runs at a higher level than
    the bot (for example a system process), which also blocks input.
    """
    try:
        from ctypes import wintypes

        # Handles are 64 bits wide on 64-bit Windows; without these types
        # ctypes cuts them to 32. (A private copy: windll is shared.)
        kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
        advapi32 = ctypes.WinDLL("advapi32")  # type: ignore[attr-defined]
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ]
        process_query_limited_information = 0x1000
        token_query = 0x0008
        token_elevation = 20
        if pid is None:
            handle = kernel32.GetCurrentProcess()
            close_process = False
        else:
            handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
            if not handle:
                return None
            close_process = True
        try:
            token = wintypes.HANDLE()
            if not advapi32.OpenProcessToken(handle, token_query, ctypes.byref(token)):
                return None
            try:
                elevation = wintypes.DWORD()
                size = wintypes.DWORD()
                if not advapi32.GetTokenInformation(
                    token, token_elevation, ctypes.byref(elevation), ctypes.sizeof(elevation), ctypes.byref(size)
                ):
                    return None
                return bool(elevation.value)
            finally:
                kernel32.CloseHandle(token)
        finally:
            if close_process:
                kernel32.CloseHandle(handle)
    except Exception:
        return None


def _input_desktop_name() -> Optional[str]:
    """Name of the desktop that gets input: "Default" normally, "Winlogon"
    when locked or at a UAC prompt. "" when we may not even open it (which
    also means the secure desktop)."""
    try:
        user32 = _user32()
        desktop_read_objects = 0x0001
        handle = user32.OpenInputDesktop(0, False, desktop_read_objects)
        if not handle:
            return ""
        try:
            uoi_name = 2
            buffer = ctypes.create_unicode_buffer(256)
            needed = ctypes.c_ulong()
            if not user32.GetUserObjectInformationW(handle, uoi_name, buffer, ctypes.sizeof(buffer), ctypes.byref(needed)):
                return None
            return buffer.value
        finally:
            user32.CloseDesktop(handle)
    except Exception:
        return None


def _window_pid(hwnd: int) -> Optional[int]:
    try:
        from ctypes import wintypes

        pid = wintypes.DWORD()
        _user32().GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) or None
    except Exception:
        return None


def _process_name(pid: int) -> str:
    try:
        import psutil

        return psutil.Process(pid).name()
    except Exception:
        return ""


def input_block() -> Optional[dict]:
    """Why Windows would ignore remote clicks now, or None when they work.

    {"reason": "locked"} for the lock screen or a UAC prompt, and
    {"reason": "admin", "app": "<name>"} for an administrator app in front
    while the bot isn't one. Cached for a second; the viewer asks every 2 s.
    """
    global _block_cache, _self_elevated
    if not _IS_WINDOWS:
        return None
    now = time.monotonic()
    if now - _block_cache[0] < _BLOCK_CACHE_SECS:
        return _block_cache[1]
    result: Optional[dict] = None
    try:
        name = _input_desktop_name()
        if name is not None and name.lower() != "default":
            result = {"reason": "locked"}
        else:
            if _self_elevated is None:
                _self_elevated = bool(_process_elevated(None))
            if not _self_elevated:
                hwnd = _user32().GetForegroundWindow()
                pid = _window_pid(hwnd) if hwnd else None
                if pid and pid != os.getpid():
                    # Windows usually won't even let a normal program read an
                    # administrator app's token, so "can't tell" counts too.
                    elevated = _process_elevated(pid)
                    if elevated is not False:
                        result = {"reason": "admin", "app": _process_name(pid)[:60]}
    except Exception as exc:
        logger.debug("[remote] input block check failed: %s", exc)
        result = None
    _block_cache = (now, result)
    return result
