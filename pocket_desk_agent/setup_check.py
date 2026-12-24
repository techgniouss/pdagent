"""Checks the PC's setup when the bot starts, and repairs what it safely can.

An update replaces the bot's own code only. A PC set up with an older version
can still have a missing package, a saved AI model its provider has turned
off, a startup task that points at a Python that's gone, or a cloudflared that
doesn't start. So every start looks at these, the first one after an update
included, however the update was made.

* What belongs to the bot is repaired: its own packages, its saved model
  names, its own startup task. Doing it again changes nothing.
* agent-desktop, which works the apps' buttons, is offered once when it's
  missing, with a button that installs it. Nothing is installed without a tap.
* Anything else is the user's (cloudflared, their Cloudflare or Tailscale
  settings, their folders): the bot says what is missing and what to do.

The user hears about a repair once and about each open point once, not at
every start. ``/settings`` > Check setup shows everything again.
"""

from __future__ import annotations

import json
import logging
import platform
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from pocket_desk_agent.app_paths import app_path
from pocket_desk_agent.json_store import atomic_write_json

logger = logging.getLogger(__name__)

_STATE_FILE = "setup_check.json"
_MANUAL_UPDATE = "pdagent stop, then py -m pip install -U pocket-desk-agent, then pdagent start"


@dataclass
class Report:
    fixed: list[str] = field(default_factory=list)
    # {name of the point: what is wrong and what to do}
    todo: dict[str, str] = field(default_factory=dict)
    # The same for what would make the bot better but isn't needed.
    offers: dict[str, str] = field(default_factory=dict)

    def text(self, todo_keys: Optional[set[str]] = None) -> str:
        """The message for Telegram, with only ``todo_keys`` of the open points and offers; "" when empty."""
        todo = [text for key, text in self.todo.items() if todo_keys is None or key in todo_keys]
        offers = [text for key, text in self.offers.items() if todo_keys is None or key in todo_keys]
        blocks = []
        if self.fixed:
            blocks.append("Fixed:\n" + "\n".join(f"• {line}" for line in self.fixed))
        if todo:
            blocks.append("Needs you:\n" + "\n".join(f"• {line}" for line in todo))
        if offers:
            blocks.append("Recommended:\n" + "\n".join(f"• {line}" for line in offers))
        return "🔧 I checked this PC's setup.\n\n" + "\n\n".join(blocks) if blocks else ""


def _read_state() -> dict[str, Any]:
    try:
        data = json.loads(app_path(_STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(state: dict[str, Any]) -> None:
    try:
        atomic_write_json(app_path(_STATE_FILE), state)
    except OSError as exc:
        logger.debug("[setup] could not save the state: %s", exc)


# ── The bot's own packages ──────────────────────────────────────────────
def missing_requirements() -> list[str]:
    """The packages this version needs that are absent or too old, as pip takes them."""
    from importlib import metadata

    try:
        from packaging.requirements import InvalidRequirement, Requirement
    except ImportError:
        try:  # pip always brings its own copy
            from pip._vendor.packaging.requirements import InvalidRequirement, Requirement  # type: ignore
        except ImportError:
            return []
    try:
        wanted = metadata.requires("pocket-desk-agent") or []
    except metadata.PackageNotFoundError:
        return []
    missing = []
    for line in wanted:
        try:
            need = Requirement(line)
        except InvalidRequirement:
            continue
        # Optional extras are the user's choice, so they are never "missing".
        if need.marker is not None and not need.marker.evaluate({"extra": ""}):
            continue
        try:
            installed = metadata.version(need.name)
        except metadata.PackageNotFoundError:
            installed = ""
        if not installed or not need.specifier.contains(installed, prereleases=True):
            extras = f"[{','.join(sorted(need.extras))}]" if need.extras else ""
            missing.append(f"{need.name}{extras}{need.specifier}")
    return missing


def _check_packages(report: Report, state: dict[str, Any], version: str) -> None:
    missing = missing_requirements()
    if not missing:
        state.pop("pip_tried", None)
        return
    names = ", ".join(re.split(r"[\[<>=!~]", item)[0] for item in missing)
    tried = {"version": version, "missing": missing}
    if state.get("pip_tried") != tried:
        # Once for each version: a pip that can't work here must not run at every start.
        state["pip_tried"] = tried
        from pocket_desk_agent.update_install import install_requirements

        ok, detail = install_requirements(missing)
        if ok and not missing_requirements():
            report.fixed.append(f"Installed packages this version needs: {names}. Send /restart once to use them.")
            return
        logger.warning("[setup] could not install %s: %s", names, detail[-400:])
    report.todo["packages"] = (
        f"These packages are missing or too old, and I couldn't install them: {names}. On the PC run: {_MANUAL_UPDATE}."
    )


# ── Saved AI models that no longer exist ────────────────────────────────
_MODEL_SETTINGS = {
    # Config setting: (name for the user, key in the config file, where to change it)
    "GEMINI_MODEL": ("Gemini", "gemini_model", "/aimodel gemini model <name>"),
    "NVIDIA_MODEL": ("NVIDIA", "nvidia_model", "/aimodel nvidia"),
    "OPENAI_MODEL": ("OpenAI", "openai_model", "/aimodel openai"),
    "ANTHROPIC_MODEL": ("Claude", "anthropic_model", "/aimodel claude"),
}


def _check_models(report: Report) -> None:
    from pocket_desk_agent import configure
    from pocket_desk_agent.config import REPLACED_MODELS

    replaced = {name: pair for name, pair in REPLACED_MODELS.items() if name in _MODEL_SETTINGS}
    if not replaced:
        return
    path = configure.config_path()
    parser = configure.read_config(path)
    changed = False
    for name, (old, new) in replaced.items():
        label, key, where = _MODEL_SETTINGS[name]
        # Only a name saved in the bot's own file; one set another way stays,
        # and Config swaps it at each start.
        if parser.get("bot", key, fallback="").strip() != old:
            continue
        parser.set("bot", key, new)
        changed = True
        report.fixed.append(f"{label} turned off the model {old}, so I use {new} now. Change it with {where}.")
    if changed:
        configure.write_config_file(path, parser)


def _check_gemini(report: Report) -> None:
    """Google closed this way of using Gemini; whoever still has it hears what works now."""
    from pocket_desk_agent import model_lookup
    from pocket_desk_agent.config import Config
    from pocket_desk_agent.constants import AUTH_MODE_ANTIGRAVITY, AUTH_MODE_APIKEY

    if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
        return
    login = model_lookup._google_sign_in()
    if login is not None and login[0] == AUTH_MODE_ANTIGRAVITY:
        report.todo["gemini"] = (
            "Gemini: Google doesn't answer apps like this one with an Antigravity sign-in any more, and its rules "
            "don't allow it. Add a Gemini API key instead; you can make a free one on your phone."
        )


# ── Start with Windows ──────────────────────────────────────────────────
def _check_startup(report: Report) -> None:
    from pocket_desk_agent.startup_manager import StartupManager

    manager = StartupManager()
    if not manager.is_supported():
        return
    outcome = manager.repair()
    if outcome is None:
        return
    ok, detail = outcome
    if ok:
        report.fixed.append("Start with Windows pointed at an old copy of Python; it starts this one now.")
    else:
        logger.warning("[setup] startup task not repaired: %s", detail)
        report.todo["startup"] = (
            "Start with Windows is broken, so the bot won't come back after a restart of the PC. "
            "Turn it off and on again in /settings."
        )


# ── Remote desktop ──────────────────────────────────────────────────────
def _check_remote(report: Report) -> None:
    from pocket_desk_agent.config import Config

    if platform.system() != "Windows" or not Config.REMOTE_ENABLED:
        return
    from pocket_desk_agent.remote import tunnel

    mode = tunnel.tunnel_mode()
    if mode in ("tailscale", "tailscale-private"):
        try:
            tunnel.resolve_tailscale()
        except tunnel.TunnelSetupError as exc:
            report.todo["remote_settings"] = f"Remote desktop: {exc}"
        return
    if mode == "cloudflare" and not (Config.CLOUDFLARE_TUNNEL_TOKEN and Config.REMOTE_PUBLIC_URL):
        report.todo["remote_settings"] = (
            "Remote desktop is set to your own Cloudflare tunnel, but its token or address is missing. "
            "Add it, or go back to the quick link, in /remote setup."
        )
        return
    from pocket_desk_agent.remote.install import pick_working_binary

    try:
        working, problem = pick_working_binary(tunnel.resolve_binary())
    except tunnel.CloudflaredMissingError:
        report.todo["remote"] = "Remote desktop needs cloudflared, which isn't on this PC. Tap the button to add it."
        return
    if working is None:
        report.todo["remote"] = (
            f"Remote desktop: cloudflared is on this PC but doesn't start ({problem}). "
            "Tap the button to install it again."
        )
    else:
        Config.CLOUDFLARED_PATH = working


# ── agent-desktop ───────────────────────────────────────────────────────
def _check_agent_desktop(report: Report) -> None:
    from pocket_desk_agent import agent_desktop_install
    from pocket_desk_agent.handlers.setup import HOW_IT_INSTALLS, WHAT_IT_DOES

    if agent_desktop_install.is_offered():
        report.offers["agent_desktop"] = f"Add agent-desktop. {WHAT_IT_DOES} {HOW_IT_INSTALLS}"
    elif agent_desktop_install.needs_newer_copy():
        # The user asked for it once; keeping it current is the bot's own job.
        try:
            agent_desktop_install.install()
            report.fixed.append("Updated agent-desktop, which works your apps' buttons.")
        except agent_desktop_install.InstallError as exc:
            logger.info("[setup] agent-desktop not updated, using the older copy: %s", exc)


# ── Folders ─────────────────────────────────────────────────────────────
def _check_folders(report: Report) -> None:
    from pocket_desk_agent.config import Config

    folders = [Path(folder) for folder in Config.APPROVED_DIRECTORIES]
    if folders and not any(folder.is_dir() for folder in folders):
        report.todo["folders"] = (
            "None of the folders the bot may use exist any more, so file commands won't work. Set them with /approvedirs."
        )


def check(version: str, state: Optional[dict[str, Any]] = None) -> Report:
    """Look at everything and repair what is safe to repair. Blocking."""
    report = Report()
    memory = state if state is not None else _read_state()
    steps: tuple[tuple[str, Callable[[], None]], ...] = (
        ("packages", lambda: _check_packages(report, memory, version)),
        ("models", lambda: _check_models(report)),
        ("gemini", lambda: _check_gemini(report)),
        ("startup", lambda: _check_startup(report)),
        ("remote", lambda: _check_remote(report)),
        ("agent-desktop", lambda: _check_agent_desktop(report)),
        ("folders", lambda: _check_folders(report)),
    )
    for name, step in steps:
        try:
            step()
        except Exception:
            # One check that can't run must not keep the others from running.
            logger.exception("[setup] the %s check failed", name)
    if state is None:
        _write_state(memory)
    return report


def check_at_start(version: str) -> tuple[str, set[str]]:
    """(what to tell the user or "", the open points in it). Blocking."""
    state = _read_state()
    report = check(version, state)
    told = {str(key) for key in state.get("told") or []}
    new = (set(report.todo) | set(report.offers)) - told
    # A point that was solved is told again if it ever comes back.
    state["told"] = sorted({*report.todo, *report.offers})
    state["version"] = version
    _write_state(state)
    for line in report.fixed:
        logger.info("[setup] fixed: %s", line)
    for key, line in report.todo.items():
        logger.warning("[setup] open: %s: %s", key, line)
    return report.text(new), new


def markup(points: Any) -> Any:
    """Buttons for the open points that have one, or None."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    from pocket_desk_agent.handlers.setup import INSTALL_CALLBACK, INSTALL_LABEL

    rows = []
    if "agent_desktop" in points:
        rows.append([InlineKeyboardButton(INSTALL_LABEL, callback_data=INSTALL_CALLBACK)])
    if "gemini" in points:
        rows.append([InlineKeyboardButton("🔑 Add a Gemini key", callback_data="aim:gemini")])
    if "remote" in points:
        rows.append([InlineKeyboardButton("🖥️ Set up remote desktop", callback_data="rmt:start")])
    return InlineKeyboardMarkup(rows) if rows else None


async def check_and_tell(bot: Any, user_ids: list[int], version: str) -> None:
    """The check at the bot's start, in the background."""
    import asyncio

    text, points = await asyncio.to_thread(check_at_start, version)
    if not text:
        return
    for user_id in user_ids:
        try:
            await bot.send_message(chat_id=user_id, text=text, reply_markup=markup(points))
        except Exception as exc:
            logger.warning("[setup] could not tell user %s: %s", user_id, exc)
