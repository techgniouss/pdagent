"""Launch and close helpers for catalog-backed desktop applications."""

from __future__ import annotations

import ctypes
import os
import platform
import re
import time
from dataclasses import dataclass, field

import psutil

from pocket_desk_agent.app_catalog import DesktopAppEntry

if hasattr(os, "startfile"):
    _startfile = os.startfile
else:
    def _startfile(_target: str) -> None:
        raise NotImplementedError("os.startfile is unavailable on this platform.")


@dataclass
class CloseAppResult:
    """Outcome of a graceful or force close attempt."""

    success: bool
    message: str
    requires_force: bool = False
    remaining_process_ids: list[int] = field(default_factory=list)


def launch_desktop_app(entry: DesktopAppEntry) -> tuple[bool, str]:
    """Launch one vetted desktop app entry."""
    if platform.system() != "Windows":
        return False, "Desktop app launching is currently only supported on Windows."

    try:
        _startfile(entry.launch_target)
        return True, f"Opening {entry.display_name}."
    except Exception as exc:
        return False, f"Failed to open {entry.display_name}: {exc}"


def close_desktop_app(entry: DesktopAppEntry, force: bool = False) -> CloseAppResult:
    """Close one desktop app, preferring graceful window close first."""
    if platform.system() != "Windows":
        return CloseAppResult(False, "Desktop app closing is currently only supported on Windows.")

    process_ids = _find_matching_process_ids(entry)
    window_handles = _find_matching_window_handles(entry, process_ids)

    if not process_ids and not window_handles:
        return CloseAppResult(True, f"{entry.display_name} does not appear to be running.")

    if force:
        if not process_ids:
            return CloseAppResult(
                False,
                f"No matching processes found to terminate for {entry.display_name}.",
            )
        remaining = _terminate_process_ids(process_ids)
        if remaining:
            return CloseAppResult(
                False,
                f"Force-close attempted for {entry.display_name}, but some processes are still running.",
                requires_force=False,
                remaining_process_ids=remaining,
            )
        return CloseAppResult(True, f"Force-closed {entry.display_name}.")

    closed_windows = sum(_close_window_handle(handle) for handle in window_handles)
    remaining = _wait_until_closed(entry, window_handles) if closed_windows else process_ids
    if remaining:
        if closed_windows == 0:
            message = (
                f"No closable window was found for {entry.display_name}, "
                "but matching processes are still running."
            )
        else:
            message = (
                f"I asked {closed_windows} window(s) of {entry.display_name} to close, but the app is still "
                "running. It may be asking whether to save something."
            )
        return CloseAppResult(
            True,
            message,
            requires_force=True,
            remaining_process_ids=remaining,
        )
    return CloseAppResult(True, f"Closed {entry.display_name}.")


_CLOSE_WAIT_SECS = 5.0


def _wait_until_closed(entry: DesktopAppEntry, handles: list[int]) -> list[int]:
    """Give the app a few seconds to go. Returns its processes that are still there."""
    deadline = time.monotonic() + _CLOSE_WAIT_SECS
    while True:
        remaining = _find_matching_process_ids(entry)
        # Some programs keep a helper running with no window: that's closed.
        if not remaining or not any(_window_exists(handle) for handle in handles):
            return []
        if time.monotonic() >= deadline:
            return remaining
        time.sleep(0.25)


def _window_exists(handle: int) -> bool:
    try:
        user32 = ctypes.windll.user32
        return bool(user32.IsWindow(handle)) and bool(user32.IsWindowVisible(handle))
    except Exception:
        return False


def _find_matching_window_handles(entry: DesktopAppEntry, process_ids: list[int]) -> list[int]:
    """The app's own windows: those of its processes, or titled with its name.

    A word somewhere in a title isn't enough: "/closeapp notepad" must not
    close a browser tab about Notepad.
    """
    try:
        from pocket_desk_agent.window_utils import list_open_windows

        windows = list_open_windows()
    except Exception:
        return []

    names = {name.strip().lower() for name in (entry.display_name, *entry.aliases) if name.strip()}
    is_web_app = any(hint.lower().endswith("_proxy") for hint in entry.process_hints)
    handles: list[int] = []
    for window in windows:
        title = window.title.strip().lower()
        if is_web_app and _is_web_app_window(window, names):
            handles.append(window.handle)
            continue
        titled = any(title == name or re.search(r"\s[-\u2013\u2014|]\s" + re.escape(name) + r"$", title) for name in names)
        if _window_process_id(window.handle) in process_ids or titled:
            handles.append(window.handle)
    return handles


def _is_web_app_window(window, names: set[str]) -> bool:
    """A website installed as an app: its window says "YouTube - what's on the page"."""
    from pocket_desk_agent.window_utils import (
        WEB_APP_BROWSERS, title_looks_like_browser_or_terminal, window_process_name,
    )

    title = window.title.strip().lower()
    return (
        any(title.startswith(f"{name} - ") for name in names)
        and not title_looks_like_browser_or_terminal(title)
        and window_process_name(window.handle) in WEB_APP_BROWSERS
    )


def _window_process_id(handle: int) -> int:
    try:
        from ctypes import wintypes

        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(wintypes.HWND(handle), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


# Programs that run many different things, or that Windows itself needs. An
# app is never recognized by one of these, so none is ever stopped.
_SHARED_PROGRAMS = frozenset({
    "explorer", "cmd", "conhost", "openconsole", "powershell", "pwsh", "python", "pythonw", "py", "pyw",
    "java", "javaw", "node", "electron", "rundll32", "mmc", "wscript", "cscript", "svchost", "msiexec",
    "launcher", "chrome_proxy", "msedge_proxy", "brave_proxy", "applicationframehost", "control", "update",
    "msedgewebview2", "windows", "system",
})
_MIN_NAME_HINT_LENGTH = 3


def _protected_process_ids() -> set[int]:
    """PIDs that must never be terminated: this bot and its ancestors."""
    protected = {os.getpid()}
    try:
        protected.update(parent.pid for parent in psutil.Process().parents())
    except (psutil.Error, OSError):
        pass
    return protected


def _program_name(raw: str) -> str:
    """"Visual Studio Code" and "Code.exe" as they'd be compared: no spaces, no ".exe"."""
    return re.sub(r"\s+", "", (raw or "").lower()).removesuffix(".exe")


def _find_matching_process_ids(entry: DesktopAppEntry) -> list[int]:
    """The processes whose program has exactly the app's name.

    Exactly, because "msedge" also starts msedgewebview2 (used by other apps)
    and "notepad" starts notepad++.
    """
    names = _candidate_names(entry)
    protected = _protected_process_ids()
    process_ids: set[int] = set()

    for process in psutil.process_iter(["pid", "name", "exe"]):
        try:
            pid = int(process.info["pid"])
            exe_name = re.split(r"[\\/]", process.info.get("exe") or "")[-1]
            programs = {_program_name(process.info.get("name") or ""), _program_name(exe_name)}
        except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError, ValueError):
            continue
        if pid not in protected and programs & names:
            process_ids.add(pid)

    return sorted(process_ids)


def _close_window_handle(handle: int) -> bool:
    """Send a polite close request to one top-level window."""
    try:
        user32 = ctypes.windll.user32
        wm_close = 0x0010
        if not user32.IsWindow(handle):
            return False
        user32.PostMessageW(handle, wm_close, 0, 0)
        return True
    except Exception:
        return False


def _terminate_process_ids(process_ids: list[int]) -> list[int]:
    """Terminate process IDs and return any that remain alive."""
    remaining: list[int] = []
    for pid in process_ids:
        try:
            process = psutil.Process(pid)
            process.terminate()
            try:
                process.wait(timeout=2)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired):
            try:
                if psutil.pid_exists(pid):
                    remaining.append(pid)
            except Exception:
                remaining.append(pid)
    return remaining


def _candidate_names(entry: DesktopAppEntry) -> set[str]:
    """The program names the app may run as."""
    names = {_program_name(name) for name in (entry.display_name, *entry.aliases, *entry.process_hints)}
    return {name for name in names if len(name) >= _MIN_NAME_HINT_LENGTH and name not in _SHARED_PROGRAMS}
