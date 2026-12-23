"""Installs agent-desktop for the bot: one tap in Telegram, nothing to do on the PC.

agent-desktop (https://github.com/vercel-labs/agent-desktop, Apache-2.0) is a
single Windows program. Its npm package only adds shortcuts around that program,
so Node.js isn't needed: this module downloads the very same package from the
npm registry, takes the one program for this PC out of it, and keeps it in the
bot's own folder (``~/.pdagent/tools``). No administrator rights are used and
nothing else on the PC changes.

The package and the programs in it are pinned to the versions that were checked
with this version of the bot. A download with any other content is thrown away.
"""

from __future__ import annotations

import hashlib
import logging
import os
import platform
import shutil
import tarfile
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional

import requests

from pocket_desk_agent import agent_desktop
from pocket_desk_agent.app_paths import app_path

logger = logging.getLogger(__name__)

VERSION = "1.4.1"  # pinned; change it together with the hashes below, after a test on a PC
_URL = f"https://registry.npmjs.org/agent-desktop/-/agent-desktop-{VERSION}.tgz"
_PACKAGE_SHA256 = "27ea031124b5f7eacb687644f122ffc1545dd967837e783085539f37465449c9"
# {processor: (file in the package, its SHA-256)}
_PROGRAMS = {
    "x64": ("package/bin/agent-desktop-win32-x64.exe", "48a53a92809ea506985ae67d3961327474670964899307e0657ca65ae811192c"),
    "arm64": ("package/bin/agent-desktop-win32-arm64.exe", "20c929c511868b163767cc45fa8f7ba4a4bcf4ca5b30f0fcb985b304f1959c33"),
}
DOWNLOAD_MB = 19
_MAX_BYTES = 40 * 1024 * 1024
_VIRUS_FOUND = 225  # Windows: the file was blocked as a possible virus
_VIRUS_DELETED = 226

_busy = threading.Lock()


class InstallError(Exception):
    """Why it couldn't be installed, in words for the user."""


def processor() -> Optional[str]:
    return {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower())


def is_offered() -> bool:
    """Whether this PC could have agent-desktop and doesn't."""
    return (
        platform.system() == "Windows" and processor() is not None
        and not agent_desktop.is_turned_off() and not agent_desktop.is_available()
    )


def needs_newer_copy() -> bool:
    """Whether the bot's own copy is from an earlier version of the bot."""
    exe = agent_desktop.own_copy()
    return exe is not None and exe.parent.name != VERSION and agent_desktop.find_executable() == exe


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _download(target: Path) -> None:
    try:
        with requests.get(_URL, stream=True, timeout=(15, 60)) as answer:
            if answer.status_code != 200:
                raise InstallError(f"The download site answered with an error ({answer.status_code}). Try again later.")
            size = 0
            with open(target, "wb") as handle:
                for block in answer.iter_content(256 * 1024):
                    size += len(block)
                    if size > _MAX_BYTES:
                        raise InstallError("The download wasn't the file I expected, so I threw it away.")
                    handle.write(block)
    except requests.exceptions.SSLError as exc:
        raise InstallError(
            "The PC couldn't make a secure connection to registry.npmjs.org. "
            "A company network or an antivirus that reads web traffic can cause this."
        ) from exc
    except requests.RequestException as exc:
        raise InstallError("The PC couldn't download it. Check the PC's internet connection.") from exc
    if _sha256(target) != _PACKAGE_SHA256:
        raise InstallError("The download wasn't the file I expected, so I threw it away. Try again later.")


def _blocked(exc: OSError) -> bool:
    return getattr(exc, "winerror", None) in (_VIRUS_FOUND, _VIRUS_DELETED)


def _antivirus_text(folder: Path) -> str:
    return (
        "The antivirus on the PC blocked or removed it. It can happen with small programs that control other apps. "
        f"If you want it, allow this folder in the antivirus and try again: {folder}"
    )


def _place(package: Path, member: str, wanted: str, exe: Path) -> None:
    """Take one program out of the checked package and put it in its folder."""
    exe.parent.mkdir(parents=True, exist_ok=True)
    fresh = exe.with_name(exe.name + ".new")
    try:
        with tarfile.open(package, "r:gz") as archive:
            source = archive.extractfile(member)
            if source is None:
                raise InstallError("The package doesn't hold the program for this PC.")
            with source, open(fresh, "wb") as handle:
                shutil.copyfileobj(source, handle)
        if _sha256(fresh) != wanted:
            raise InstallError("The program in the download wasn't the one I expected, so I threw it away.")
        os.replace(fresh, exe)
    finally:
        fresh.unlink(missing_ok=True)


def _try_out(exe: Path) -> None:
    """Start the program once; it must answer before the bot relies on it."""
    agent_desktop.reset_cache()
    envelope = agent_desktop.run(["status"], exe=exe)
    if envelope is None:
        if not exe.is_file():
            raise InstallError(_antivirus_text(exe.parent))
        raise InstallError(
            "It was downloaded but doesn't start on this PC. Windows or an antivirus may be blocking it. "
            "I removed it again."
        )
    access = ((envelope.get("data") or {}).get("permissions") or {}).get("accessibility")
    if access == "denied":
        raise InstallError(
            "It starts, but Windows doesn't let it see other apps. Run the bot in your normal signed-in Windows "
            "session (not as a service), then try again."
        )


def install(tell: Callable[[str], None] = lambda step: None) -> Path:
    """Download, check, place and try agent-desktop. Blocking; raises :class:`InstallError`."""
    if platform.system() != "Windows":
        raise InstallError("agent-desktop works with Windows apps, and this PC doesn't run Windows.")
    kind = processor()
    if kind is None:
        raise InstallError("agent-desktop needs 64-bit Windows, and this PC runs another kind.")
    if agent_desktop.is_turned_off():
        raise InstallError("agent-desktop is turned off on this PC (AGENT_DESKTOP_ENABLED). Turn it on first.")
    if not _busy.acquire(blocking=False):
        raise InstallError("It's being installed already. I'll say so here when it's ready.")
    member, wanted = _PROGRAMS[kind]
    exe = agent_desktop.own_folder() / VERSION / "agent-desktop.exe"
    try:
        if not (exe.is_file() and _sha256(exe) == wanted):
            tell("downloading")
            scratch = app_path("tools")
            scratch.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=scratch, prefix="download-", ignore_cleanup_errors=True) as folder:
                package = Path(folder) / "package.tgz"
                _download(package)
                tell("checking")
                _place(package, member, wanted, exe)
        tell("trying")
        try:
            _try_out(exe)
        except InstallError:
            shutil.rmtree(exe.parent, ignore_errors=True)
            raise
    except OSError as exc:
        shutil.rmtree(exe.parent, ignore_errors=True)
        if _blocked(exc):
            raise InstallError(_antivirus_text(exe.parent)) from exc
        logger.warning("[agent-desktop] install failed: %s", exc)
        raise InstallError(f"The PC couldn't save it: {exc.strerror or type(exc).__name__}.") from exc
    except tarfile.TarError as exc:
        raise InstallError("The download was damaged. Try again.") from exc
    finally:
        agent_desktop.reset_cache()
        _busy.release()
    for old in agent_desktop.own_folder().iterdir():
        if old.is_dir() and old.name != VERSION:
            shutil.rmtree(old, ignore_errors=True)  # an earlier version's copy; in use, it goes next time
    logger.info("[agent-desktop] %s installed in %s", VERSION, exe.parent)
    return exe


def remove() -> bool:
    """Remove the bot's own copy. True when there was one; a copy from npm is left alone."""
    folder = agent_desktop.own_folder()
    had = agent_desktop.own_copy() is not None
    shutil.rmtree(folder, ignore_errors=True)
    agent_desktop.reset_cache()
    return had
