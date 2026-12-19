"""Finish a /update after the bot has exited, then start the bot again.

On Windows a running bot keeps some installed files open: the ``pdagent.exe``
launcher it was started from, and compiled modules (``.pyd``) it has loaded.
pip cannot replace an open file and fails with ``[WinError 32]``. When that
happens the bot starts this helper as a separate process and exits; the helper
waits for the bot to be gone, installs the exact version that was checked,
retries a few times, records the outcome, and starts the bot again. The new
bot reports the outcome on Telegram (see ``update_install.pop_update_result``).

Run as: ``python -m pocket_desk_agent.update_helper --version X.Y.Z --wait-pid N``.
It is started with ``python -m`` (never through ``pdagent.exe``) so the helper
itself does not lock the launcher it may need to replace.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time

from pocket_desk_agent import update_install

logger = logging.getLogger("pocket_desk_agent.update_helper")

_WAIT_FOR_EXIT_SECS = 60
_INSTALL_ATTEMPTS = 3
_RETRY_DELAY_SECS = 5


def _wait_for_exit(pid: int, timeout_secs: float) -> bool:
    """Return True once ``pid`` has exited (or never existed)."""
    try:
        import psutil
    except ImportError:
        time.sleep(min(timeout_secs, 10))
        return True

    deadline = time.monotonic() + timeout_secs
    while time.monotonic() < deadline:
        if not psutil.pid_exists(pid):
            return True
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.5)
    return False


def run(version: str, wait_pid: int) -> int:
    if wait_pid and not _wait_for_exit(wait_pid, _WAIT_FOR_EXIT_SECS):
        logger.warning("Bot process %s still running after %ss; trying anyway", wait_pid, _WAIT_FOR_EXIT_SECS)
    # The launcher's own exit can lag the bot's by a moment.
    time.sleep(1.0)

    ok, detail = False, ""
    for attempt in range(1, _INSTALL_ATTEMPTS + 1):
        ok, detail = update_install.install_version(version)
        if ok:
            break
        logger.warning("Update attempt %d/%d failed: %s", attempt, _INSTALL_ATTEMPTS, detail)
        time.sleep(_RETRY_DELAY_SECS)

    update_install.save_update_result(ok=ok, version=version, detail=detail)
    update_install.spawn_bot_process()
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--wait-pid", type=int, default=0)
    args = parser.parse_args(argv)

    from pocket_desk_agent.app_paths import app_path

    log_path = app_path("update.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(log_path),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not update_install.is_valid_version(args.version):
        logger.error("Refusing to install invalid version string %r", args.version)
        return 2
    return run(args.version, args.wait_pid)


if __name__ == "__main__":
    sys.exit(main())
