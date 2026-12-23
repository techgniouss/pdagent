"""The bot's side of the unlock helper: see a locked PC's screen and enter the PIN there.

Windows lets only its own LocalSystem account near the lock screen, so a small
service does it (``helper/``, in Rust). This module starts that service, talks
to it over its local pipe, and puts it on the PC when the user asks for that.

The helper decides by itself whether it does anything: only for the person it
was installed for, only while Windows says that the PC is locked, and never
more than two wrong PINs. Nothing here can loosen that. The PIN is only passed
on: it is never stored, logged or part of an error.
"""

from __future__ import annotations

import ctypes
import hashlib
import logging
import struct
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Protocol

logger = logging.getLogger(__name__)

SERVICE = "PocketDeskUnlock"
PIPE = r"\\.\pipe\pdagent-unlock"
PROTOCOL = 1

_STATUS, _PICTURE, _WAKE, _PIN, _TURN_OFF = 1, 2, 3, 4, 5
MIN_PIN, MAX_PIN = 4, 64
_MAX_ANSWER = 8 + 4096 * 4096 * 4

# What the helper can answer (helper/src/protocol.rs).
DONE = 0
STILL_LOCKED = 1
NOT_LOCKED = 2
NO_TRIES_LEFT = 3
OTHER_USER = 4
TURNED_OFF = 5
NO_ACCESS = 6
BAD_REQUEST = 7

_START_WAIT_SECS = 15.0


class HelperError(RuntimeError):
    """The helper can't be used right now. Its text holds nothing private."""


class HelperMissing(HelperError):
    """The helper isn't installed on this PC."""


@dataclass(frozen=True)
class Release:
    """One published build of the helper."""

    version: str
    url: str
    sha256: str


# The build the bot offers to install, or None while there is none: then the
# bot says nothing about unlocking, unless somebody installed the helper by hand.
RELEASE: Optional[Release] = None


class _Wire(Protocol):
    def read(self, size: int) -> bytes: ...
    def write(self, data: Any) -> None: ...
    def close(self) -> None: ...


# ── Windows ─────────────────────────────────────────────────────────────
def _on_windows() -> bool:
    return sys.platform == "win32"


def _library(name: str) -> Any:
    return ctypes.WinDLL(name, use_last_error=True)  # type: ignore[attr-defined]


def _last_error() -> int:
    return int(ctypes.get_last_error())  # type: ignore[attr-defined]


_DWORD, _HANDLE, _BOOL, _LPCWSTR = ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p


class _ServiceStatus(ctypes.Structure):
    _fields_ = [(name, _DWORD) for name in (
        "type", "state", "controls", "exit_code", "service_code", "check_point", "wait_hint", "pid", "flags")]


def _advapi32() -> Any:
    lib = _library("advapi32")
    lib.OpenSCManagerW.restype = lib.OpenServiceW.restype = _HANDLE
    lib.OpenSCManagerW.argtypes = [_LPCWSTR, _LPCWSTR, _DWORD]
    lib.OpenServiceW.argtypes = [_HANDLE, _LPCWSTR, _DWORD]
    lib.StartServiceW.argtypes = [_HANDLE, _DWORD, ctypes.c_void_p]
    lib.QueryServiceStatusEx.argtypes = [_HANDLE, ctypes.c_int, ctypes.c_void_p, _DWORD, ctypes.POINTER(_DWORD)]
    lib.CloseServiceHandle.argtypes = [_HANDLE]
    lib.OpenProcessToken.argtypes = [_HANDLE, _DWORD, ctypes.POINTER(_HANDLE)]
    lib.GetTokenInformation.argtypes = [_HANDLE, ctypes.c_int, ctypes.c_void_p, _DWORD, ctypes.POINTER(_DWORD)]
    lib.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    return lib


def _kernel32() -> Any:
    lib = _library("kernel32")
    lib.CreateFileW.restype = _HANDLE
    lib.CreateFileW.argtypes = [_LPCWSTR, _DWORD, _DWORD, ctypes.c_void_p, _DWORD, _DWORD, _HANDLE]
    lib.ReadFile.argtypes = lib.WriteFile.argtypes = [
        _HANDLE, ctypes.c_void_p, _DWORD, ctypes.POINTER(_DWORD), ctypes.c_void_p]
    lib.CloseHandle.argtypes = [_HANDLE]
    lib.GetNamedPipeServerProcessId.argtypes = [_HANDLE, ctypes.POINTER(_DWORD)]
    lib.GetCurrentProcess.restype = _HANDLE
    lib.LocalFree.argtypes = [ctypes.c_void_p]
    lib.WaitForSingleObject.argtypes = [_HANDLE, _DWORD]
    lib.GetExitCodeProcess.argtypes = [_HANDLE, ctypes.POINTER(_DWORD)]
    return lib


_SERVICE_RUNNING = 4
_SERVICE_STOPPED = 1
_NOT_INSTALLED = {1060, 1072}  # no such service, or marked for removal


class _Service:
    """The helper's service, as a normal user may see and start it."""

    def __init__(self) -> None:
        self._lib = _advapi32()
        self._manager = self._lib.OpenSCManagerW(None, None, 0x0001)  # connect
        if not self._manager:
            raise HelperError(f"Windows' list of services didn't open ({_last_error()}).")
        self._service = self._lib.OpenServiceW(self._manager, SERVICE, 0x0004 | 0x0010)  # look, start
        if not self._service:
            error = _last_error()
            self.close()
            if error in _NOT_INSTALLED:
                raise HelperMissing("The unlock helper isn't installed on this PC.")
            raise HelperError(f"The unlock helper's service didn't open ({error}). It may belong to another Windows user.")

    def __enter__(self) -> "_Service":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        for handle in (getattr(self, "_service", None), self._manager):
            if handle:
                self._lib.CloseServiceHandle(handle)
        self._service = self._manager = None

    def look(self) -> _ServiceStatus:
        status, needed = _ServiceStatus(), _DWORD()
        if not self._lib.QueryServiceStatusEx(
                self._service, 0, ctypes.byref(status), ctypes.sizeof(status), ctypes.byref(needed)):
            raise HelperError(f"The unlock helper's service didn't answer ({_last_error()}).")
        return status

    def running_pid(self) -> int:
        """Start it when it isn't running; its process ID. Blocking."""
        end = time.monotonic() + _START_WAIT_SECS
        while True:
            now = self.look()
            if now.state == _SERVICE_RUNNING and now.pid:
                return int(now.pid)
            if now.state == _SERVICE_STOPPED and not self._lib.StartServiceW(self._service, 0, None):
                error = _last_error()
                if error != 1056:  # somebody else started it meanwhile
                    raise HelperError(f"The unlock helper didn't start ({error}).")
            if time.monotonic() >= end:
                raise HelperError("The unlock helper didn't start in time.")
            time.sleep(0.1)


class _PipeWire:
    """The helper's pipe, after a check that the helper itself is at the other end."""

    def __init__(self) -> None:
        self._lib = _kernel32()
        self._handle: Any = None
        with _Service() as service:
            pid = service.running_pid()
            end = time.monotonic() + 5.0
            while True:
                # Read and write, without the right to make another pipe of this name. The last
                # flags let the other end see who we are, but not act as us.
                handle = self._lib.CreateFileW(PIPE, 0x0012019B, 0, None, 3, 0x00100000 | 0x00010000, None)
                if handle and handle != ctypes.c_void_p(-1).value:
                    self._handle = handle
                    break
                error = _last_error()
                if error not in (2, 231) or time.monotonic() >= end:  # not there yet, or busy
                    raise HelperError(f"The unlock helper doesn't take calls ({error}).")
                time.sleep(0.1)
            server = _DWORD()
            known = self._lib.GetNamedPipeServerProcessId(self._handle, ctypes.byref(server))
            if not known or server.value != pid:
                self.close()
                raise HelperError("Another program answers in the unlock helper's place, so I didn't use it.")

    def read(self, size: int) -> bytes:
        data = ctypes.create_string_buffer(size)
        done = 0
        while done < size:
            got = _DWORD()
            if not self._lib.ReadFile(
                    self._handle, ctypes.byref(data, done), size - done, ctypes.byref(got), None) or not got.value:
                raise HelperError(f"The unlock helper went away ({_last_error()}).")
            done += got.value
        return data.raw

    def write(self, data: Any) -> None:
        # In place, so that a PIN isn't copied once more.
        buffer = (ctypes.c_char * len(data)).from_buffer(data)
        sent = _DWORD()
        worked = self._lib.WriteFile(self._handle, buffer, len(data), ctypes.byref(sent), None)
        if not worked or sent.value != len(data):
            raise HelperError(f"The unlock helper went away ({_last_error()}).")

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle:
            self._lib.CloseHandle(handle)


def is_locked() -> bool:
    """Windows' own word that this session is locked (a permission prompt isn't that)."""
    if not _on_windows():
        return False
    try:
        lib = _library("wtsapi32")
        lib.WTSQuerySessionInformationW.argtypes = [
            _HANDLE, _DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(_DWORD)]
        lib.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        found, size = ctypes.c_void_p(), _DWORD()
        # The current session (-1), WTSSessionInfoEx (25).
        if not lib.WTSQuerySessionInformationW(None, 0xFFFFFFFF, 25, ctypes.byref(found), ctypes.byref(size)):
            return False
        try:
            # WTSINFOEXW: level, padding to 8, session, state, flags (0: locked).
            level, _pad, _session, _state, flags = struct.unpack("<IIIiI", ctypes.string_at(found, 20))
            return size.value >= 20 and level == 1 and flags == 0
        finally:
            lib.WTSFreeMemory(found)
    except Exception as exc:
        logger.debug("[unlock] lock state unknown: %s", type(exc).__name__)
        return False


# ── Talking to it ───────────────────────────────────────────────────────
@dataclass(frozen=True)
class Status:
    answer: int
    locked: bool
    tries_left: int

    @property
    def ready(self) -> bool:
        """The PIN can be entered now."""
        return self.answer == DONE and self.tries_left > 0


def wipe(data: bytearray) -> None:
    for at in range(len(data)):
        data[at] = 0


class LockScreen:
    """The lock screen through the helper. Every method blocks; use it off the event loop."""

    def __init__(self) -> None:
        self._wire: Optional[_Wire] = None
        self._busy = threading.Lock()

    def close(self) -> None:
        with self._busy:
            self._hang_up()

    def _hang_up(self) -> None:
        wire, self._wire = self._wire, None
        if wire is not None:
            wire.close()

    def _ask(self, command: int, data: Any = b"") -> tuple[int, bytes]:
        message = bytearray(3 + len(data))
        struct.pack_into("<BH", message, 0, command, len(data))
        message[3:] = data
        with self._busy:
            fresh = self._wire is None
            try:
                try:
                    if self._wire is None:
                        self._wire = _connect()
                    self._wire.write(message)
                    return self._answer(self._wire)
                except HelperError:
                    self._hang_up()
                    # It ends by itself after a while without calls, so call it again. Never
                    # with a PIN: that one may have been typed already.
                    if fresh or command == _PIN:
                        raise
                    self._wire = _connect()
                    self._wire.write(message)
                    return self._answer(self._wire)
            except HelperError:
                self._hang_up()
                raise
            finally:
                wipe(message)

    @staticmethod
    def _answer(wire: _Wire) -> tuple[int, bytes]:
        answer, size = struct.unpack("<BI", wire.read(5))
        if size > _MAX_ANSWER:
            raise HelperError("The unlock helper sent an answer that makes no sense.")
        return answer, wire.read(size) if size else b""

    def status(self) -> Status:
        answer, data = self._ask(_STATUS)
        if len(data) < 3 or data[0] != PROTOCOL:
            raise HelperError("The unlock helper on this PC and the bot don't fit together. Update both.")
        return Status(answer, bool(data[1]), int(data[2]))

    def picture(self, max_width: int, quality: int) -> tuple[int, bytes]:
        """(answer, JPEG of the lock screen)."""
        from PIL import Image  # type: ignore

        from pocket_desk_agent.remote.capture import _jpeg

        answer, data = self._ask(_PICTURE, struct.pack("<H", max(320, min(4096, max_width))))
        if answer != DONE:
            return answer, b""
        width, height = struct.unpack("<II", data[:8])
        if len(data) != 8 + width * height * 4:
            raise HelperError("The unlock helper sent half a picture.")
        return answer, _jpeg(Image.frombytes("RGB", (width, height), data[8:], "raw", "BGRX"), quality)

    def wake(self) -> int:
        return self._ask(_WAKE)[0]

    def enter(self, pin: bytearray) -> tuple[int, Optional[int]]:
        """Type the PIN; (answer, wrong tries left). ``pin`` is wiped."""
        try:
            if not is_pin(pin):
                return BAD_REQUEST, None
            self.status()  # calls it again when it ended meanwhile, which a PIN itself never does
            answer, data = self._ask(_PIN, pin)
            return answer, data[0] if data else None
        finally:
            wipe(pin)

    def turn_off(self) -> bool:
        return self._ask(_TURN_OFF)[0] == DONE


def _connect() -> _Wire:
    if not _on_windows():
        raise HelperMissing("The unlock helper works on Windows only.")
    return _PipeWire()


def is_pin(pin: Any) -> bool:
    return MIN_PIN <= len(pin) <= MAX_PIN and all(48 <= digit <= 57 for digit in pin)


# ── Putting it on the PC ────────────────────────────────────────────────
def installed() -> bool:
    if not _on_windows():
        return False
    try:
        _Service().close()
        return True
    except HelperMissing:
        return False
    except HelperError:
        return False


def offered() -> bool:
    """There is something to show about unlocking: the helper is here, or can be installed."""
    return _on_windows() and (RELEASE is not None or installed())


def _own_sid() -> str:
    """The security ID of the Windows user the bot runs as."""
    advapi, kernel = _advapi32(), _kernel32()
    token = _HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise HelperError(f"Windows didn't say who is signed in ({_last_error()}).")
    try:
        buffer, needed = ctypes.create_string_buffer(256), _DWORD()
        if not advapi.GetTokenInformation(token, 1, buffer, len(buffer), ctypes.byref(needed)):
            raise HelperError(f"Windows didn't say who is signed in ({_last_error()}).")
        text = ctypes.c_void_p()
        if not advapi.ConvertSidToStringSidW(ctypes.c_void_p.from_buffer(buffer), ctypes.byref(text)):
            raise HelperError(f"Windows didn't say who is signed in ({_last_error()}).")
        try:
            return ctypes.cast(text, ctypes.c_wchar_p).value or ""
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


_MAX_PROGRAM_BYTES = 8 * 1024 * 1024


def _download(release: Release, target: Path) -> None:
    import requests

    with requests.get(release.url, stream=True, timeout=30) as answer:
        answer.raise_for_status()
        size = 0
        with open(target, "wb") as file:
            for block in answer.iter_content(64 * 1024):
                size += len(block)
                if size > _MAX_PROGRAM_BYTES:
                    raise HelperError("The download is larger than the helper can be, so I stopped it.")
                file.write(block)


class _Held:
    """A program file that nothing can change, rename or delete while it's held."""

    def __init__(self, path: Path) -> None:
        self._lib = _kernel32()
        # Read it, and let others only read it too (which starting it needs).
        self._handle = self._lib.CreateFileW(str(path), 0x80000000, 0x00000001, None, 3, 0, None)
        if not self._handle or self._handle == ctypes.c_void_p(-1).value:
            raise HelperError(f"The downloaded helper can't be opened ({_last_error()}). An antivirus may have taken it away.")

    def __enter__(self) -> "_Held":
        return self

    def __exit__(self, *exc: Any) -> None:
        self._lib.CloseHandle(self._handle)

    def sha256(self) -> str:
        digest, block, got = hashlib.sha256(), ctypes.create_string_buffer(1 << 16), _DWORD()
        while self._lib.ReadFile(self._handle, block, len(block), ctypes.byref(got), None) and got.value:
            digest.update(block.raw[:got.value])
        return digest.hexdigest()


class _ShellExecute(ctypes.Structure):
    _fields_ = [
        ("size", _DWORD), ("mask", ctypes.c_ulong), ("window", _HANDLE), ("verb", _LPCWSTR), ("file", _LPCWSTR),
        ("parameters", _LPCWSTR), ("directory", _LPCWSTR), ("show", ctypes.c_int), ("instance", _HANDLE),
        ("id_list", ctypes.c_void_p), ("class_name", _LPCWSTR), ("class_key", _HANDLE), ("hot_key", _DWORD),
        ("monitor", _HANDLE), ("process", _HANDLE),
    ]


def _run_as_administrator(program: Path, arguments: str) -> int:
    """Start a program after a Yes at the PC, and wait for its exit code."""
    shell, kernel = _library("shell32"), _kernel32()
    start = _ShellExecute(
        size=ctypes.sizeof(_ShellExecute), mask=0x40 | 0x100, verb="runas", file=str(program), parameters=arguments, show=1)
    if not shell.ShellExecuteExW(ctypes.byref(start)):
        error = _last_error()
        if error == 1223:
            raise HelperError(
                "Nobody pressed Yes on the PC's screen. Try again when someone is at the PC, or press Yes there in time.")
        raise HelperError(f"Windows didn't start the installation ({error}).")
    if not start.process:
        raise HelperError("Windows didn't say how the installation went.")
    try:
        code = _DWORD(1)
        if kernel.WaitForSingleObject(start.process, 3 * 60 * 1000) != 0:
            raise HelperError("The installation is still running on the PC. Look at its screen.")
        kernel.GetExitCodeProcess(start.process, ctypes.byref(code))
        return int(code.value)
    finally:
        kernel.CloseHandle(start.process)


def install() -> None:
    """Download the helper, check that it's the published one, and install it. Blocking.

    Windows asks for a Yes at the PC. The file is held from before the check
    until the installation has ended, so nothing can swap it in between.
    """
    import tempfile

    if RELEASE is None or not _on_windows():
        raise HelperError("There is no unlock helper to install yet.")
    import requests

    with tempfile.TemporaryDirectory(prefix="pdagent-unlock-", ignore_cleanup_errors=True) as folder:
        program = Path(folder) / "pdagent-unlock.exe"
        try:
            _download(RELEASE, program)
        except requests.RequestException as exc:
            raise HelperError(f"The helper couldn't be downloaded ({type(exc).__name__}). Check the PC's internet.") from None
        except OSError as exc:
            raise HelperError(f"The helper couldn't be saved on the PC ({type(exc).__name__}).") from None
        with _Held(program) as held:
            if held.sha256() != RELEASE.sha256.lower():
                raise HelperError("The download isn't the published helper, so I didn't install it.")
            code = _run_as_administrator(program, f"install {_own_sid()}")
    if code != 0 or not installed():
        raise HelperError("The installation didn't finish. The PC's screen says what went wrong.")
    logger.info("[unlock] helper %s installed", RELEASE.version)
