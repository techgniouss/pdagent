"""RemoteSession state container.

Holds the per-user live remote-desktop session: token, bound port, tunnel
URL, child process handles, WebSocket connections, and a best-effort
browser fingerprint (User-Agent + hashed IP).

Access control rests on two secrets: ``link_token`` goes in the URL sent to
Telegram and works for ONE browser load, which swaps it for the ``pdremote``
cookie holding ``token`` (never put in a URL) — NOT on the fingerprint. ``bound_fingerprint`` is observational
only: web_server re-binds it on mismatch (mobile networks shift IP/UA
between requests), so it cannot, by itself, keep a second browser out.
Treat the token as the secret.

Keeping this in its own module (rather than ``handlers/_shared.py``)
makes the remote feature self-contained — no existing singleton changes.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

ACTIVE_SESSIONS: dict[int, "RemoteSession"] = {}
_WS_CLOSE_SECS = 1.0


@dataclass
class RemoteSession:
    user_id: int
    chat_id: int
    token: str
    port: int
    tunnel_url: str = ""
    started_at: float = field(default_factory=time.time)
    last_input_at: float = field(default_factory=time.time)

    fps: int = 10
    quality: int = 60
    max_width: int = 1280
    # Quality the user picked; ``quality`` may drop below it while the link
    # is congested (adaptive quality) and climbs back when it clears.
    target_quality: int = 0
    # Which monitor to stream (mss numbering: 1 = primary) and its rectangle
    # in virtual-screen pixels (left, top, width, height), set by capture.
    monitor_index: int = 1
    monitor_rect: Optional[tuple[int, int, int, int]] = None
    monitor_count: int = 1
    # Latest capture timings for the viewer's status line.
    stats: dict[str, float] = field(default_factory=dict)
    # Window view: stream only the app in front instead of the whole monitor.
    # ``capture_rect`` is what the last frame showed (a window or the monitor),
    # in virtual-screen pixels; input maps into it.
    window_mode: bool = False
    capture_rect: Optional[tuple[int, int, int, int]] = None
    capture_title: str = ""
    # Bumped when a viewer asks for a whole picture (it fell behind).
    keyframe_requests: int = 0
    # Why the viewer has no useful picture right now, in plain words ("" when
    # it does). The viewer shows it instead of staying black.
    picture_problem: str = ""
    # Not a secret: /healthz returns it, so the bot can tell that a link
    # reaches this viewer and not some other server.
    probe_id: str = field(default_factory=lambda: secrets.token_hex(8))

    server_runner: Any = None
    server_site: Any = None
    tunnel_proc: Any = None
    watchdog_task: Optional[asyncio.Task] = None
    capture_task_refs: set[asyncio.Task] = field(default_factory=set)

    bound_fingerprint: Optional[tuple[str, str]] = None
    active_ws: set[Any] = field(default_factory=set)

    torn_down: bool = False
    # The Telegram bot, so the viewer can send a file to the chat and the
    # chat's Remote button can be put back when the session ends.
    bot: Any = None
    # Run (awaited if a coroutine) once on teardown, e.g. to remove the
    # Remote button by the chat box.
    on_teardown: list[Any] = field(default_factory=list)
    # Telegram Mini App sign-ins already used, so one can't be replayed.
    used_init_data: set[str] = field(default_factory=set)
    # One-time download links for Telegram's own downloader, which can't send
    # the viewer's cookie: {key: (file path, expiry time)}.
    download_keys: dict[str, tuple[str, float]] = field(default_factory=dict)

    # One-time codes for links sent to Telegram (the browser link and the
    # in-Telegram Mini App button each get their own); each is consumed on its
    # first real load. ``link_token`` is the most recently issued one.
    link_token: str = ""
    unused_link_tokens: list[str] = field(default_factory=list)
    # Public tunnel address without any token. Empty until the link was seen
    # to work: no link is handed out before that.
    base_url: str = ""
    # The address Cloudflare gave but hasn't put online yet, and since when
    # the bot waits for it. ``link_mode`` is the kind of link (tunnel_mode).
    waiting_url: str = ""
    waiting_since: float = 0.0
    link_mode: str = ""
    link_task: Optional[asyncio.Task] = None
    # A second way in while nobody has opened the viewer yet: Cloudflare's link
    # that is still late (``spare_ready`` False), or the Tailscale link once
    # Cloudflare's works too. The first one that is opened stays.
    spare_proc: Any = None
    spare_url: str = ""
    spare_mode: str = ""
    spare_ready: bool = False
    # Why the second way in didn't work, for the messages about the link.
    backup_note: str = ""
    menu_button_shown: bool = False
    # The locked PC's screen through the unlock helper (unlock_web.py), once it was needed.
    lock_screen: Any = None
    # Called with the host name of the address when the viewer is opened.
    on_entry: Optional[Callable[[str], None]] = None

    def __post_init__(self) -> None:
        if not self.link_token:
            self.new_link_token()
        if not self.target_quality:
            self.target_quality = self.quality

    def new_link_token(self) -> str:
        """Issue a fresh one-time link code (e.g. when /remote is asked again)."""
        self.link_token = secrets.token_urlsafe(32)
        self.unused_link_tokens.append(self.link_token)
        # Keep only the few most recent unused codes.
        del self.unused_link_tokens[:-12]
        return self.link_token

    def consume_link_token(self, candidate: str) -> bool:
        """True (and the code is used up) when ``candidate`` is an unused link code."""
        import hmac

        for token in list(self.unused_link_tokens):
            if candidate and hmac.compare_digest(candidate.encode(), token.encode()):
                self.unused_link_tokens.remove(token)
                return True
        return False

    def is_unused_link_token(self, candidate: str) -> bool:
        import hmac

        return bool(candidate) and any(
            hmac.compare_digest(candidate.encode(), token.encode()) for token in self.unused_link_tokens
        )

    def age_seconds(self) -> float:
        return time.time() - self.started_at

    @classmethod
    def create(
        cls,
        user_id: int,
        chat_id: int,
        port: int,
        fps: int,
        quality: int,
        max_width: int,
    ) -> "RemoteSession":
        session = cls(
            user_id=user_id,
            chat_id=chat_id,
            token=secrets.token_urlsafe(32),
            port=port,
            fps=fps,
            quality=quality,
            max_width=max_width,
        )
        ACTIVE_SESSIONS[user_id] = session
        return session

    def touch(self) -> None:
        self.last_input_at = time.time()

    @property
    def waiting(self) -> bool:
        """True while the link's address isn't online, so nobody can open it yet."""
        return bool(self.waiting_url)

    def opened(self, base_url: str) -> None:
        """The link works: its time limits count from now, not from the wait."""
        self.waiting_url = ""
        self.base_url = base_url
        self.restart_limits()

    def restart_limits(self) -> None:
        """The idle and total time limits count from now."""
        self.started_at = self.last_input_at = time.time()

    @property
    def waits_for_spare(self) -> bool:
        """One link was handed out, but Cloudflare's may still follow, so it's too early to give up on the user."""
        return self.spare_proc is not None and not self.spare_ready

    def set_spare(self, proc: Any, url: str, mode: str, ready: bool) -> None:
        self.spare_proc, self.spare_url, self.spare_mode, self.spare_ready = proc, url, mode, ready

    def swap_ways_in(self) -> None:
        """The spare link becomes the one the buttons give out, and the other way round."""
        proc, url, mode = self.tunnel_proc, self.base_url, self.link_mode
        self.tunnel_proc, self.base_url, self.link_mode = self.spare_proc, self.spare_url, self.spare_mode
        self.set_spare(proc, url, mode, True)

    def take_spare(self) -> Any:
        """Forget the second way in and return its program, for the caller to stop."""
        proc = self.spare_proc
        if self.waits_for_spare:
            self.restart_limits()  # none ran while it was awaited
        self.set_spare(None, "", "", False)
        return proc

    def entered(self, host: str) -> None:
        """The viewer was opened at ``host``."""
        self.touch()
        if self.on_entry is not None:
            self.on_entry(host)

    def idle_seconds(self) -> float:
        return time.time() - self.last_input_at

    def update_config(
        self,
        *,
        fps: Optional[int] = None,
        quality: Optional[int] = None,
        max_width: Optional[int] = None,
        monitor: Optional[int] = None,
        window: Optional[bool] = None,
    ) -> None:
        if fps is not None:
            self.fps = max(2, min(30, int(fps)))
        if quality is not None:
            self.target_quality = max(30, min(85, int(quality)))
            self.quality = self.target_quality
        if max_width is not None:
            self.max_width = max(640, min(1920, int(max_width)))
        if monitor is not None:
            self.monitor_index = max(1, min(max(1, self.monitor_count), int(monitor)))
            self.window_mode = False
        if window is not None:
            self.window_mode = bool(window)

    def input_rect(self) -> Optional[tuple[int, int, int, int]]:
        """What the viewer is showing, in host pixels: a window or the monitor."""
        return self.capture_rect or self.monitor_rect

    def adapt_quality(self, congested: bool) -> None:
        """Lower JPEG quality quickly while frames back up; recover slowly."""
        floor = min(35, self.target_quality)
        if congested:
            self.quality = max(floor, self.quality - 10)
        elif self.quality < self.target_quality:
            self.quality = min(self.target_quality, self.quality + 5)


def get_for_user(user_id: int) -> Optional[RemoteSession]:
    session = ACTIVE_SESSIONS.get(user_id)
    if session and session.torn_down:
        ACTIVE_SESSIONS.pop(user_id, None)
        return None
    return session


async def teardown(session: RemoteSession) -> None:
    """Idempotent teardown: stop WS, server, tunnel; drop from registry.

    Each step is wrapped so a failure in one does not prevent the others
    from running — the goal is to leave no orphan process/port/state.
    """
    if session.torn_down:
        return
    session.torn_down = True

    # The public link goes first: a restart gives this function a few seconds
    # only, and whatever is still running then stays behind.
    programs = [proc for proc in (session.tunnel_proc, session.spare_proc) if proc is not None]
    if programs:
        from pocket_desk_agent.remote.tunnel import stop_tunnel

        for outcome in await asyncio.gather(*(stop_tunnel(proc) for proc in programs), return_exceptions=True):
            if isinstance(outcome, Exception):
                logger.debug("[remote] tunnel stop failed: %s", outcome)

    # A sleeping phone never answers the goodbye, so don't wait long for it.
    closing = [asyncio.ensure_future(ws.close()) for ws in list(session.active_ws)]
    if closing:
        done, waiting = await asyncio.wait(closing, timeout=_WS_CLOSE_SECS)
        for task in waiting:
            task.cancel()
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                logger.debug("[remote] ws close failed: %s", task.exception())
    session.active_ws.clear()

    for task in list(session.capture_task_refs):
        try:
            task.cancel()
        except Exception:
            pass
    session.capture_task_refs.clear()

    # The watchdog itself calls this when a session is idle (and the wait for
    # the link when it gives up); cancelling the task that runs this function
    # would stop it half way.
    for task in (session.watchdog_task, session.link_task):
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    if session.server_site is not None:
        try:
            await session.server_site.stop()
        except Exception as exc:
            logger.debug("[remote] site stop failed: %s", exc)

    if session.server_runner is not None:
        try:
            await session.server_runner.cleanup()
        except Exception as exc:
            logger.debug("[remote] runner cleanup failed: %s", exc)

    for callback in list(session.on_teardown):
        try:
            result = callback()
            if asyncio.iscoroutine(result):
                await asyncio.wait_for(result, timeout=5)
        except Exception as exc:
            logger.debug("[remote] teardown callback failed: %s", exc)
    session.on_teardown.clear()

    # A new session may have started while this one was ending.
    if ACTIVE_SESSIONS.get(session.user_id) is session:
        ACTIVE_SESSIONS.pop(session.user_id, None)
    logger.info("[remote] session %s torn down", session.user_id)
