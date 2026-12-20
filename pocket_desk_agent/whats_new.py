"""What's new: short highlights from CHANGELOG.md for update messages.

* When an update is available, the bot shows the first few lines of that
  version's changelog section, read from the release's own CHANGELOG.md on
  GitHub (the installed copy doesn't know about a newer version yet).
* After an update, the bot says "You're now on vX" with the highlights from
  the CHANGELOG.md packaged with the new version (it is copied into the wheel,
  see pyproject.toml), so no network is needed.

The changelog is written in plain user words (see AGENTS.md), so its lines
can go to the user as they are, minus Markdown marks.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

CHANGELOG_URL = "https://raw.githubusercontent.com/techgniouss/pdagent/{ref}/CHANGELOG.md"
_LAST_VERSION_FILE = "last_version.txt"
_HEADING = re.compile(r"^##\s*\[([^\]]+)\]")


def section_lines(text: str, version: str) -> list[str]:
    """The bullet lines under ``## [version]``, without their leading "- "."""
    lines: list[str] = []
    inside = False
    for raw in (text or "").splitlines():
        heading = _HEADING.match(raw.strip())
        if heading:
            if inside:
                break
            inside = heading.group(1).strip().lstrip("v") == version.strip().lstrip("v")
            continue
        if inside and raw.lstrip().startswith("- ") and not raw.startswith("  "):
            lines.append(raw.strip()[2:].strip())
    return lines


def plain(line: str) -> str:
    """A changelog line as plain text: no backticks, bold marks or link syntax."""
    line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)
    return line.replace("`", "").replace("**", "").replace("__", "").strip()


def local_changelog() -> str:
    """CHANGELOG.md shipped in the package, or the one in a source checkout."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "CHANGELOG.md", here.parent / "CHANGELOG.md"):
        try:
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8")
        except OSError:
            continue
    return ""


def highlights(version: str, limit: int = 4, text: Optional[str] = None) -> list[str]:
    lines = section_lines(local_changelog() if text is None else text, version)
    return [plain(line) for line in lines[:limit]]


def fetch_highlights(version: str, limit: int = 4, timeout: float = 10.0) -> list[str]:
    """Highlights of a newer release, from its CHANGELOG.md on GitHub. [] on any failure."""
    import requests

    for ref in (f"v{version.lstrip('v')}", "main"):
        try:
            response = requests.get(CHANGELOG_URL.format(ref=ref), timeout=timeout)
            if response.status_code != 200:
                continue
            found = highlights(version, limit, text=response.text)
            if found:
                return found
        except Exception as exc:
            logger.debug("[whats_new] could not read the changelog for %s: %s", ref, exc)
    return []


def bullet_text(lines: list[str]) -> str:
    return "\n".join(f"• {line}" for line in lines)


def _parse(version: str) -> tuple:
    parts = []
    for piece in re.split(r"[.+-]", version.strip().lstrip("v")):
        parts.append(int(piece) if piece.isdigit() else 0)
    return tuple(parts)


def just_updated_message(current: str, store: Optional[Path] = None, updated: bool = False) -> Optional[str]:
    """"You're now on vX" with its highlights, once, right after an update.

    The version that last ran is kept in the app folder. The first run ever
    only records it, so a new install gets no "what's new" message, unless
    ``updated`` says this start follows an update (the first update to a
    version with this feature has no record of the version before).
    """
    from pocket_desk_agent.app_paths import app_path

    path = store or app_path(_LAST_VERSION_FILE)
    previous = ""
    try:
        if path.is_file():
            previous = path.read_text(encoding="utf-8").strip()
    except OSError:
        previous = ""
    if not previous and updated:
        previous = "0"
    if previous != current:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(current, encoding="utf-8")
        except OSError as exc:
            logger.debug("[whats_new] could not save the version: %s", exc)
    if not previous or previous == current or _parse(current) <= _parse(previous):
        return None
    lines = highlights(current)
    text = f"🎉 You're now on v{current}."
    if lines:
        text += " What's new:\n" + bullet_text(lines)
    return text
