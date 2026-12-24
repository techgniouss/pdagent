"""
Auto-update manager for Pocket Desk Agent.

Checks PyPI for released updates and installs the exact version it found
(``pip install pocket-desk-agent==X``) — always, regardless of whether the bot
is running from a git checkout. On Windows, files the running bot holds open
are worked around by ``update_install`` / ``update_helper``. This tracks published releases only; it never pulls unreleased
commits into a checkout.

Public API
----------
VERSION               -> str          (semantic version of this release)
check_for_updates()   -> UpdateInfo
apply_update()        -> (success: bool, message: str)
get_version_string()  -> str          (formatted for display)
startup_update_check()-> UpdateInfo   (logs result, returns info)
update_checker_loop() -> coroutine    (periodic background checker)
"""

import asyncio
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List

import requests

from pocket_desk_agent import __version__ as _PACKAGE_VERSION

logger = logging.getLogger(__name__)

# ── Version ───────────────────────────────────────────────────────────────────
# Single source of truth: pyproject.toml [project].version. Bumping it there
# propagates automatically via importlib.metadata. The git SHA is appended at
# runtime so users see both the human-readable version and exact commit.
VERSION = _PACKAGE_VERSION

# ── Repo coordinates ─────────────────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).parent.parent.resolve()

PYPI_JSON_URL = "https://pypi.org/pypi/pocket-desk-agent/json"


def _is_git_repo() -> bool:
    """Return True if the project root is a git repository (source checkout).

    ``.git`` is a directory in a normal clone but a file in git worktrees,
    so check for existence rather than ``is_dir()``.
    """
    return (PROJECT_ROOT / ".git").exists()


def is_git_repo() -> bool:
    """Public alias for _is_git_repo."""
    return _is_git_repo()


def _parse_version(v: str) -> tuple:
    """Parse a version string into a comparable (major, minor, patch) tuple.

    Tolerates pre-release/dev suffixes ("1.0.0rc1" -> (1, 0, 0)) and short
    versions ("1.2" -> (1, 2, 0)), so equal releases always compare equal.
    """
    parts: list[int] = []
    for chunk in str(v).strip().lstrip("vV").split(".")[:3]:
        match = re.match(r"\d+", chunk)
        if not match:
            break
        parts.append(int(match.group(0)))
    if not parts:
        return (0, 0, 0)
    parts.extend([0] * (3 - len(parts)))
    return tuple(parts)


# ── Cached state (module-level, survives across calls) ────────────────────────
_last_check_result: Optional["UpdateInfo"] = None
_last_check_time: Optional[datetime] = None


@dataclass
class UpdateInfo:
    """Result of a check-for-updates query."""
    up_to_date: bool
    local_sha: str
    remote_sha: str
    remote_message: str          # summary of the latest available update
    remote_author: str
    remote_date: str
    commits_behind: int          # 0 if up-to-date or unknown
    changelog: List[str] = field(default_factory=list)   # optional recent update summaries
    error: Optional[str] = None  # set when the check itself failed


# ── Git helpers ───────────────────────────────────────────────────────────────

def _run_git(*args, cwd: Path = PROJECT_ROOT) -> subprocess.CompletedProcess:
    """Run a git sub-command and return the completed process."""
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def get_local_sha() -> str:
    """Return the current local HEAD commit SHA (full)."""
    try:
        result = _run_git("rev-parse", "HEAD")
        return result.stdout.strip()
    except Exception as exc:
        logger.warning(f"[updater] Could not read local SHA: {exc}")
        return "unknown"


def get_local_short_sha() -> str:
    """Return the current local HEAD commit SHA (short 7-char)."""
    sha = get_local_sha()
    return sha[:7] if sha != "unknown" else sha


def get_version_string() -> str:
    """Human-readable version string: v1.0.0 (abc1234) for git, v1.0.0 for PyPI."""
    if not _is_git_repo():
        return f"v{VERSION}"
    short_sha = get_local_short_sha()
    return f"v{VERSION} ({short_sha})"


def get_local_commit_date() -> str:
    """Return the date of the local HEAD commit."""
    try:
        result = _run_git("log", "-1", "--format=%ci")
        return result.stdout.strip()
    except Exception:
        return "unknown"


# ── Update check ──────────────────────────────────────────────────────────────

def check_pypi_version() -> UpdateInfo:
    """
    Query PyPI for the latest published version of pocket-desk-agent.

    Returns an UpdateInfo where:
      - local_sha = "pypi-install"
      - remote_sha = latest version string on PyPI
      - up_to_date = True if installed version >= PyPI latest
    """
    global _last_check_result, _last_check_time

    try:
        response = requests.get(PYPI_JSON_URL, timeout=10)
        response.raise_for_status()
        data = response.json()
        latest = data["info"]["version"]
        current = VERSION

        up_to_date = _parse_version(current) >= _parse_version(latest)

        result = UpdateInfo(
            up_to_date=up_to_date,
            local_sha="pypi-install",
            remote_sha=latest,
            remote_message=f"v{latest} available on PyPI",
            remote_author="",
            remote_date="",
            commits_behind=0 if up_to_date else 1,
            changelog=[] if up_to_date else _whats_new(latest),
        )
    except requests.exceptions.ConnectionError:
        result = UpdateInfo(
            up_to_date=True,
            local_sha="pypi-install",
            remote_sha="unknown",
            remote_message="",
            remote_author="",
            remote_date="",
            commits_behind=0,
            error="No network connection — PyPI version check skipped.",
        )
    except Exception as exc:
        result = UpdateInfo(
            up_to_date=True,
            local_sha="pypi-install",
            remote_sha="unknown",
            remote_message="",
            remote_author="",
            remote_date="",
            commits_behind=0,
            error=str(exc),
        )

    _last_check_result = result
    _last_check_time = datetime.now(timezone.utc)
    return result


_whats_new_cache: dict[str, List[str]] = {}


def _whats_new(version: str) -> List[str]:
    """The new version's top changelog lines (fetched once per version)."""
    if version not in _whats_new_cache:
        try:
            from pocket_desk_agent.whats_new import fetch_highlights

            _whats_new_cache[version] = fetch_highlights(version)
        except Exception as exc:
            logger.debug("[updater] what's new unavailable: %s", exc)
            return []
    return _whats_new_cache[version]


def check_for_updates() -> UpdateInfo:
    """
    Check PyPI for the latest published version of pocket-desk-agent.

    Always uses PyPI regardless of install type — tracks releases, not commits.
    Returns an UpdateInfo. On network errors, up_to_date=True (safe default)
    and a non-None .error field.
    """
    return check_pypi_version()


def get_last_check() -> tuple[Optional["UpdateInfo"], Optional[datetime]]:
    """Return the cached result and timestamp of the last update check."""
    return _last_check_result, _last_check_time


# ── Apply update ──────────────────────────────────────────────────────────────

def apply_update() -> tuple[bool, str]:
    """
    Apply an update by upgrading the ``pocket-desk-agent`` package from PyPI.

    Always goes through PyPI, even when running from a git checkout — this
    keeps /update scoped to published releases instead of pulling unreleased
    commits into a checkout.
    """
    return apply_pypi_update()


# Set when an in-process install hit a Windows file lock; the restart then
# hands the install to update_helper, which runs after this process exits.
_pending_handoff_version: Optional[str] = None


async def restart_bot_after_delay(delay: float = 2.0, bot=None, chat_id: Optional[int] = None) -> None:
    """Wait briefly so pending messages flush, then restart the bot process."""
    from pocket_desk_agent.update_install import spawn_bot_process, spawn_update_helper

    await asyncio.sleep(delay)
    # os._exit() below skips post_stop, so do its work here: stop any live
    # remote-desktop session (and its public tunnel) and the coding agents, and
    # mark their open approvals, instead of leaving them behind.
    try:
        from pocket_desk_agent.handlers.remote import teardown_all_sessions

        await asyncio.wait_for(teardown_all_sessions(bot), timeout=15.0)
    except Exception as exc:
        logger.warning(f"[updater] remote teardown before restart failed: {exc}")
    try:
        from pocket_desk_agent.handlers.agents import shutdown as shutdown_agents

        await asyncio.wait_for(shutdown_agents(bot), timeout=20.0)
    except Exception as exc:
        logger.warning(f"[updater] stopping the agents before restart failed: {exc}")
    # Release the single-instance lock so the replacement doesn't see us alive.
    try:
        from pocket_desk_agent.app_paths import app_path

        app_path("bot.pid").unlink(missing_ok=True)
    except Exception:
        pass

    if _pending_handoff_version:
        started = spawn_update_helper(_pending_handoff_version, os.getpid())
    else:
        started = spawn_bot_process()
    if not started:
        logger.error("[updater] restart failed; the bot keeps running")
        try:
            from pocket_desk_agent.app_paths import app_path

            app_path("bot.pid").write_text(str(os.getpid()), encoding="utf-8")
            if bot is not None and chat_id is not None:
                await bot.send_message(
                    chat_id=chat_id,
                    text="❌ The restart didn't work, so the bot keeps running as it was. "
                    "On the PC, run: pdagent restart",
                )
        except Exception as exc:
            logger.warning("[updater] could not report the failed restart: %s", exc)
        return
    os._exit(0)


# ── PyPI update ───────────────────────────────────────────────────────────────

def apply_pypi_update() -> tuple[bool, str]:
    """
    Upgrade the installed package to the exact version PyPI reported.

    Returns (False, msg) without restarting if already up to date or the
    install failed. Returns (True, msg) when the caller should restart: either
    the new version is installed, or (Windows) files were in use and the
    install will finish in a helper process after this bot exits.
    """
    global _pending_handoff_version
    from pocket_desk_agent.update_install import (
        install_version,
        is_valid_version,
        looks_like_file_lock_error,
    )

    info = check_pypi_version()
    if info.error:
        return False, f"❌ Could not reach PyPI: {info.error}"
    if info.up_to_date:
        return False, f"✅ Already on latest version `v{VERSION}`."
    target = info.remote_sha
    if not is_valid_version(target):
        return False, f"❌ PyPI returned an unexpected version string: {target!r}"

    ok, detail = install_version(target)
    if ok:
        _pending_handoff_version = None
        return True, f"✅ Upgraded to `v{target}` successfully!"
    if os.name == "nt" and looks_like_file_lock_error(detail):
        # Some installed files are open because this bot is running. Finish
        # the install after the bot exits instead of failing.
        _pending_handoff_version = target
        return True, (
            f"⏳ Some files are in use while the bot runs, so v{target} will be "
            "installed right after the bot stops. The bot will be back in about a minute "
            "and will tell you whether the update worked."
        )
    tail = detail.strip()[-400:] or "no output"
    return False, (
        f"❌ pip could not install v{target}:\n`{tail}`\n\n"
        "Manual fix: `pdagent stop`, then `py -m pip install -U pocket-desk-agent`, then `pdagent start`."
    )


def format_update_result(result: dict) -> str:
    """Telegram text for an update outcome saved by update_helper."""
    version = result.get("version", "?")
    if result.get("ok"):
        return f"✅ Update finished: now on v{version}."
    detail = str(result.get("detail", "")).strip()[-300:]
    return (
        f"❌ The update to v{version} did not finish, so the bot restarted on v{VERSION}.\n\n"
        f"{detail}\n\nManual fix: run `pdagent stop`, then "
        "`py -m pip install -U pocket-desk-agent`, then `pdagent start`."
    )


# ── Startup check ─────────────────────────────────────────────────────────────

def startup_update_check() -> UpdateInfo:
    """
    Run an update check at startup and log the result.

    This is meant to be called once from main.py during bot initialization.
    """
    logger.info(f"[updater] Bot version: {get_version_string()}")
    logger.info(f"[updater] Checking for updates at startup...")

    info = check_for_updates()

    if info.error:
        logger.warning(f"[updater] Startup check failed: {info.error}")
    elif info.up_to_date:
        logger.info("[updater] ✅ Bot is up to date.")
    else:
        by = f" by {info.remote_author}" if info.remote_author else ""
        logger.info(
            f"[updater] ⚠️  Update available! "
            f"Latest: {info.remote_message}{by}"
        )

    return info


# ── Periodic background checker ──────────────────────────────────────────────

async def update_checker_loop(
    interval_seconds: int = 3600,
    notify_callback=None,
    already_told: Optional[str] = None,
):
    """
    Background coroutine that periodically checks for updates.

    Args:
        interval_seconds: How often to check (default: 1 hour).
        notify_callback:  async callable(UpdateInfo) called when a new update
                          is detected.  Receives the UpdateInfo so the caller
                          can send Telegram notifications.
        already_told:     the version the user was told about at startup.
    """
    logger.info(
        f"[updater] Periodic update checker started "
        f"(interval: {interval_seconds}s / {interval_seconds // 60}min)"
    )

    _last_notified_version = already_told

    while True:
        await asyncio.sleep(interval_seconds)
        from pocket_desk_agent.config import Config

        if not Config.AUTO_UPDATE_ENABLED:
            continue

        try:
            info = await asyncio.to_thread(check_for_updates)

            if info.error:
                logger.debug(f"[updater] Periodic check error: {info.error}")
                continue

            if not info.up_to_date:
                if info.remote_sha == _last_notified_version:
                    logger.debug(f"[updater] Already notified for v{info.remote_sha}, skipping.")
                    continue
                logger.info(f"[updater] 🔔 New update available: v{info.remote_sha}")
                _last_notified_version = info.remote_sha
                if notify_callback:
                    try:
                        await notify_callback(info)
                    except Exception as cb_err:
                        logger.error(f"[updater] Notify callback error: {cb_err}")
            else:
                _last_notified_version = None  # reset so re-notify if version bumps again
                logger.debug("[updater] Periodic check: still up to date.")

        except Exception as exc:
            logger.error(f"[updater] Periodic check crashed: {exc}", exc_info=True)


def format_update_notification(info: UpdateInfo) -> str:
    """Format an UpdateInfo into a user-friendly Telegram message."""
    msg = (
        f"🔔 *Update Available!*\n\n"
        f"📦 Installed: `v{VERSION}`\n"
        f"🆕 Latest: `v{info.remote_sha}`\n\n"
    )
    if info.changelog:
        msg += "*What's new:*\n" + "\n".join(f"• {_md_escape(line)}" for line in info.changelog) + "\n\n"
    elif info.remote_message:
        msg += f"💬 _{info.remote_message}_\n\n"
    msg += "⬆️ Use /update to upgrade and restart the bot."
    return msg


def _md_escape(text: str) -> str:
    """Escape Telegram's legacy Markdown marks so a changelog line can't break the message."""
    return re.sub(r"([_*`\[])", r"\\\1", text)
