"""Which AI model each provider uses, when it isn't simply the one in the config file.

``model_lookup`` finds newer models and replacements for retired ones; what it
found is kept here, in ``~/.pdagent/models.json``. The config file stays as the
user (or the setup wizard) wrote it, so turning the lookup off, or going back to
an older version of the bot, brings the configured models back.

``Config.load()`` asks :func:`effective` for every model name, so this module
must not import the config.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any, Callable, Optional

from pocket_desk_agent.app_paths import app_path
from pocket_desk_agent.constants import (
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_NVIDIA_MODEL,
    DEFAULT_NVIDIA_VISION_MODEL,
    DEFAULT_OPENAI_MODEL,
    DEFAULT_OPENROUTER_MODEL,
)
from pocket_desk_agent.json_store import atomic_write_json, quarantine_corrupt_file, read_json

logger = logging.getLogger(__name__)

# The bot's own choice for each setting.
DEFAULTS: dict[str, str] = {
    "GEMINI_MODEL": DEFAULT_GEMINI_MODEL,
    "NVIDIA_MODEL": DEFAULT_NVIDIA_MODEL,
    "NVIDIA_VISION_MODEL": DEFAULT_NVIDIA_VISION_MODEL,
    "OPENROUTER_MODEL": DEFAULT_OPENROUTER_MODEL,
    "OPENAI_MODEL": DEFAULT_OPENAI_MODEL,
    "ANTHROPIC_MODEL": DEFAULT_ANTHROPIC_MODEL,
}
# Defaults of earlier versions. The setup wizard wrote them into config files,
# so finding one there doesn't mean that the user picked it.
_EARLIER_DEFAULTS: dict[str, frozenset[str]] = {
    "GEMINI_MODEL": frozenset({"gemini-2.0-flash", "gemini-2.0-flash-001"}),
    "NVIDIA_MODEL": frozenset({"meta/llama-3.3-70b-instruct", "nvidia/nemotron-3-super-120b-a12b"}),
    "OPENAI_MODEL": frozenset({"gpt-4.1-mini"}),
    "ANTHROPIC_MODEL": frozenset({"claude-sonnet-4-5"}),
}

_lock = threading.RLock()

# A name such as gemini-2.5-flash or claude-sonnet-5-6: words, one version, and
# words again. A date, a build number, a ":free" or a preview's date doesn't
# fit, so only the plain name of a released model is ever chosen.
_NAME = re.compile(r"^(?P<before>[a-z][a-z/_-]*?)-(?P<version>\d{1,2}(?:\.\d{1,2})?(?:-\d{1,2})?)(?P<after>(?:-[a-z]+)*)$")
_SIZE = re.compile(r"-\d+b(?:-a\d+b)?$")  # nemotron's "-120b-a12b"
NOT_RELEASED = frozenset({"preview", "exp", "experimental", "beta", "alpha", "test", "latest"})


def family(name: str) -> Optional[tuple[str, tuple[int, ...]]]:
    """(the kind of model, its version), or None for a name with no clear version.

    ``gemini-2.5-flash`` and ``gemini-3.8-flash`` are the same kind;
    ``gemini-3.8-flash-lite`` and ``gemini-3.8-pro`` are others, with other
    abilities and prices.
    """
    match = _NAME.match(_SIZE.sub("", name.strip().lower()))
    if match is None or NOT_RELEASED & set(match["after"].split("-")):
        return None
    numbers = [int(part) for part in re.split(r"[.-]", match["version"])]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return f"{match['before']}-#{match['after']}", tuple(numbers)


def newer(name: str, than: str) -> bool:
    """Whether ``name`` is a later version of the same kind of model as ``than``."""
    one, other = family(name), family(than)
    return one is not None and other is not None and one[0] == other[0] and one[1] > other[1]


def read() -> dict[str, Any]:
    path = app_path("models.json")
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = read_json(path, dict)
        except ValueError:
            quarantine_corrupt_file(path)
        except OSError as exc:
            logger.warning("Could not read the saved AI model choices: %s", exc)
    return {
        key: value if isinstance(value := data.get(key), dict) else {}
        for key in ("latest", "replaced", "picked", "failed", "due")
    }


def change(edit: Callable[[dict[str, Any]], None]) -> None:
    """Read, edit and save the choices. A failed save only costs a later lookup."""
    with _lock:
        state = read()
        edit(state)
        try:
            atomic_write_json(app_path("models.json"), state)
        except OSError as exc:
            logger.warning("Could not save the AI model choices: %s", exc)


def is_picked(setting: str, configured: str, state: Optional[dict[str, Any]] = None) -> bool:
    """Whether the user chose this model, rather than the bot."""
    state = read() if state is None else state
    name = configured.strip().lower()
    if str(state["picked"].get(setting, "")).lower() == name:
        return True
    return name != DEFAULTS.get(setting, "").lower() and name not in _EARLIER_DEFAULTS.get(setting, ())


def set_picked(setting: str, name: Optional[str]) -> None:
    """Remember the user's own choice; None hands the choice back to the bot."""
    def edit(state: dict[str, Any]) -> None:
        state["picked"].pop(setting, None)
        state["replaced"].pop(setting, None)
        if name:
            state["picked"][setting] = name

    change(edit)


def effective(setting: str, configured: str, auto: bool = True, state: Optional[dict[str, Any]] = None) -> str:
    """The model to use for a setting whose config file says ``configured``."""
    state = read() if state is None else state
    default = DEFAULTS.get(setting, "")
    if auto and default and not is_picked(setting, configured, state):
        latest = str(state["latest"].get(setting) or "")
        # An update of the bot can bring a default that is newer still.
        if newer(latest, default):
            return latest
    swapped = state["replaced"].get(setting)
    if isinstance(swapped, dict) and swapped.get("old") == configured and swapped.get("new"):
        return str(swapped["new"])
    return configured
