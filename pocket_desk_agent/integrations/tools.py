"""Find the optional agent tools on this PC, and run them without a shell.

Nothing is installed from here; ``status()`` only reports what is present so
the bot can say what to install.
"""

from __future__ import annotations

import importlib.util
import os
import platform
import shutil
from dataclasses import dataclass
from typing import Optional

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

    codex = which("codex") or ""
    claude = which("claude") or ""
    agy = which("agy") or ""
    deskdive = which("deskdive") or ""
    t3 = which("t3") or ""
    ad = agent_desktop.find_executable()
    return [
        ToolInfo("codex", "Codex (app-server)", bool(codex), codex,
                 "Install the Codex CLI (npm install -g @openai/codex) and sign in once with: codex"),
        ToolInfo("claudecode", "Claude Code (Agent SDK)", claude_sdk_available(), "claude-agent-sdk" if claude_sdk_available() else "",
                 "pip install claude-agent-sdk, and sign in once with: claude"),
        ToolInfo("claude", "Claude Code CLI (Remote Control)", bool(claude), claude,
                 "Install Claude Code and sign in once with: claude"),
        ToolInfo("agy", "Antigravity CLI (agy)", bool(agy), agy,
                 "Install the Antigravity CLI and sign in once with: agy"),
        ToolInfo("agentdesktop", "agent-desktop (app buttons and on-screen approvals)", ad is not None, str(ad or ""),
                 "npm install -g agent-desktop  (or run: pdagent setup)"),
        ToolInfo("deskdive", "DeskDive (screen control, last resort)", bool(deskdive), deskdive,
                 "Optional. See github.com/lymvista/DeskDive and run: deskdive doctor"),
        ToolInfo("t3", "T3 Code (t3 command)", bool(t3), t3,
                 "Optional. See github.com/pingdotgg/t3code"),
    ]
