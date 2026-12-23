"""Find the optional agent tools on this PC, and run them without a shell.

Nothing is installed from here; ``status()`` only reports what is present so
the bot can say what to install.
"""

from __future__ import annotations

import asyncio
import contextlib
import glob
import importlib.util
import logging
import os
import platform
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# Characters cmd.exe treats specially. A .cmd/.bat launcher (e.g. an npm shim)
# is run through cmd.exe, which would interpret them in an argument.
_BATCH_UNSAFE = set('"%!^&|<>\r\n')


class UnsafeArgument(ValueError):
    """Raised when text can't be passed safely to a .cmd/.bat launcher."""


@dataclass(frozen=True)
class ToolInfo:
    key: str
    label: str
    found: bool
    path: str
    install_hint: str


def which(name: str) -> Optional[str]:
    return shutil.which(name)


def secret_names(from_bot_files: bool = False) -> set[str]:
    """The environment variables that hold the bot's keys.

    ``from_bot_files`` is for the coding agents: a key such as GOOGLE_API_KEY
    then counts only when the bot read it from its own files. One that the user
    set in Windows is for their projects too, and the agent gets it as it would
    in any terminal.
    """
    from pocket_desk_agent.configure import _INI_ENV_MAP, env_from_files

    keys = {env for (ftype, _section, _key), env in _INI_ENV_MAP.items() if ftype == "credentials"}
    if from_bot_files:
        keys = keys & env_from_files() | {name for name in keys if name.startswith("PDAGENT_")}
    return keys | {
        "TELEGRAM_BOT_TOKEN", "PDAGENT_OPENAI_API_KEY", "PDAGENT_ANTHROPIC_API_KEY", "PDAGENT_OPENROUTER_API_KEY",
    }


async def end_process(process: "asyncio.subprocess.Process", timeout: float = 5.0) -> None:
    """End a program the bot started, with everything it started itself.

    Tools installed with npm are a small wrapper around the real program;
    ending only the wrapper would leave that one running.
    """
    if process.returncode is not None:
        return
    from pocket_desk_agent.process_utils import kill_tree

    pid = getattr(process, "pid", None)
    if isinstance(pid, int):
        await asyncio.to_thread(kill_tree, pid)
    try:
        await asyncio.wait_for(process.wait(), timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()


def child_env(extra: Optional[dict[str, str]] = None, *, coding_agent: bool = False) -> dict[str, str]:
    """The environment for a program the bot starts, without the bot's own secrets.

    The bot loads its keys (Telegram token, AI keys, Dropbox, smart plug…) into
    its own environment; another program has no reason to see them. Only the
    ones a run needs are added back through ``extra``.
    """
    secret = secret_names(from_bot_files=coding_agent)
    env = {name: value for name, value in os.environ.items() if name not in secret}
    env.update(extra or {})
    return env


# ── Copies that ship inside the desktop apps ───────────────────────────
# The desktop apps carry their own command-line copies, often not on PATH.
# The Codex app keeps codex.exe in a folder whose name changes with each app
# update (bin\<hash>\codex.exe), plus an older bin\codex.exe.
_CODEX_APP_GLOBS = (r"%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe", r"%LOCALAPPDATA%\OpenAI\Codex\bin\codex.exe")
# Claude desktop downloads Claude Code for its Code tab (not checked on a PC yet).
_CLAUDE_APP_GLOBS = (r"%APPDATA%\Claude\claude-code\*\claude.exe",)
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")
_found: dict[str, Optional[str]] = {}


def _version_key(text: str) -> Optional[tuple]:
    """Sortable version from ``--version`` output; a pre-release sorts below its release."""
    match = _VERSION_RE.search(text or "")
    if not match:
        return None
    major, minor, patch, pre = match.groups()
    pre_parts = tuple((0, int(p)) if p.isdigit() else (1, p) for p in (pre or "").split(".") if p)
    return (int(major), int(minor), int(patch), 0 if pre else 1, pre_parts)


def _probe_version(path: str) -> Optional[tuple]:
    """Run ``<path> --version``; None when it doesn't run (e.g. a WindowsApps copy)."""
    try:
        completed = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=15,
            stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("%s --version didn't run: %s", path, exc)
        return None
    if completed.returncode != 0:
        return None
    return _version_key((completed.stdout or "") + " " + (completed.stderr or ""))


def newest_working(paths: list[str], probe: Optional[Callable[[str], Optional[tuple]]] = None) -> Optional[str]:
    """The copy with the highest version among those that actually run."""
    probe = probe or _probe_version
    best: Optional[tuple[tuple, str]] = None
    for path in paths:
        # Copies inside an app package (C:\Program Files\WindowsApps\…) refuse
        # to run from outside the app, so they're never picked.
        if "\\windowsapps\\" in path.lower().replace("/", "\\"):
            continue
        version = probe(path)
        if version is None:
            continue
        if best is None or version > best[0]:
            best = (version, path)
    return best[1] if best else None


def _app_copies(patterns: tuple[str, ...]) -> list[str]:
    if platform.system() != "Windows":
        return []
    found: list[str] = []
    for pattern in patterns:
        found += [p for p in glob.glob(os.path.expandvars(pattern)) if os.path.isfile(p)]
    return found


def _find(name: str, app_patterns: tuple[str, ...]) -> Optional[str]:
    """``name`` on PATH, else the newest working copy bundled with its desktop app."""
    on_path = which(name)
    if on_path:
        return on_path
    # Only a copy that's still there is remembered: an app update replaces the
    # folder, and an app installed later must be found without a restart.
    known = _found.get(name)
    if known is None or not os.path.isfile(known):
        known = newest_working(_app_copies(app_patterns))
        _found[name] = known
    return known


def find_codex() -> Optional[str]:
    return _find("codex", _CODEX_APP_GLOBS)


def find_claude_cli() -> Optional[str]:
    return _find("claude", _CLAUDE_APP_GLOBS)


def find_agy() -> Optional[str]:
    return which("agy")


def reset_cache() -> None:
    _found.clear()


# ── The desktop apps themselves ────────────────────────────────────────
def codex_app_installed() -> bool:
    if platform.system() != "Windows":
        return False
    roots = [os.path.expandvars(r"%LOCALAPPDATA%\OpenAI\Codex")]
    roots += glob.glob(os.path.expandvars(r"%PROGRAMFILES%\WindowsApps\OpenAI.Codex_*"))
    return any(os.path.isdir(root) for root in roots)


def claude_app_installed() -> bool:
    if platform.system() != "Windows":
        return False
    try:
        from pocket_desk_agent.handlers.claude import _claude_desktop_exe_candidates
    except Exception:
        return False
    if any(os.path.isfile(p) for p in _claude_desktop_exe_candidates()):
        return True
    return bool(glob.glob(os.path.expandvars(r"%PROGRAMFILES%\WindowsApps\*Claude*")))


def antigravity_app_installed() -> bool:
    if platform.system() != "Windows":
        return False
    try:
        from pocket_desk_agent.ide_launcher import find_ide_executable

        return find_ide_executable("antigravity") is not None
    except Exception:
        return False


def is_batch_launcher(path: str) -> bool:
    return platform.system() == "Windows" and os.path.splitext(path)[1].lower() in {".cmd", ".bat"}


def checked_argv(executable: str, args: list[str]) -> list[str]:
    """``[executable, *args]``, refusing text cmd.exe would interpret.

    Programs are always started with an argument list, never a shell. A
    Windows .cmd/.bat launcher still goes through cmd.exe, so text typed in
    Telegram (a prompt) must not contain its special characters there.
    """
    if is_batch_launcher(executable):
        for arg in args:
            if any(ch in _BATCH_UNSAFE for ch in arg):
                raise UnsafeArgument(
                    "This tool is installed as a .cmd launcher, which can't safely receive "
                    'the characters " % ! ^ & | < > or line breaks. Remove them from the text and try again.'
                )
    return [executable, *args]


def claude_sdk_available() -> bool:
    return importlib.util.find_spec("claude_agent_sdk") is not None


def status() -> list[ToolInfo]:
    from pocket_desk_agent import agent_desktop

    codex = find_codex() or ""
    claude = find_claude_cli() or ""
    agy = find_agy() or ""
    deskdive = which("deskdive") or ""
    t3 = which("t3") or ""
    from pocket_desk_agent.integrations.screen_agents import FREEFALL, LOCALDIVE

    freefall = FREEFALL.executable() or ""
    localdive = LOCALDIVE.executable() or ""
    ad = agent_desktop.find_executable()
    return [
        ToolInfo("codex", "Codex command line (app-server)", bool(codex), codex,
                 "Comes with the Codex app; or: npm install -g @openai/codex, then sign in once with: codex"),
        ToolInfo("claudecode", "Claude Code (Agent SDK)", claude_sdk_available(), "claude-agent-sdk" if claude_sdk_available() else "",
                 "pip install claude-agent-sdk, and sign in once with: claude"),
        ToolInfo("claude", "Claude Code command line (Remote Control)", bool(claude), claude,
                 "Install Claude Code and sign in once with: claude"),
        ToolInfo("agy", "Antigravity command line (agy)", bool(agy), agy,
                 "Install the Antigravity CLI and sign in once with: agy"),
        ToolInfo("agentdesktop", "agent-desktop (works the desktop apps' windows)", ad is not None, str(ad or ""),
                 "Send /setup agent-desktop and I'll install it"),
        ToolInfo("deskdive", "DeskDive (screen control, last resort)", bool(deskdive), deskdive,
                 "Optional. See github.com/lymvista/DeskDive and run: deskdive doctor"),
        ToolInfo("freefall", "Freefall (screen agent)", bool(freefall), freefall,
                 "Optional. See github.com/walidboulanouar/freefall (Windows is a preview)"),
        ToolInfo("localdive", "localdive (offline screen agent on Ollama)", bool(localdive), localdive,
                 "Optional. See github.com/EschatiaLabs/localdive, then run: localdive setup"),
        ToolInfo("t3", "T3 Code (t3 command)", bool(t3), t3,
                 "Optional. See github.com/pingdotgg/t3code"),
    ]


def desktop_apps() -> dict[str, bool]:
    """Which of the three desktop apps are installed."""
    return {
        "claude": claude_app_installed(),
        "codex": codex_app_installed(),
        "antigravity": antigravity_app_installed(),
    }
