"""Finds, checks and installs the cloudflared program on Windows.

Used by the ``/remote`` flow: if cloudflared is missing or doesn't start, the
bot asks the user and then calls :func:`winget_install_cloudflared`.

A program installed while the bot runs isn't on the bot's own PATH, which was
fixed when it started, so the search also reads the current PATH from the
registry and looks where winget, Chocolatey and Scoop put it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from pocket_desk_agent.config import Config

logger = logging.getLogger(__name__)

_WINGET_TIMEOUT_SECS = 300.0
# The first start of a new program can wait for a virus scan.
_RUN_CHECK_TIMEOUT_SECS = 30.0

_CANDIDATE_PATHS = (
    r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
    r"C:\Program Files\cloudflared\cloudflared.exe",
)
# (path, modified time) of copies that started, so each is checked once.
_working: set[tuple[str, float]] = set()


def no_window_flags() -> int:
    """Keeps a helper program from opening its own console window.

    The bot has no console when it runs in the background, so Windows would
    give each command-line program it starts a window of its own, and closing
    that window ends the program.
    """
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _registry_path_dirs() -> list[str]:
    """The folders on the user's and the PC's PATH as they are now."""
    if platform.system() != "Windows":
        return []
    try:
        import winreg
    except ImportError:
        return []
    dirs: list[str] = []
    for root, key_name in (
        (winreg.HKEY_CURRENT_USER, "Environment"),  # type: ignore[attr-defined]
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),  # type: ignore[attr-defined]
    ):
        try:
            with winreg.OpenKey(root, key_name) as key:  # type: ignore[attr-defined]
                value, _ = winreg.QueryValueEx(key, "Path")  # type: ignore[attr-defined]
        except OSError:
            continue
        dirs += [os.path.expandvars(part.strip().strip('"')) for part in str(value).split(";") if part.strip()]
    return dirs


def find_installed_binaries() -> list[str]:
    """Every cloudflared.exe in the usual places, the one on PATH first."""
    found: list[str] = []
    on_path = shutil.which("cloudflared")
    if on_path:
        found.append(on_path)

    search = [Path(p) for p in _CANDIDATE_PATHS]
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        winget = Path(local_appdata) / "Microsoft" / "WinGet"
        search.append(winget / "Links" / "cloudflared.exe")
        # Without admin rights or developer mode winget can't make the link
        # above, and the program stays in its package folder only.
        try:
            search += sorted((winget / "Packages").glob("Cloudflare.cloudflared_*/cloudflared*.exe"))
        except OSError:
            pass
    program_files = os.environ.get("ProgramFiles")
    if program_files:
        search.append(Path(program_files) / "WinGet" / "Links" / "cloudflared.exe")
    program_data = os.environ.get("ProgramData")
    if program_data:
        search.append(Path(program_data) / "chocolatey" / "bin" / "cloudflared.exe")
    if platform.system() == "Windows":
        search.append(Path.home() / "scoop" / "shims" / "cloudflared.exe")
    search += [Path(folder) / "cloudflared.exe" for folder in _registry_path_dirs()]

    seen = {os.path.normcase(path) for path in found}
    for candidate in search:
        key = os.path.normcase(str(candidate))
        try:
            if key not in seen and candidate.is_file():
                seen.add(key)
                found.append(str(candidate))
        except OSError:
            continue
    return found


def find_installed_binary() -> Optional[str]:
    """The first cloudflared found, or None."""
    found = find_installed_binaries()
    return found[0] if found else None


def run_problem(path: str) -> str:
    """Why ``path`` doesn't start, in plain words; "" when it works. Blocking."""
    try:
        stamp = (path, os.stat(path).st_mtime)
    except OSError:
        stamp = (path, 0.0)
    if stamp in _working:
        return ""
    try:
        completed = subprocess.run(
            [path, "--version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_RUN_CHECK_TIMEOUT_SECS, stdin=subprocess.DEVNULL, creationflags=no_window_flags(),
        )
    except subprocess.TimeoutExpired:
        return "it didn't answer in 30 seconds, so a security program may be holding it back"
    except OSError as exc:
        code = getattr(exc, "winerror", None)
        if code in (225, 226):
            return "Windows Security blocked it as unwanted software"
        if code in (1260, 4551):
            return "a Windows app control rule (such as Smart App Control) blocked it"
        if code == 5 or isinstance(exc, PermissionError):
            return "Windows refused to start it (access denied)"
        if code in (193, 216):
            return "the file is damaged or made for another kind of PC"
        return f"Windows couldn't start it ({exc.strerror or type(exc).__name__})"
    output = f"{completed.stdout}\n{completed.stderr}"
    if completed.returncode != 0 or "cloudflared" not in output.lower():
        return f"it stopped with an error (exit code {completed.returncode})"
    _working.add(stamp)
    return ""


def pick_working_binary(preferred: str) -> tuple[Optional[str], str]:
    """(a cloudflared that starts, "") or (None, why the preferred one doesn't). Blocking."""
    problem = run_problem(preferred)
    if not problem:
        return preferred, ""
    logger.warning("[remote] cloudflared at %s doesn't work: %s", preferred, problem)
    for candidate in find_installed_binaries():
        if os.path.normcase(candidate) != os.path.normcase(preferred) and not run_problem(candidate):
            logger.info("[remote] using cloudflared at %s instead", candidate)
            return candidate, ""
    return None, problem


def winget_available() -> bool:
    return shutil.which("winget") is not None


async def _run_winget(extra: list[str]) -> tuple[Optional[int], str]:
    """(exit code, output); the code is None when winget didn't run or finish."""
    cmd = [
        "winget",
        "install",
        "--id",
        "Cloudflare.cloudflared",
        "-e",
        "--accept-source-agreements",
        "--accept-package-agreements",
        "--silent",
        *extra,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=no_window_flags(),
        )
    except FileNotFoundError:
        return None, "winget disappeared before we could run it."
    except Exception as exc:
        logger.exception("[remote] winget spawn failed")
        return None, f"Could not launch winget: {exc}"
    try:
        stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=_WINGET_TIMEOUT_SECS)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return None, (
            "The install didn't finish in 5 minutes. Windows may be waiting for someone to press Yes "
            "on a permission prompt at the PC. Press it, then send /remote again."
        )
    output = (stdout_bytes or b"").decode("utf-8", errors="replace").strip()
    logger.debug("[remote][winget] exit=%s output=%s", proc.returncode, output)
    return proc.returncode, output


def _find_working() -> tuple[Optional[str], str]:
    """(first installed copy that starts, "") or (None, what's wrong). Blocking."""
    problem = ""
    for candidate in find_installed_binaries():
        this = run_problem(candidate)
        if not this:
            return candidate, ""
        problem = problem or this
    return None, problem


async def winget_install_cloudflared(force: bool = False) -> tuple[bool, str]:
    """Install cloudflared with winget and return (ok, its path or what went wrong).

    The single-file ("portable") package comes first: it installs for this
    user alone, so Windows doesn't ask for permission at the PC, which someone
    on their phone couldn't answer. The normal package is the fallback.

    ``force`` installs again although a copy is there (one that doesn't start).
    Sets ``Config.CLOUDFLARED_PATH`` so the running bot finds the new copy.
    """
    if platform.system() != "Windows":
        return False, "Auto-install via winget is only supported on Windows."

    if not force:
        working, _ = await asyncio.to_thread(_find_working)
        if working:
            Config.CLOUDFLARED_PATH = working
            logger.info("[remote] cloudflared already present at %s", working)
            return True, working

    if not winget_available():
        return (
            False,
            "This PC doesn't have winget, Windows' own installer. Either install \"App Installer\" from the "
            "Microsoft Store and send /remote again, or download cloudflared on the PC from "
            "https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/ "
            "(the Windows .msi) and run it.",
        )

    again = ["--force"] if force else []
    problem = ""
    for extra in (["--installer-type", "portable", *again], again):
        logger.info("[remote] running winget install for cloudflared %s", " ".join(extra))
        code, output = await _run_winget(list(extra))
        # Some winget results are errors even when the program is there, so
        # what counts is whether a copy starts now.
        working, run_error = await asyncio.to_thread(_find_working)
        if working:
            Config.CLOUDFLARED_PATH = working
            logger.info("[remote] cloudflared installed at %s (winget exit %s)", working, code)
            return True, working
        if run_error:
            problem = f"cloudflared was installed, but it doesn't start: {run_error}."
        elif code is None:
            return False, output
        elif code == 0:
            problem = (
                "winget says it installed cloudflared, but I can't find it. "
                "Restart the bot with /restart, then send /remote again."
            )
        else:
            problem = f"winget couldn't install it (exit {code}).\n{output[-400:] or '(it gave no reason)'}"
    return False, problem
