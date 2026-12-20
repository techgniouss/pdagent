"""Fail a pull request that changes the bot but not CHANGELOG.md.

Every change a user can notice gets a line in CHANGELOG.md under the next
version, in plain, high-level user words (see AGENTS.md). A change nobody
can notice (tests, refactors, CI, comments) can skip it: add the
``no-changelog`` label to the PR, or put ``[no changelog]`` in its title.

Used by .github/workflows/changelog.yml:
    python scripts/check_changelog.py <base-ref>
It reads the PR's labels and title from PR_LABELS (JSON list) and PR_TITLE.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Iterable

SKIP_LABEL = "no-changelog"
SKIP_MARKER = "[no changelog]"


def needs_entry(changed: Iterable[str], labels: Iterable[str] = (), title: str = "") -> tuple[bool, str]:
    """(failed, message) for a PR with these changed files, labels and title."""
    files = [f.replace("\\", "/") for f in changed if f.strip()]
    code = [f for f in files if f.startswith("pocket_desk_agent/") and not f.endswith(".md")]
    if not code:
        return False, "No bot code changed; no changelog entry needed."
    if "CHANGELOG.md" in files:
        return False, "CHANGELOG.md is updated."
    if SKIP_LABEL in set(labels) or SKIP_MARKER in (title or "").lower():
        return False, "Skipped: the PR is marked as having no change users can notice."
    return True, (
        "This PR changes the bot but not CHANGELOG.md.\n"
        "Add a line under the next version in plain, high-level user words "
        "(what users get, not how it works), for example:\n"
        "  - Remote desktop: show only the app in front.\n"
        f"If users can't notice the change, add the '{SKIP_LABEL}' label "
        f"or put '{SKIP_MARKER}' in the PR title."
    )


def main(argv: list[str]) -> int:
    base = argv[1] if len(argv) > 1 else "origin/main"
    diff = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"], capture_output=True, text=True, check=True
    )
    try:
        labels = json.loads(os.environ.get("PR_LABELS") or "[]")
    except ValueError:
        labels = []
    failed, message = needs_entry(diff.stdout.splitlines(), labels, os.environ.get("PR_TITLE", ""))
    print(message)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
