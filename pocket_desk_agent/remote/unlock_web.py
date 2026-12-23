"""The viewer's routes for a locked PC: its lock screen and the box for the PIN.

Who gets through, besides having the session's cookie:

* Only the private Tailscale link. Cloudflare's links and Tailscale Funnel are
  decrypted on somebody else's computers or open to everyone, and a PIN must not
  pass there. So the session has to run over ``tailscale serve`` with no second
  link still open, and the request has to come from Tailscale on this PC.
* Only the PC's own Tailscale account. Tailscale names the visitor's account in a
  header that it sets itself and removes from what a visitor sends.

The PIN is a request body of digits. It goes to the helper and nowhere else.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from typing import Any
from urllib.parse import urlsplit

from pocket_desk_agent.remote import unlock
from pocket_desk_agent.remote.session import RemoteSession

logger = logging.getLogger(__name__)

_NO_STORE = {"Cache-Control": "no-store"}
_ACCOUNT_CACHE_SECS = 60.0
# (when, account): asking Tailscale starts a program, so not for every picture.
_account: tuple[float, str] = (0.0, "")

LINK_TEXT = (
    "The PC is locked. You can enter its PIN here over your private Tailscale link only: choose Tailscale private in "
    "/remote setup, then send /remote again."
)
ACCOUNT_TEXT = "The PC is locked. Its PIN can be entered only from the Tailscale account that the PC itself is in."
_TEXTS = {
    unlock.DONE: "Unlocked.",
    unlock.STILL_LOCKED: "That didn't unlock the PC.",
    unlock.NOT_LOCKED: "The PC isn't locked any more.",
    unlock.NO_TRIES_LEFT: (
        "Two tries didn't work, so I stopped, because Windows locks the PIN after more. Unlock the PC once at the PC "
        "itself, then it works from here again."
    ),
    unlock.OTHER_USER: "Another Windows user is at the PC's screen, so the PIN can't be entered from here.",
    unlock.TURNED_OFF: "Unlocking from the phone is turned off on this PC.",
    unlock.NO_ACCESS: "Windows didn't let me reach the lock screen just now, and no PIN was typed. Try again in a moment.",
    unlock.BAD_REQUEST: "Enter the PIN's digits, at least 4. A PIN with letters can't be entered from here.",
}


async def _pc_account() -> str:
    global _account
    if time.monotonic() - _account[0] > _ACCOUNT_CACHE_SECS or not _account[1]:
        from pocket_desk_agent.remote import tailscale

        state = await asyncio.to_thread(tailscale.look, False)
        _account = (time.monotonic(), state.account.strip().lower() if state.signed_in else "")
    return _account[1]


def _from_this_pc(request: Any) -> bool:
    """Tailscale's own program hands requests over from inside the PC."""
    peer = request.transport.get_extra_info("peername") if request.transport else None
    try:
        return peer is not None and ipaddress.ip_address(str(peer[0]).split("%")[0]).is_loopback
    except ValueError:
        return False


def _is_private(session: RemoteSession, request: Any) -> bool:
    """This request came through ``tailscale serve``, and no other link leads here."""
    from pocket_desk_agent.remote.web_server import _public_host

    if session.link_mode != "tailscale-private" or session.spare_proc is not None or not _from_this_pc(request):
        return False
    headers = request.headers
    if "Tailscale-Funnel-Request" in headers or "Cf-Connecting-IP" in headers or "Cf-Ray" in headers:
        return False
    address = (urlsplit(session.base_url).netloc or "").lower()
    return bool(address) and _public_host(request) == address


async def _refusal(session: RemoteSession, request: Any) -> str:
    """Why this visitor may not enter the PIN, in plain words, or ""."""
    if not _is_private(session, request):
        return LINK_TEXT
    visitor = [value.strip().lower() for value in request.headers.getall("Tailscale-User-Login", [])]
    account = await _pc_account()
    if not account or visitor != [account]:
        return ACCOUNT_TEXT
    return ""


def _screen(session: RemoteSession) -> unlock.LockScreen:
    if session.lock_screen is None:
        session.lock_screen = screen = unlock.LockScreen()
        session.on_teardown.append(lambda: asyncio.to_thread(screen.close))
    return session.lock_screen


async def _enter(request: Any, write: bool) -> tuple[RemoteSession, Any]:
    """(session, an answer that refuses or None)."""
    from aiohttp import web  # type: ignore

    from pocket_desk_agent.remote.web_server import _authorize_http

    session: RemoteSession = request.app["session"]
    if _authorize_http(session, request, write=write):
        return session, web.json_response({"ok": False}, status=401, headers=_NO_STORE)
    if not await asyncio.to_thread(_ready_here):
        return session, web.json_response({"ok": False, "show": False}, headers=_NO_STORE)
    refusal = await _refusal(session, request)
    if refusal:
        return session, web.json_response({"ok": False, "show": False, "message": refusal}, headers=_NO_STORE)
    return session, None


def _ready_here() -> bool:
    return unlock.is_locked() and unlock.installed()


def _helper_failed(exc: unlock.HelperError) -> Any:
    from aiohttp import web  # type: ignore

    logger.warning("[unlock] %s", exc)
    return web.json_response({"ok": False, "show": False, "message": str(exc)}, headers=_NO_STORE)


async def handle_state(request: Any) -> Any:
    """Can the PIN be entered here now? ``message`` says why not, when there is something to say."""
    from aiohttp import web  # type: ignore

    session, refused = await _enter(request, write=False)
    if refused is not None:
        return refused
    try:
        status = await asyncio.to_thread(_screen(session).status)
    except unlock.HelperError as exc:
        return _helper_failed(exc)
    if status.ready:
        return web.json_response({"ok": True, "show": True, "left": status.tries_left}, headers=_NO_STORE)
    reason = status.answer if status.answer != unlock.DONE else unlock.NO_TRIES_LEFT
    return web.json_response({"ok": False, "show": False, "message": _TEXTS.get(reason, "")}, headers=_NO_STORE)


async def handle_picture(request: Any) -> Any:
    from aiohttp import web  # type: ignore

    session, refused = await _enter(request, write=False)
    if refused is not None:
        return refused
    try:
        answer, jpeg = await asyncio.to_thread(_screen(session).picture, session.max_width, session.quality)
    except unlock.HelperError as exc:
        return _helper_failed(exc)
    if answer != unlock.DONE:
        return web.json_response({"ok": False, "show": False, "message": _TEXTS.get(answer, "")}, headers=_NO_STORE)
    session.touch()  # somebody is looking
    return web.Response(body=jpeg, content_type="image/jpeg", headers=_NO_STORE)


async def handle_wake(request: Any) -> Any:
    from aiohttp import web  # type: ignore

    session, refused = await _enter(request, write=True)
    if refused is not None:
        return refused
    try:
        answer = await asyncio.to_thread(_screen(session).wake)
    except unlock.HelperError as exc:
        return _helper_failed(exc)
    session.touch()
    return web.json_response(
        {"ok": answer == unlock.DONE, "message": "" if answer == unlock.DONE else _TEXTS.get(answer, "")}, headers=_NO_STORE)


async def _read_pin(request: Any) -> bytearray:
    pin = bytearray()
    while len(pin) <= unlock.MAX_PIN:
        block = await request.content.read(unlock.MAX_PIN + 1 - len(pin))
        if not block:
            break
        pin.extend(block)
    return pin


async def handle_pin(request: Any) -> Any:
    from aiohttp import web  # type: ignore

    session, refused = await _enter(request, write=True)
    if refused is not None:
        return refused
    pin = await _read_pin(request)
    try:
        answer, left = await asyncio.to_thread(_screen(session).enter, pin)
    except unlock.HelperError as exc:
        _tell(session, "⚠️ Someone entered a PIN for this PC in the remote viewer, and the unlock helper failed.")
        return _helper_failed(exc)
    finally:
        unlock.wipe(pin)
    session.touch()
    message = _TEXTS.get(answer, "")
    if answer == unlock.STILL_LOCKED:
        message += " " + ("You have one more try." if left == 1 else _TEXTS[unlock.NO_TRIES_LEFT])
    logger.info("[unlock] a PIN was entered: answer %d, %s tries left", answer, left)
    if answer == unlock.DONE:
        session.keyframe_requests += 1
        _tell(session, "🔓 The PC was unlocked from the remote viewer. If that wasn't you, send /remote stop and lock it.")
    elif answer == unlock.STILL_LOCKED:
        _tell(session, f"⚠️ A PIN entered in the remote viewer didn't unlock the PC. {left or 0} of 2 tries left.")
    return web.json_response({"ok": answer == unlock.DONE, "left": left, "message": message}, headers=_NO_STORE)


def _tell(session: RemoteSession, text: str) -> None:
    """Every try is told in the chat, so none goes unnoticed. Doesn't hold up the viewer."""
    if session.bot is None or not session.chat_id:
        return
    from pocket_desk_agent.async_utils import spawn_background_task

    async def send(bot: Any, chat_id: int) -> None:
        try:
            await bot.send_message(chat_id=chat_id, text=text)
        except Exception as exc:
            logger.warning("[unlock] could not tell about a PIN try: %s", type(exc).__name__)

    spawn_background_task(send(session.bot, session.chat_id))

