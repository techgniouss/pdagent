"""Try the real helper with the bot's own code, on a computer that is there for tests.

It gives the Windows account that runs it a password of digits, which stands in
for a PIN, then installs the helper, locks the PC, looks, types wrong and right
ones, and removes everything. Never run it on a PC that somebody uses: it
changes the password. GitHub's test computers are thrown away afterwards.

    python helper/tests_on_windows/try_helper.py <pdagent-unlock.exe> <folder for pictures>
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pocket_desk_agent.remote import unlock  # noqa: E402

SECRET = "4815162342"


def check(what: str, good: bool, found: object = "") -> None:
    print(("ok    " if good else "FAILED") + f" {what} {found}", flush=True)
    if not good:
        raise SystemExit(1)


def lock() -> None:
    assert ctypes.windll.user32.LockWorkStation()
    end = time.monotonic() + 20
    while not unlock.is_locked() and time.monotonic() < end:
        time.sleep(0.2)
    check("the PC is locked", unlock.is_locked())
    time.sleep(2)


def main() -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("This changes the Windows password, so it runs on GitHub's test computers only.")
    program, pictures = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
    pictures.mkdir(exist_ok=True)
    check("nothing is installed at first", not unlock.installed() and not unlock.offered())
    try:
        unlock.LockScreen().status()
        check("no helper, no answer", False)
    except unlock.HelperMissing:
        pass
    subprocess.run(["net", "user", os.environ["USERNAME"], SECRET], check=True, stdout=subprocess.DEVNULL)

    check("a wrong person isn't taken", subprocess.run([program, "service"], timeout=30).returncode != 0)
    subprocess.run([program, "install", unlock._own_sid()], check=True, timeout=60)
    check("installed", unlock.installed())
    screen = unlock.LockScreen()

    status = screen.status()
    check("does nothing while the PC is unlocked", status.answer == unlock.NOT_LOCKED and not status.locked, status)
    check("no picture then", screen.picture(1280, 60)[0] == unlock.NOT_LOCKED)
    check("no PIN then", screen.enter(bytearray(SECRET.encode())) == (unlock.NOT_LOCKED, None))

    lock()
    status = screen.status()
    check("ready when it's locked", status.ready and status.tries_left == 2, status)
    check("wakes the screen", screen.wake() == unlock.DONE)
    time.sleep(1)
    answer, jpeg = screen.picture(800, 60)
    (pictures / "1-ready.jpg").write_bytes(jpeg)
    check("sees the lock screen", answer == unlock.DONE and len(jpeg) > 5000, len(jpeg))
    answer = screen.enter(bytearray(b"9999"))
    (pictures / "2-wrong.jpg").write_bytes(screen.picture(800, 60)[1])
    check("a wrong one is counted", answer == (unlock.STILL_LOCKED, 1), answer)
    started = time.monotonic()
    answer = screen.enter(bytearray(SECRET.encode()))
    check("the right one unlocks", answer == (unlock.DONE, 2) and not unlock.is_locked(), (answer, time.monotonic() - started))

    lock()
    check("the count starts anew", screen.status().tries_left == 2)
    check("first wrong one", screen.enter(bytearray(b"1111")) == (unlock.STILL_LOCKED, 1))
    screen.close()  # another connection, the same count
    screen = unlock.LockScreen()
    check("second wrong one", screen.enter(bytearray(b"2222")) == (unlock.STILL_LOCKED, 0))
    answer = screen.enter(bytearray(SECRET.encode()))
    check("then not even the right one", answer[0] == unlock.NO_TRIES_LEFT and unlock.is_locked(), answer)
    subprocess.run(["sc", "stop", unlock.SERVICE], check=True, stdout=subprocess.DEVNULL)
    time.sleep(2)
    check("it stopped", unlock._Service().look().state == 1)
    check("still none after a restart of the service", screen.status().tries_left == 0)

    check("turned off", screen.turn_off() and screen.status().answer == unlock.TURNED_OFF)
    subprocess.run([program, "install", unlock._own_sid()], check=True, timeout=60)
    status = screen.status()
    check("on again, and still used up", status.locked and status.tries_left == 0, status)
    screen.close()
    installed = Path(os.environ["ProgramFiles"]) / "Pocket Desk Agent Helper"
    print(subprocess.run(["icacls", str(installed)], capture_output=True, text=True).stdout)
    print(subprocess.run(["sc", "sdshow", unlock.SERVICE], capture_output=True, text=True).stdout)
    subprocess.run([installed / "pdagent-unlock.exe", "uninstall"], check=True, timeout=60)
    check("gone", not unlock.installed() and not list(installed.glob("*.exe")), list(installed.glob("*")))


main()
