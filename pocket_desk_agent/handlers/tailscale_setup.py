"""Set up Tailscale from Telegram, one step at a time (the ``rmt:ts`` buttons).

Tailscale is the second way into /remote: when Cloudflare's quick link is late
or fails, the bot gives a private Tailscale link as well. One page shows the
one step that is missing with a button for it, and goes on to the next by
itself. Only the install needs somebody at the PC.

Nothing is installed, signed in or turned on without a tap. The pages show the
account and the sign-in page, so all of it stays in the private chat with the
person who tapped.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from pocket_desk_agent.async_utils import spawn_background_task
from pocket_desk_agent.config import Config
from pocket_desk_agent.remote import tailscale
from pocket_desk_agent.remote.tailscale import State

logger = logging.getLogger(__name__)

PREFIX = "rmt:ts"
SETUP_LABEL = "🔒 Set up Tailscale"
_PHONE_APPS = "https://tailscale.com/download"
# A sign-in this close to its end is worth a word.
_WARN_DAYS = 14

# The one step under way and who started it. There is one Tailscale on the PC, whoever asks.
_running: Optional[asyncio.Task] = None
_running_step = ""
_running_user = 0
# A sign-in page goes on working after the step stopped waiting for it, so the
# bot looks for a while longer whether somebody signed the PC in after all.
_late_watch: Optional[asyncio.Task] = None
_LATE_WATCH_SECS = 60 * 60
_LATE_LOOK_SECS = 30
_STOP_SECS = 3
_SEND_AGAIN_SECS = 10
# Looks under way; a stop has to end them too, because one can open a link.
_looks: set[asyncio.Task] = set()

Send = Callable[..., Awaitable[None]]


def setup_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(SETUP_LABEL, callback_data=PREFIX)


def _button(label: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=f"{PREFIX}:{action}")


def expiry_note(state: State) -> str:
    """A warning when Tailscale soon wants this PC to sign in again, else ""."""
    if state.days_left is None or state.days_left > _WARN_DAYS:
        return ""
    when = "today" if state.days_left == 0 else "tomorrow" if state.days_left == 1 else f"in {state.days_left} days"
    return (
        f"This PC's Tailscale sign-in ends {when}. When it does, tap {SETUP_LABEL} to sign in again, from here. "
        "You can also turn off key expiry for the PC on Tailscale's site."
    )


def page(state: State) -> tuple[str, InlineKeyboardMarkup]:
    """What is missing, in plain words, and the button for it."""
    rows: list[list[InlineKeyboardButton]] = []
    again = _button("🔄 Check again", "show")
    step = state.step
    signed_in_as = ""
    if state.signed_in and state.account:
        signed_in_as = f"The PC is signed in to Tailscale as {state.account}."
    if step == tailscale.READY:
        lines = ["✅ Tailscale is ready."]
        if Config.REMOTE_TAILSCALE_BACKUP:
            lines.append("When Cloudflare's link is late or fails, /remote gives you a Tailscale link by itself.")
        else:
            lines.append("It isn't used as a backup right now, because you turned that off.")
        lines.append(f"The PC's address there: {state.address}")
        if signed_in_as:
            lines.append(signed_in_as)
        if not state.has_phone:
            lines.append("I don't see a phone in your Tailscale account yet. Get the app on it and use the same account.")
            rows.append([InlineKeyboardButton("📱 Get the phone app", url=_PHONE_APPS)])
        elif not state.phone_on:
            lines.append("Tailscale looks off on your phone right now. Turn it on there before you open such a link.")
        else:
            lines.append("Your phone is connected too.")
        note = expiry_note(state)
        if note:
            lines.append(note)
        if Config.REMOTE_TAILSCALE_BACKUP:
            rows.append([_button("⏸ Don't use it as a backup", "backup:off")])
        else:
            rows.append([_button("▶️ Use it as a backup", "backup:on")])
        rows.append([InlineKeyboardButton("🔒 Always use Tailscale", callback_data="rmt:mode:tailscale-private")])
        rows.append([again, _button("🚪 Sign it out", "askout")])
        return "\n\n".join(lines), InlineKeyboardMarkup(rows)

    intro = (
        "🔒 Tailscale is a second way into /remote. It connects your phone straight to this PC, so it doesn't depend "
        "on Cloudflare's links. It's free for personal use."
    )
    if step == tailscale.MISSING:
        text = (
            f"{intro}\n\nStep 1 of 4: install it on this PC. Windows asks for permission on the PC's screen, so someone "
            "has to be there and press Yes. The other steps work from your phone."
        )
        rows.append([_button("⬇️ Install it on the PC", "install")])
    elif step == tailscale.SIGNED_OUT:
        text = (
            f"{intro}\n\nStep 2 of 4: sign this PC in. I'll send you Tailscale's sign-in page. Use an account you have, "
            "or make one there."
        )
        rows.append([_button("🔑 Sign the PC in", "signin")])
    elif step == tailscale.TURNED_OFF:
        text = "Tailscale is installed on this PC, but it's turned off there."
        rows.append([_button("▶️ Turn it on", "signin")])
    elif step == tailscale.NOT_APPROVED:
        text = (
            "This PC is signed in to Tailscale, but the account wants a new device approved first. Approve it on "
            "Tailscale's site under Machines, then tap Check again."
        )
    elif step == tailscale.NO_HTTPS:
        text = (
            "Step 3 of 4: turn on secure links for your Tailscale account. Tailscale asks you to approve it on one page.\n\n"
            f"Good to know: the PC's name there, {state.address}, then goes into a public list of web certificates. "
            "Nobody can open the address without your account, but the name can be read. If it gives away something "
            "private, use a plain name first."
        )
        rows.append([_button("✅ Turn on secure links", "https")])
        if not state.address.startswith(tailscale.NEUTRAL_NAME):
            rows.append([_button(f"✏️ Call it {tailscale.NEUTRAL_NAME} first", "name")])
    elif step == tailscale.NO_DEVICE:
        text = (
            "Step 4 of 4: get the Tailscale app on your phone, sign in to the same account"
            ", and turn it on. Then tap Check again.\n\n"
            "A phone runs one VPN at a time, so another VPN goes off while Tailscale is on."
        )
        rows.append([InlineKeyboardButton("📱 Get the phone app", url=_PHONE_APPS)])
    elif step == tailscale.OTHER_USER:
        text = "Another Windows user on this PC is using Tailscale. It works for one user at a time, so they have to quit it first."
    elif step == tailscale.CONNECTING:
        text = "Tailscale is installed and signed in, but it isn't connected yet. Check the PC's internet connection, then tap Check again."
    else:
        text = (
            "Tailscale is installed on this PC, but it doesn't answer. Restart the PC, or start Tailscale there, "
            "then tap Check again."
        )
    rows.append([again])
    if signed_in_as:
        text += f"\n\n{signed_in_as}"
        rows[-1].append(_button("🚪 Sign it out", "askout"))
    return text, InlineKeyboardMarkup(rows)


async def _show(send: Send, state: State, note: str = "") -> None:
    text, markup = page(state)
    await send(f"{note}\n\n{text}" if note else text, markup)


async def _next(send: Send, state: State, user_id: int, bot: Any, note: str = "") -> None:
    """Show the next step. When that was the last one, a session that waits for Cloudflare gets its link now."""
    await _show(send, state, note)
    if state.usable and Config.REMOTE_TAILSCALE_BACKUP:
        from pocket_desk_agent.handlers import remote

        await remote.use_backup_now(user_id, bot)


# ── The steps ───────────────────────────────────────────────────────────
async def _install(send: Send, user_id: int, bot: Any) -> None:
    await send("⬇️ Installing Tailscale on the PC. Someone has to press Yes on the PC's screen when Windows asks. "
               "I'll write here when it's done.")
    problem = await asyncio.to_thread(tailscale.install)
    if problem:
        await send(f"❌ Tailscale isn't installed yet.\n\n{problem}",
                   InlineKeyboardMarkup([[_button("⬇️ Try again", "install"), _button("🔄 Check again", "show")]]))
        return
    await _next(send, await asyncio.to_thread(tailscale.look), user_id, bot, "✅ Tailscale is installed.")


async def _sign_in(send: Send, user_id: int, bot: Any) -> None:
    asked = False

    async def on_link(link: str) -> None:
        nonlocal asked
        if "/admin" in link:
            await send("Your Tailscale account wants this PC approved first. Open this page and approve it:",
                       InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Approve the PC", url=link)]]))
            return
        asked = True
        # First, because a message can arrive although Telegram's answer to it got lost.
        _watch_late_sign_in(send)
        await send(
            "🔑 Open this page and sign in. I wait 10 minutes for it.\n\n"
            "Open it only yourself and never pass it on: whoever signs in there gets this PC in their account. "
            "The page can go on working for days.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Sign the PC in", url=link)]]),
        )

    await send("One moment, asking Tailscale…")
    state = await tailscale.sign_in(on_link)
    if not state.signed_in:
        await _show(send, state, "The PC isn't signed in yet. If you still want to, start this step again." if asked else "")
        return
    if asked:
        await _say_account(send, state)
        _stop_late_watch()
    await _next(send, state, user_id, bot, "" if asked else "✅ Tailscale is on.")


async def _say_account(send: Send, state: State) -> None:
    """After a sign-in: whose account the PC is in now, and the way out."""
    for tries_left in (4, 3, 2, 1, 0):
        try:
            await send(
                f"✅ This PC is now in the Tailscale account {state.account or '(no name shown)'}.\n\n"
                "If that isn't your account, sign it out right away.",
                InlineKeyboardMarkup([[_button("Not mine, sign it out", "signout")]]),
            )
            return
        except Exception as exc:
            # This one matters, so a short network fault mustn't lose it.
            logger.warning("[tailscale] could not say who is signed in: %s", type(exc).__name__)
            if not tries_left:
                raise
        await asyncio.sleep(_SEND_AGAIN_SECS)


def _watch_late_sign_in(send: Send) -> None:
    global _late_watch
    _stop_late_watch()
    _late_watch = spawn_background_task(_look_for_late_sign_in(send))


def _stop_late_watch() -> None:
    global _late_watch
    if _late_watch is not None:
        _late_watch.cancel()
    _late_watch = None


async def _look_for_late_sign_in(send: Send) -> None:
    """Somebody used the sign-in page after its step ended: say in whose account the PC is now."""
    end = time.monotonic() + _LATE_WATCH_SECS
    while time.monotonic() < end:
        await asyncio.sleep(_LATE_LOOK_SECS)
        if _running_step == "signin":
            end = time.monotonic() + _LATE_WATCH_SECS
            continue  # that step tells it itself
        state = await asyncio.to_thread(tailscale.look, False)
        if not state.signed_in or _running_step == "signin":
            continue
        try:
            await _say_account(send, state)
            await _show(send, state)
            return
        except Exception as exc:
            logger.warning("[tailscale] the late sign-in wasn't told yet: %s", type(exc).__name__)


async def shutdown() -> None:
    """The bot stops: end the step under way, so its Tailscale program doesn't stay behind."""
    _stop_late_watch()
    open_steps = [task for task in (_running, *_looks) if task is not None and not task.done()]
    for task in open_steps:
        task.cancel()
    if open_steps:
        await asyncio.wait(open_steps, timeout=_STOP_SECS)


async def _https(send: Send, user_id: int, bot: Any) -> None:
    async def on_link(link: str) -> None:
        await send("Open this page and approve secure links. I'll go on by myself afterwards:",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Approve on Tailscale", url=link)]]))

    await send("One moment, asking Tailscale…")
    state = await tailscale.turn_on_https(on_link)
    note = ("Secure links aren't on yet. If the page ran out, start this step again."
            if state.step == tailscale.NO_HTTPS else "✅ Secure links are on.")
    await _next(send, state, user_id, bot, note if state.step in (
        tailscale.NO_HTTPS, tailscale.NO_DEVICE, tailscale.READY) else "")


async def _rename(send: Send) -> None:
    ok = await asyncio.to_thread(tailscale.rename, tailscale.NEUTRAL_NAME)
    state = await tailscale._settled(lambda s: s.address.startswith(tailscale.NEUTRAL_NAME)) if ok else (
        await asyncio.to_thread(tailscale.look))
    done = state.address.startswith(tailscale.NEUTRAL_NAME)
    await _show(send, state, "✅ The PC has a plain name in Tailscale now." if done else
                "Tailscale didn't change the name. You can change it on Tailscale's site under Machines.")


async def _ask_sign_out(send: Send) -> None:
    await send(
        "Sign this PC out of Tailscale? Its Tailscale links stop working, until you sign it in again from here.",
        InlineKeyboardMarkup([[_button("Yes, sign it out", "signout"), _button("Keep it", "show")]]),
    )


async def _sign_out(send: Send) -> None:
    ok = await asyncio.to_thread(tailscale.sign_out)
    if ok:
        await _show(send, await asyncio.to_thread(tailscale.look), "✅ Signed out. The PC isn't in that account any more.")
    else:
        await send("❌ I couldn't sign the PC out. Do it on the PC: Tailscale's icon near the clock, then Log out.")


async def _guard(step: str, work: Callable[[], Awaitable[None]], send: Send) -> None:
    global _running, _running_step, _running_user
    try:
        await work()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Never the text of the error: it can hold the sign-in page.
        logger.warning("[tailscale] step %s failed: %s", step, type(exc).__name__)
        await send("❌ That step didn't work. Tap Check again to see where it stands.",
                   InlineKeyboardMarkup([[_button("🔄 Check again", "show")]]))
    finally:
        if _running is asyncio.current_task():
            _running, _running_step, _running_user = None, "", 0


async def _set_backup(send: Send, on: bool) -> None:
    from pocket_desk_agent.handlers import remote

    await asyncio.to_thread(remote._save_remote_setting, "tailscale_backup", "REMOTE_TAILSCALE_BACKUP",
                            "true" if on else "false")
    await _show(send, await asyncio.to_thread(tailscale.look))


async def _look_again(send: Send, user_id: int, bot: Any) -> None:
    await _next(send, await asyncio.to_thread(tailscale.look), user_id, bot)


async def handle(action: str, *, user_id: int, chat_id: int, private: bool, bot: Any) -> None:
    """One tap on a ``rmt:ts`` button."""
    global _running, _running_step, _running_user

    async def send(text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, disable_web_page_preview=True)

    if not private:
        await send("Tailscale's pages show your account, so open them in our private chat: /remote setup there.")
        return

    # These wait for Tailscale only, and don't touch a step under way.
    looks: dict[str, Callable[[], Awaitable[None]]] = {
        "backup:on": lambda: _set_backup(send, True),
        "backup:off": lambda: _set_backup(send, False),
        "askout": lambda: _ask_sign_out(send),
    }
    steps: dict[str, Callable[[], Awaitable[None]]] = {
        "install": lambda: _install(send, user_id, bot),
        "signin": lambda: _sign_in(send, user_id, bot),
        "https": lambda: _https(send, user_id, bot),
        "name": lambda: _rename(send),
        "signout": lambda: _sign_out(send),
    }
    if action not in steps:
        work = looks.get(action, lambda: _look_again(send, user_id, bot))
        task = spawn_background_task(_guard(action, work, send))
        _looks.add(task)
        task.add_done_callback(_looks.discard)
        return
    if _running is not None and not _running.done():
        if _running_step == "install":
            await send("I'm still installing Tailscale. Look at the PC's screen: Windows waits for a Yes there.")
            return
        if _running_user != user_id and action != "signout":  # that one is for "not my account"
            await send("Someone else is setting up Tailscale on this PC right now. Try again in a few minutes.")
            return
        # A page that wasn't opened in time, or another step now: start over.
        _running.cancel()
        await asyncio.gather(_running, return_exceptions=True)
    _running_step, _running_user = action, user_id
    # The step waits for the user, and the bot must go on answering meanwhile.
    _running = spawn_background_task(_guard(action, steps[action], send))
