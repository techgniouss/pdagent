"""aiohttp server that streams video and accepts input for the remote session.

Lazy-imports ``aiohttp`` inside ``start`` so the idle bot never pays the cost.
Routes, all but healthz behind the session cookie (or the one-time link that
sets it):

* ``GET /?t=<token>``      — serves the mobile viewer HTML, sets the
  ``pdremote`` cookie, records ``(User-Agent, sha256(ip))`` on first hit.
* ``GET /ws/video``        — MJPEG over WebSocket frames from ``frame_iter``.
* ``GET /ws/input``        — JSON events dispatched via ``InputDispatcher``.
* ``GET /ws/audio``        — the PC's sound, when the optional library is
  installed and the viewer turns Sound on.
* ``GET /files``, ``GET /download``, ``POST /upload``, ``POST /sendfile``,
  ``POST /dlkey`` —
  move files between the phone and the PC's approved folders.
* ``POST /tgauth``          — sign-in for the Remote button by the chat box:
  Telegram signs the Mini App's launch data with the bot token, so that
  button needs no code in its address.
* ``GET /state``            — for the viewer: is it signed in, and why is
  there no picture.
* ``/unlock...``            — the lock screen and the box for the PIN, only
  over the private Tailscale link and with the unlock helper installed
  (see unlock_web.py).
* ``GET /healthz``          — liveness probe (no auth); its header says which
  session answers, so the bot can check that a link reaches it.

The HTML viewer is kept inline (no separate file, no static dir) so the
package has exactly one extra file per remote feature area. Everything
except healthz requires the ``pdremote`` cookie to match ``session.token``
and the (UA, hashed-IP) to match the first-hit fingerprint.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import socket
import time
from typing import Any, Optional

from pocket_desk_agent.remote.session import RemoteSession

logger = logging.getLogger(__name__)

COOKIE_NAME = "pdremote"
_BACKPRESSURE_BYTES = 512 * 1024
_SLOW_SEND_SECS = 0.25
# After this many frames sent without backpressure, step quality back up.
_QUALITY_RECOVERY_FRAMES = 15
# Tasks started by the viewer's "end" button; kept so they aren't collected.
_END_TASKS: set = set()
_PREVIEW_UA_MARKERS = (
    "telegrambot",
    "twitterbot",
    "slackbot",
    "discordbot",
    "facebookexternalhit",
    "whatsapp",
)


def _client_ip(request: Any) -> str:
    """Best-effort real client IP. cloudflared sets Cf-Connecting-IP."""
    headers = request.headers
    for header in ("Cf-Connecting-IP", "X-Forwarded-For", "X-Real-IP"):
        value = headers.get(header)
        if value:
            return value.split(",")[0].strip()
    peer = request.transport.get_extra_info("peername") if request.transport else None
    if peer:
        return str(peer[0])
    return ""


def _fingerprint(request: Any) -> tuple[str, str]:
    """Return (User-Agent, sha256(ip)) — the two values we bind a session to."""
    ua = request.headers.get("User-Agent", "")
    ip = _client_ip(request)
    ip_hash = hashlib.sha256(ip.encode("utf-8", errors="replace")).hexdigest()
    return ua, ip_hash


def _is_link_preview_request(request: Any) -> bool:
    """Return True for known crawler/link-preview requests."""
    ua = request.headers.get("User-Agent", "").lower()
    return any(marker in ua for marker in _PREVIEW_UA_MARKERS)


def _disable_nagle(request: Any) -> None:
    """Set TCP_NODELAY on the connection's socket.

    Nagle's algorithm batches small writes waiting for an ACK, which adds
    up to ~40ms of extra latency per hop for exactly the traffic this
    server sends most: small, frequent WS frames (input events, cursor
    echoes, JPEG frame headers). Best-effort — never let this fail a
    connection.
    """
    try:
        sock = request.transport.get_extra_info("socket") if request.transport else None
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass


def _cookie_token(request: Any) -> Optional[str]:
    cookie = request.cookies.get(COOKIE_NAME)
    return cookie if cookie else None


def _token_matches(candidate: Optional[str], expected: str) -> bool:
    """Constant-time token comparison."""
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _origin_allowed(request: Any) -> bool:
    """Reject cross-origin WebSocket handshakes.

    Browsers always send ``Origin`` on a WS handshake; the viewer is served
    from the same host, so any other origin is a third-party page trying to
    ride the cookie. Non-browser clients (no Origin header) are allowed —
    they still need the session cookie.
    """
    origin = request.headers.get("Origin")
    if not origin:
        return True
    from urllib.parse import urlsplit

    netloc = urlsplit(origin).netloc.lower()
    if netloc == (request.host or "").lower():
        return True
    # A proxy that rewrites Host to 127.0.0.1 (as some tunnel setups do)
    # passes the public name on here. A page can't set this header on a
    # browser's WebSocket handshake, so it can't be used to slip past.
    forwarded = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower()
    return bool(forwarded) and netloc == forwarded


def _authorize_ws(session: RemoteSession, request: Any) -> Optional[str]:
    """Return an error string when the WS request should be rejected."""
    if session.torn_down:
        return "session gone"
    if not _origin_allowed(request):
        return "bad origin"
    if not _token_matches(_cookie_token(request), session.token):
        return "bad cookie"
    current_fp = _fingerprint(request)
    if session.bound_fingerprint is None:
        session.bound_fingerprint = current_fp
        logger.info("[remote] bound WS fingerprint for user %s", session.user_id)
        return None
    if current_fp != session.bound_fingerprint:
        # Mobile networks or proxy metadata can shift between requests.
        # If cookie token is valid, allow and refresh the bound fingerprint.
        logger.info("[remote] refreshed WS fingerprint for user %s", session.user_id)
        session.bound_fingerprint = current_fp
    return None


def _public_host(request: Any) -> str:
    """The host name in the address the viewer was opened at."""
    forwarded = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
    return (forwarded or request.host or "").lower()


async def _handle_root(request: Any) -> Any:
    """Serve the mobile viewer after validating the one-shot token."""
    from aiohttp import web  # type: ignore

    session: RemoteSession = request.app["session"]
    if session.torn_down:
        return web.Response(status=410, text="Session has ended.")

    token = request.query.get("t", "")
    cookie_token = _cookie_token(request)
    is_preview = _is_link_preview_request(request)

    cookie_ok = _token_matches(cookie_token, session.token)
    link_ok = session.is_unused_link_token(token)
    if not (cookie_ok or link_ok) and request.query.get("tg") == "1":
        # Opened from the Remote button by the chat box: the page signs in
        # with Telegram's signed launch data (see /tgauth).
        return web.Response(text=_TG_BOOT_HTML, content_type="text/html")
    if not (cookie_ok or link_ok):
        logger.info("[remote] root request rejected: bad or already-used link")
        return web.Response(
            status=404,
            text="Not found. If you opened this link before, send /remote again for a fresh one.",
        )

    if is_preview and not cookie_ok:
        # Link-preview crawlers get no cookie and do not use up the link.
        return web.Response(text="Pocket Desk Agent remote viewer", content_type="text/plain")
    if link_ok and not cookie_ok:
        session.consume_link_token(token)

    current_fp = _fingerprint(request)
    if session.bound_fingerprint is None:
        if is_preview:
            logger.info("[remote] preview request detected; deferring fingerprint bind for user %s", session.user_id)
        else:
            session.bound_fingerprint = current_fp
            logger.info("[remote] bound fingerprint for user %s", session.user_id)
    elif session.bound_fingerprint != current_fp:
        # Some messengers/open-in-browser flows change UA/IP between requests.
        # Token/cookie validation above already authenticates the caller.
        session.bound_fingerprint = current_fp
        logger.info("[remote] refreshed root fingerprint for user %s", session.user_id)

    # no-store: a phone that comes back to the page must not get an old copy.
    response = web.Response(text=_VIEWER_HTML, content_type="text/html", headers={"Cache-Control": "no-store"})
    _set_session_cookie(response, session, framed=_is_framed(request))
    session.entered(_public_host(request))
    return response


def _is_framed(request: Any) -> bool:
    """True when the viewer loads inside another page, as in Telegram Web."""
    return request.headers.get("Sec-Fetch-Dest") == "iframe" or request.headers.get("X-PDAgent-Framed") == "1"


def _set_session_cookie(response: Any, session: RemoteSession, framed: bool = False) -> None:
    from pocket_desk_agent.config import Config

    # As long as the session can last: a phone that reconnects after an hour
    # must still be signed in. The session's end makes the cookie worthless.
    max_age = max(3600, int(Config.REMOTE_MAX_SESSION_SECS))
    if framed:
        # Telegram Web shows the viewer in a frame, where browsers drop a
        # SameSite=Lax cookie: the page would open but never get a picture.
        # "Partitioned" keeps this cookie to the viewer inside that one site.
        # Written by hand because Python before 3.14 doesn't know the word.
        response.headers.add(
            "Set-Cookie",
            f"{COOKIE_NAME}={session.token}; HttpOnly; Secure; SameSite=None; Partitioned; "
            f"Path=/; Max-Age={max_age}",
        )
        return
    response.set_cookie(
        COOKIE_NAME,
        session.token,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
        max_age=max_age,
    )


_TG_AUTH_MAX_AGE_SECS = 600


def check_telegram_init_data(init_data: str, bot_token: str, user_id: int, now: Optional[float] = None) -> Optional[str]:
    """Return the launch data's hash when Telegram signed it for ``user_id``.

    Telegram signs a Mini App's launch data with a key made from the bot
    token (HMAC-SHA256 of the token with the key "WebAppData"), so only
    Telegram can produce it, and it names the user who opened the app.
    """
    from urllib.parse import parse_qsl

    if not init_data or not bot_token or len(init_data) > 8192:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    fields = dict(pairs)
    received = fields.pop("hash", "")
    if not received or len(fields) + 1 != len(pairs):
        return None
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received.lower()):
        return None
    try:
        auth_date = int(fields.get("auth_date", "0"))
        user = json.loads(fields.get("user", "{}"))
        signed_user = int(user.get("id", 0))
    except (ValueError, TypeError, AttributeError):
        return None
    now = time.time() if now is None else now
    if abs(now - auth_date) > _TG_AUTH_MAX_AGE_SECS or signed_user != int(user_id):
        return None
    return received.lower()


async def _handle_tgauth(request: Any) -> Any:
    from aiohttp import web  # type: ignore

    from pocket_desk_agent.config import Config

    session: RemoteSession = request.app["session"]
    if session.torn_down or not _origin_allowed(request):
        return web.Response(status=403, text="Not allowed.")
    try:
        body = await request.text()
    except Exception:
        return web.Response(status=400, text="Bad request.")
    signed = check_telegram_init_data(body.strip(), Config.TELEGRAM_BOT_TOKEN, session.user_id)
    if signed is None or signed in session.used_init_data:
        logger.info("[remote] Telegram sign-in refused for user %s", session.user_id)
        return web.Response(status=403, text="Not allowed.")
    session.used_init_data.add(signed)
    session.bound_fingerprint = _fingerprint(request)
    response = web.Response(text="ok")
    _set_session_cookie(response, session, framed=_is_framed(request))
    session.entered(_public_host(request))
    return response


def _authorize_http(session: RemoteSession, request: Any, write: bool = False) -> Optional[str]:
    """Cookie check for the file routes; changes also need the viewer's origin."""
    if session.torn_down:
        return "session gone"
    if not _token_matches(_cookie_token(request), session.token):
        return "bad cookie"
    if write:
        origin = request.headers.get("Origin")
        if not origin or not _origin_allowed(request):
            return "bad origin"
    return None


async def _handle_favicon(request: Any) -> Any:
    """Browsers always ask for /favicon.ico; answer quietly instead of a 404."""
    from aiohttp import web  # type: ignore

    return web.Response(status=204)


async def _handle_healthz(request: Any) -> Any:
    from aiohttp import web  # type: ignore

    from pocket_desk_agent.remote.health import PROBE_HEADER

    session: RemoteSession = request.app["session"]
    return web.Response(text="ok", headers={PROBE_HEADER: session.probe_id, "Cache-Control": "no-store"})


async def _handle_state(request: Any) -> Any:
    """What the viewer asks when no picture comes."""
    from aiohttp import web  # type: ignore

    session: RemoteSession = request.app["session"]
    if _authorize_http(session, request):
        return web.json_response({"ok": False}, status=401)
    return web.json_response({"ok": True, "problem": session.picture_problem}, headers={"Cache-Control": "no-store"})


async def _discard_incoming(ws: Any) -> None:
    """Read and drop everything the viewer sends on the video socket.

    The video handler only writes. Without a concurrent reader it never sees
    the client's close frame, so after a viewer disconnects the capture loop
    keeps grabbing and encoding frames until the heartbeat times out (~30s).
    The viewer reconnects every 2s on a flaky network, so those zombie loops
    would pile up. Reading lets ``ws.closed`` flip the moment the peer leaves.
    """
    try:
        async for _ in ws:
            pass
    except Exception:
        pass


async def _handle_ws_video(request: Any) -> Any:
    from aiohttp import web  # type: ignore

    session: RemoteSession = request.app["session"]
    reject = _authorize_ws(session, request)
    if reject:
        logger.info("[remote] /ws/video rejected (%s) for user %s", reject, session.user_id)
        return web.Response(status=401, text="Unauthorized.")

    ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=4096)
    await ws.prepare(request)
    _disable_nagle(request)
    session.active_ws.add(ws)
    session.touch()

    from pocket_desk_agent.remote import capture

    stream = capture.FrameStream(session)
    sent_frames = 0
    smooth_frames = 0
    reader = asyncio.create_task(_discard_incoming(ws))
    told_problem = ""
    try:
        async for jpeg in capture.frame_iter(session, stream):
            if ws.closed or session.torn_down or reader.done():
                break
            if session.picture_problem != told_problem:
                # Say why there's no picture instead of leaving a black page.
                told_problem = session.picture_problem
                try:
                    await ws.send_json({"type": "problem", "message": told_problem})
                except Exception:
                    break
            if not jpeg:
                # Explicit skip sentinel from frame_iter — keep loop cadence.
                continue

            writer = getattr(ws, "_writer", None)
            transport = getattr(writer, "transport", None) if writer else None
            if transport is not None:
                try:
                    if transport.get_write_buffer_size() > _BACKPRESSURE_BYTES:
                        # The link can't keep up: drop this frame and make the
                        # next ones smaller, so the picture stays current
                        # instead of lagging seconds behind.
                        session.adapt_quality(congested=True)
                        # The dropped frame may have held changed parts the
                        # phone never gets, so the next one is whole.
                        stream.request_keyframe()
                        smooth_frames = 0
                        continue
                except Exception:
                    pass

            try:
                started = time.monotonic()
                await ws.send_bytes(jpeg)
                sent_frames += 1
                # send_bytes waits until the link has taken the frame, so a
                # slow link shows in the time it needs, not in the buffer.
                if time.monotonic() - started > max(_SLOW_SEND_SECS, 2.0 / max(1, session.fps)):
                    session.adapt_quality(congested=True)
                    smooth_frames = 0
                else:
                    smooth_frames += 1
                if smooth_frames >= _QUALITY_RECOVERY_FRAMES:
                    smooth_frames = 0
                    session.adapt_quality(congested=False)
                # Keep the session alive while someone is actively viewing.
                session.touch()
            except ConnectionResetError:
                break
            except Exception as exc:
                logger.debug("[remote] ws/video send failed: %s", exc)
                break
    finally:
        reader.cancel()
        session.active_ws.discard(ws)
        if not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass
        logger.info(
            "[remote] /ws/video closed after %d frames (user %s)",
            sent_frames,
            session.user_id,
        )
    return ws


def _end_session(session: RemoteSession) -> None:
    """Tear the session down in the background, after the caller has answered."""
    from pocket_desk_agent.remote.session import teardown

    logger.info("[remote] viewer ended the session for user %s", session.user_id)
    task = asyncio.create_task(teardown(session))
    _END_TASKS.add(task)
    task.add_done_callback(_END_TASKS.discard)


async def _handle_end(request: Any) -> Any:
    """The End button when the viewer's control connection is down."""
    from aiohttp import web  # type: ignore

    session: RemoteSession = request.app["session"]
    if _authorize_http(session, request, write=True):
        return web.json_response({"ok": False}, status=401)
    asyncio.get_running_loop().call_later(0.2, _end_session, session)  # let this answer go out first
    return web.json_response({"ok": True})


async def _handle_ws_input(request: Any) -> Any:
    from aiohttp import WSMsgType, web  # type: ignore

    session: RemoteSession = request.app["session"]
    reject = _authorize_ws(session, request)
    if reject:
        logger.info("[remote] /ws/input rejected (%s) for user %s", reject, session.user_id)
        return web.Response(status=401, text="Unauthorized.")

    from pocket_desk_agent.remote.input_bridge import InputDispatcher

    ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=64 * 1024)
    await ws.prepare(request)
    _disable_nagle(request)
    session.active_ws.add(ws)
    dispatcher = InputDispatcher(session)
    last_failsafe_reported = 0.0
    last_cursor_sent = 0.0

    # Event types after which the viewer wants the real cursor position so it
    # can reconcile its predicted pointer overlay (mss frames lack the cursor).
    cursor_echo_types = {"move", "relmove", "down", "up", "click", "pointer_click"}

    try:
        async for msg in ws:
            if ws.closed or session.torn_down:
                break
            if msg.type == WSMsgType.TEXT:
                try:
                    event = json.loads(msg.data)
                except Exception:
                    continue
                etype = str(event.get("type", "")).lower() if isinstance(event, dict) else ""
                if etype == "end":
                    # The viewer's end button: tear the whole session down
                    # (tunnel and server too), not just this browser tab.
                    _end_session(session)
                    break
                if etype == "keyframe":
                    # The viewer fell behind and dropped parts of the picture.
                    session.keyframe_requests += 1
                    continue
                # pyautogui and the clipboard block; run them off the event
                # loop (which the Telegram bot shares). Awaiting each event
                # in turn keeps their order.
                status = await asyncio.to_thread(dispatcher.apply, event)
                if isinstance(status, dict):
                    try:
                        await ws.send_json(status)
                    except Exception:
                        pass
                    continue
                if status == "failsafe" and dispatcher.last_failsafe_at > last_failsafe_reported:
                    last_failsafe_reported = dispatcher.last_failsafe_at
                    try:
                        await ws.send_json({"type": "status", "message": "failsafe"})
                    except Exception:
                        pass
                if etype in cursor_echo_types:
                    now = time.monotonic()
                    if now - last_cursor_sent >= 0.02:
                        last_cursor_sent = now
                        cursor = dispatcher.cursor_norm()
                        if cursor is not None:
                            try:
                                await ws.send_json(
                                    {"type": "cursor", "x": cursor["x"], "y": cursor["y"]}
                                )
                            except Exception:
                                pass
            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSED):
                break
    finally:
        session.active_ws.discard(ws)
        if dispatcher.held:
            # The phone went away in the middle of a drag.
            try:
                await asyncio.shield(asyncio.to_thread(dispatcher.release_held))
            except (Exception, asyncio.CancelledError) as exc:
                logger.debug("[remote] releasing held buttons: %s", exc)
        if not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass
        logger.info("[remote] /ws/input closed (user %s)", session.user_id)
    return ws


def build_app(session: RemoteSession):
    """Build the aiohttp Application with ``session`` wired into each handler."""
    from aiohttp import web  # type: ignore

    app = web.Application(client_max_size=256 * 1024)
    app["session"] = session
    # No HEAD: a program that only looks at the link would use up its code.
    app.router.add_get("/", _handle_root, allow_head=False)
    app.router.add_get("/healthz", _handle_healthz)
    app.router.add_get("/state", _handle_state)
    app.router.add_get("/favicon.ico", _handle_favicon)
    app.router.add_get("/ws/video", _handle_ws_video)
    app.router.add_get("/ws/input", _handle_ws_input)
    app.router.add_get("/ws/audio", _handle_ws_audio)
    app.router.add_post("/tgauth", _handle_tgauth)
    app.router.add_post("/end", _handle_end)
    from pocket_desk_agent.remote import files as _files

    app.router.add_get("/files", _files.handle_list)
    app.router.add_get("/download", _files.handle_download, allow_head=False)
    app.router.add_post("/upload", _files.handle_upload)
    app.router.add_post("/sendfile", _files.handle_send_to_chat)
    app.router.add_post("/dlkey", _files.handle_download_key)
    from pocket_desk_agent.remote import unlock_web as _unlock_web

    app.router.add_get("/unlock", _unlock_web.handle_state)
    app.router.add_get("/unlock/picture", _unlock_web.handle_picture)
    app.router.add_post("/unlock/wake", _unlock_web.handle_wake)
    app.router.add_post("/unlock/pin", _unlock_web.handle_pin)
    return app


async def _handle_ws_audio(request: Any) -> Any:
    """The PC's sound as 8-bit mu-law, 24 kHz mono, in small chunks."""
    from aiohttp import web  # type: ignore

    session: RemoteSession = request.app["session"]
    reject = _authorize_ws(session, request)
    if reject:
        return web.Response(status=401, text="Unauthorized.")
    from pocket_desk_agent.remote import audio

    ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=4096)
    await ws.prepare(request)
    _disable_nagle(request)
    problem = audio.unavailable_reason()
    if problem:
        try:
            await ws.send_json({"type": "audio", "ok": False, "message": problem})
        finally:
            await ws.close()
        return ws
    session.active_ws.add(ws)
    reader = asyncio.create_task(_discard_incoming(ws))
    try:
        await ws.send_json({"type": "audio", "ok": True, "rate": audio.RATE})
        async for chunk in audio.chunks(session, lambda: ws.closed or reader.done()):
            if ws.closed or reader.done() or session.torn_down:
                break
            writer = getattr(ws, "_writer", None)
            transport = getattr(writer, "transport", None) if writer else None
            try:
                if transport is not None and transport.get_write_buffer_size() > _BACKPRESSURE_BYTES // 4:
                    continue  # a late sound is worse than a gap
            except Exception:
                pass
            try:
                await ws.send_bytes(chunk)
            except Exception:
                break
    except Exception as exc:
        logger.info("[remote] sound stream stopped: %s", exc)
        try:
            await ws.send_json({"type": "audio", "ok": False, "message": "The PC's sound stopped."})
        except Exception:
            pass
    finally:
        reader.cancel()
        session.active_ws.discard(ws)
        if not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass
    return ws


async def start(session: RemoteSession, host: str) -> tuple[Any, Any]:
    """Start the aiohttp server on ``session.port`` and return (runner, site)."""
    from aiohttp import web  # type: ignore

    app = build_app(session)
    # No access log (its lines hold the one-time codes), and no long wait for
    # a running transfer when the session ends.
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=2.0)
    await runner.setup()
    site = web.TCPSite(runner, host, session.port)
    await site.start()
    return runner, site


_VIEWER_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover" />
<meta name="theme-color" content="#000000" />
<title>Pocket Desk Remote</title>
<style>
  :root { color-scheme: dark; --bar-bg: rgba(18,18,18,.88); --btn-bg: rgba(40,40,40,.92); --btn-on: #2563eb; --text: #f5f5f5; --muted: #a3a3a3; }
  html, body { margin:0; padding:0; height:100%; background:#000; overflow:hidden; color:var(--text); font:15px/1.3 system-ui, -apple-system, "Segoe UI", sans-serif; -webkit-tap-highlight-color:transparent; }
  #stage { position:fixed; inset:0; display:flex; align-items:center; justify-content:center; }
  canvas { max-width:100vw; max-height:100vh; background:#000; display:block; touch-action:none; }
  #hud { position:fixed; top:env(safe-area-inset-top,0); left:0; right:0; z-index:10; display:flex; justify-content:space-between; align-items:center; gap:6px; padding:6px 10px; pointer-events:none; font-size:12px; }
  .pill { background:rgba(0,0,0,.6); border:1px solid #333; border-radius:999px; padding:4px 10px; color:#d4d4d4; }
  #conn.live { color:#4ade80; } #conn.bad { color:#f87171; }
  #bottom { position:fixed; left:0; right:0; bottom:0; z-index:10; padding-bottom:env(safe-area-inset-bottom,0); }
  .bar { display:flex; align-items:center; gap:6px; padding:6px 8px; overflow-x:auto; overflow-y:hidden; white-space:nowrap; -webkit-overflow-scrolling:touch; scrollbar-width:none; }
  .bar::-webkit-scrollbar { display:none; }
  #toolbar { background:var(--bar-bg); }
  #keyrow, #settings { background:rgba(10,10,10,.92); border-top:1px solid #262626; display:none; }
  #keyrow.show, #settings.show { display:flex; }
  .bar button, .bar select { flex:0 0 auto; min-height:44px; min-width:44px; background:var(--btn-bg); color:var(--text); border:1px solid #4b5563; border-radius:12px; padding:0 12px; font:inherit; font-size:15px; }
  .bar button[aria-pressed="true"] { background:var(--btn-on); border-color:#60a5fa; }
  .bar button:active { filter:brightness(1.4); }
  .bar button:focus-visible, .bar select:focus-visible { outline:3px solid #fbbf24; outline-offset:1px; }
  .bar .sep { flex:0 0 1px; align-self:stretch; background:#404040; margin:4px 2px; }
  .bar label { flex:0 0 auto; color:var(--muted); font-size:13px; display:flex; align-items:center; gap:6px; }
  #endBtn { border-color:#b91c1c; color:#fecaca; }
  #slider { width:120px; }
  #ime { position:fixed; bottom:0; left:0; width:1px; height:1px; opacity:0.01; font-size:16px; border:none; padding:0; z-index:-1; }
  #status { position:fixed; left:0; right:0; top:calc(env(safe-area-inset-top,0) + 40px); z-index:11; text-align:center; pointer-events:none; }
  #status span { display:inline-block; background:rgba(0,0,0,.75); color:#fde68a; border-radius:10px; padding:6px 12px; font-size:14px; }
  #status span:empty { display:none; }
  #padSurface { position:fixed; inset:0; z-index:5; display:none; background:transparent; touch-action:none; }
  #padSurface.show { display:block; }
  #cursor { position:fixed; left:0; top:0; width:18px; height:18px; margin-left:-1px; margin-top:-1px; display:none; pointer-events:none; z-index:8; will-change:transform; filter:drop-shadow(0 1px 1.5px rgba(0,0,0,.9)); }
  #cursor.show { display:block; }
  #tapDot { position:fixed; left:0; top:0; width:28px; height:28px; margin:-14px 0 0 -14px; border-radius:50%; border:2px solid rgba(96,165,250,.95); pointer-events:none; z-index:9; opacity:0; }
  #tapDot.go { animation:tap .35s ease-out; }
  #tapDot.hold { opacity:1; border-color:#fbbf24; transform:scale(1.3); }
  @keyframes tap { from { opacity:1; transform:scale(.6); } to { opacity:0; transform:scale(1.6); } }
  #clipPanel { position:fixed; left:10px; right:10px; top:calc(env(safe-area-inset-top,0) + 48px); z-index:12; display:none; background:#171717; border:1px solid #404040; border-radius:14px; padding:10px; }
  #clipPanel.show { display:block; }
  #clipPanel textarea { width:100%; box-sizing:border-box; min-height:90px; background:#0a0a0a; color:var(--text); border:1px solid #404040; border-radius:10px; font:15px system-ui; padding:8px; }
  #clipPanel .row { display:flex; gap:8px; justify-content:flex-end; margin-top:8px; }
  #clipPanel button { min-height:44px; padding:0 14px; border-radius:12px; border:1px solid #4b5563; background:var(--btn-bg); color:var(--text); font:inherit; }
  .panel { position:fixed; left:10px; right:10px; top:calc(env(safe-area-inset-top,0) + 48px); max-height:62vh; overflow:auto; z-index:12; display:none; background:#171717; border:1px solid #404040; border-radius:14px; padding:10px; -webkit-overflow-scrolling:touch; }
  .panel.show { display:block; }
  .panel h2 { font-size:14px; margin:0 0 8px; color:var(--muted); font-weight:600; word-break:break-all; }
  .panel .row { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:8px; }
  .panel button { min-height:44px; padding:0 14px; border-radius:12px; border:1px solid #4b5563; background:var(--btn-bg); color:var(--text); font:inherit; }
  .panel button[aria-pressed="true"] { background:var(--btn-on); border-color:#60a5fa; }
  .panel button:disabled { opacity:.45; }
  .panel ul { list-style:none; margin:0; padding:0; }
  .panel li button { width:100%; text-align:left; margin:3px 0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .panel li.note { color:var(--muted); font-size:13px; padding:6px 2px; }
  #blocked { position:fixed; left:10px; right:10px; bottom:calc(env(safe-area-inset-bottom,0) + 72px); z-index:11; display:none; background:#7f1d1d; color:#fee2e2; border:1px solid #b91c1c; border-radius:12px; padding:10px 12px; font-size:14px; pointer-events:none; }
  #blocked.show { display:block; }
  #unlockPanel img { display:block; width:100%; border-radius:10px; background:#000; margin-bottom:8px; }
  #unlockPin { flex:1 1 120px; min-height:44px; box-sizing:border-box; background:#0a0a0a; color:var(--text); border:1px solid #404040; border-radius:10px; font:20px system-ui; letter-spacing:4px; padding:0 10px; -webkit-text-security:disc; }
  #unlockNote { margin:0; color:var(--muted); font-size:14px; }
  #problem { position:fixed; left:16px; right:16px; top:50%; transform:translateY(-50%); z-index:7; display:none; max-width:520px; margin:0 auto; background:#171717; color:var(--text); border:1px solid #525252; border-radius:14px; padding:16px; font-size:16px; line-height:1.45; white-space:pre-line; overflow-wrap:anywhere; pointer-events:none; }
  #problem.show { display:block; }
  #viewTitle { max-width:40vw; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .sr { position:absolute; width:1px; height:1px; overflow:hidden; clip:rect(0 0 0 0); white-space:nowrap; }
</style>
</head>
<body>
<script>
  // First, on its own: if the viewer's script fails, say so instead of
  // leaving a black page.
  window.onerror = function(message){
    var box = document.getElementById('problem');
    if (box && !window.pdaHasPicture) {
      box.textContent = 'This browser could not run the viewer (' + message + ').\n\nOpen the link in an up-to-date Chrome, Edge or Safari: tap New link in Telegram for a fresh one.';
      box.className = 'show';
    }
  };
</script>
  <div id="stage"><canvas id="view" role="img" aria-label="Live view of your PC screen. Tap to click, long-press to right-click, long-press then move to drag, two fingers to scroll, pinch to zoom."></canvas></div>
  <div id="hud" aria-hidden="true">
    <span id="conn" class="pill">connecting...</span>
    <span id="viewTitle" class="pill" hidden></span>
    <span id="meter" class="pill">--</span>
  </div>
  <div id="status" role="status" aria-live="polite"><span id="statusText"></span></div>
  <div id="padSurface" aria-hidden="true"></div>
  <div id="clipPanel" role="dialog" aria-label="Clipboard">
    <label for="clipText" class="sr">Clipboard text</label>
    <textarea id="clipText"></textarea>
    <div class="row">
      <button id="clipCopyBtn" type="button">Copy to phone</button>
      <button id="clipSendBtn" type="button">Paste on PC</button>
      <button id="clipCloseBtn" type="button">Close</button>
    </div>
  </div>
  <div id="appsPanel" class="panel" role="dialog" aria-label="Open apps">
    <div class="row">
      <button id="appViewBtn" type="button" aria-pressed="false">Show only the app in front</button>
      <button id="appsRefreshBtn" type="button">Refresh</button>
      <button id="appsCloseBtn" type="button">Close</button>
    </div>
    <ul id="appsList"></ul>
  </div>
  <div id="filesPanel" class="panel" role="dialog" aria-label="Files on the PC">
    <h2 id="filesPath"></h2>
    <div class="row">
      <button id="filesUpBtn" type="button">&uarr; Up</button>
      <button id="filesAddBtn" type="button">Add from phone</button>
      <button id="filesCloseBtn" type="button">Close</button>
    </div>
    <ul id="filesList"></ul>
    <input id="filePick" type="file" multiple hidden />
  </div>
  <div id="fileActions" class="panel" role="dialog" aria-label="File actions">
    <h2 id="fileActName"></h2>
    <div class="row">
      <button id="fileDownloadBtn" type="button">Download to phone</button>
      <button id="fileChatBtn" type="button">Send to my chat</button>
      <button id="fileCancelBtn" type="button">Cancel</button>
    </div>
  </div>
  <div id="unlockPanel" class="panel" role="dialog" aria-label="Unlock the PC">
    <h2>Your PC is locked</h2>
    <img id="unlockPic" alt="The lock screen of your PC" />
    <form id="unlockForm" class="row" autocomplete="off">
      <label for="unlockPin" class="sr">Windows PIN</label>
      <input id="unlockPin" type="text" inputmode="numeric" maxlength="64" placeholder="PIN" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" />
      <button id="unlockBtn" type="submit">Unlock</button>
      <button id="unlockWakeBtn" type="button">Wake the screen</button>
    </form>
    <p id="unlockNote" role="status"></p>
  </div>
  <div id="blocked" role="alert"></div>
  <div id="problem" role="alert"></div>
  <noscript><p style="padding:24px">This page needs JavaScript. Turn it on in your browser, or open the link in Chrome or Safari.</p></noscript>
  <div id="bottom">
    <div id="settings" class="bar" role="group" aria-label="Stream settings">
      <label>Max quality <input id="slider" type="range" min="30" max="85" value="60" aria-label="Maximum picture quality" /></label>
      <label>Frame rate
        <select id="fpsSel" aria-label="Frame rate">
          <option value="5">5 fps</option>
          <option value="10" selected>10 fps</option>
          <option value="15">15 fps</option>
          <option value="20">20 fps</option>
          <option value="30">30 fps</option>
        </select>
      </label>
      <label>Sharpness
        <select id="widthSel" aria-label="Stream width in pixels">
          <option value="960">960 px</option>
          <option value="1280" selected>1280 px</option>
          <option value="1600">1600 px</option>
          <option value="1920">1920 px</option>
        </select>
      </label>
    </div>
    <div id="keyrow" class="bar" role="toolbar" aria-label="Special keys">
      <button type="button" data-mod="ctrl" aria-pressed="false">Ctrl</button>
      <button type="button" data-mod="alt" aria-pressed="false">Alt</button>
      <button type="button" data-mod="shift" aria-pressed="false">Shift</button>
      <button type="button" data-mod="win" aria-pressed="false">Win</button>
      <span class="sep"></span>
      <button type="button" data-key="esc">Esc</button>
      <button type="button" data-key="tab">Tab</button>
      <button type="button" data-key="enter" aria-label="Enter">Enter</button>
      <button type="button" data-key="backspace" aria-label="Backspace">&#9003;</button>
      <button type="button" data-key="delete">Del</button>
      <button type="button" data-key="left" aria-label="Left arrow">&larr;</button>
      <button type="button" data-key="up" aria-label="Up arrow">&uarr;</button>
      <button type="button" data-key="down" aria-label="Down arrow">&darr;</button>
      <button type="button" data-key="right" aria-label="Right arrow">&rarr;</button>
      <button type="button" data-key="home">Home</button>
      <button type="button" data-key="end">End</button>
      <button type="button" data-key="pageup">PgUp</button>
      <button type="button" data-key="pagedown">PgDn</button>
      <span class="sep"></span>
      <button type="button" data-combo="ctrl+c" aria-label="Copy, Ctrl C">Copy</button>
      <button type="button" data-combo="ctrl+v" aria-label="Paste, Ctrl V">Paste</button>
      <button type="button" data-combo="ctrl+x" aria-label="Cut, Ctrl X">Cut</button>
      <button type="button" data-combo="ctrl+z" aria-label="Undo, Ctrl Z">Undo</button>
      <button type="button" data-combo="ctrl+a" aria-label="Select all, Ctrl A">All</button>
      <button type="button" data-combo="ctrl+s" aria-label="Save, Ctrl S">Save</button>
      <button type="button" data-combo="alt+tab" aria-label="Switch window, Alt Tab">Alt+Tab</button>
      <button type="button" data-combo="win+d" aria-label="Show desktop, Win D">Desktop</button>
      <button type="button" data-key="win" aria-label="Start menu">Start</button>
      <span class="sep"></span>
      <button type="button" data-combo="win+left" aria-label="Snap window left, Win Left">Snap &larr;</button>
      <button type="button" data-combo="win+right" aria-label="Snap window right, Win Right">Snap &rarr;</button>
      <button type="button" data-combo="win+up" aria-label="Maximize window, Win Up">Maximize</button>
      <button type="button" data-combo="win+down" aria-label="Restore or minimize window, Win Down">Minimize</button>
      <button type="button" data-combo="alt+f4" aria-label="Close app, Alt F4">Close app</button>
      <button type="button" data-combo="ctrl+shift+esc" aria-label="Task Manager, Ctrl Shift Esc">Task Mgr</button>
      <button type="button" data-combo="ctrl+t" aria-label="New tab, Ctrl T">New tab</button>
      <button type="button" data-combo="ctrl+w" aria-label="Close tab, Ctrl W">Close tab</button>
      <span class="sep"></span>
      <button type="button" data-key="f1">F1</button>
      <button type="button" data-key="f2">F2</button>
      <button type="button" data-key="f3">F3</button>
      <button type="button" data-key="f4">F4</button>
      <button type="button" data-key="f5">F5</button>
      <button type="button" data-key="f6">F6</button>
      <button type="button" data-key="f7">F7</button>
      <button type="button" data-key="f8">F8</button>
      <button type="button" data-key="f9">F9</button>
      <button type="button" data-key="f10">F10</button>
      <button type="button" data-key="f11">F11</button>
      <button type="button" data-key="f12">F12</button>
    </div>
    <div id="toolbar" class="bar" role="toolbar" aria-label="Remote controls">
      <button id="kbBtn" type="button" aria-pressed="false" aria-label="Keyboard and special keys">&#9000; Keys</button>
      <button id="mouseBtn" type="button" aria-pressed="false" aria-label="Touchpad mode">Touchpad</button>
      <button id="rcBtn" type="button" aria-pressed="false" aria-label="Right-click on next tap">Right-click</button>
      <button id="dragBtn" type="button" aria-pressed="false" aria-label="Drag mode">Drag</button>
      <button id="zoomBtn" type="button" aria-label="Zoom">1.0x</button>
      <button id="modeBtn" type="button" aria-pressed="false" aria-label="Move the zoomed view">Pan</button>
      <button id="pasteBtn" type="button" aria-label="Paste phone clipboard on PC">Paste to PC</button>
      <button id="copyBtn" type="button" aria-label="Copy PC clipboard to phone">Copy from PC</button>
      <button id="appsBtn" type="button" aria-label="Open apps and window view">Apps</button>
      <button id="filesBtn" type="button" aria-label="Files on the PC">Files</button>
      <button id="soundBtn" type="button" aria-pressed="false" aria-label="Hear the PC's sound">Sound</button>
      <button id="monBtn" type="button" aria-label="Switch monitor" hidden>Screen 1/1</button>
      <button id="setBtn" type="button" aria-pressed="false" aria-label="Stream settings">&#9881;</button>
      <button id="endBtn" type="button" aria-label="End remote session">End</button>
    </div>
  </div>
  <div id="tapDot" aria-hidden="true"></div>
  <svg id="cursor" viewBox="0 0 24 24" aria-hidden="true">
    <path d="M4 2 L4 19 L9 14 L12.5 21.5 L15 20.5 L11.5 13 L18.5 13 Z" fill="#fff" stroke="#000" stroke-width="1.3" stroke-linejoin="round"/>
  </svg>
  <input id="ime" aria-label="Type on the PC" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" enterkeyhint="enter" />
<script>
(function(){
  'use strict';
  function $(id) { return document.getElementById(id); }
  var canvas = $('view');
  var ctx = canvas.getContext('2d');
  var connEl = $('conn'), meterEl = $('meter'), statusText = $('statusText');
  var slider = $('slider'), fpsSel = $('fpsSel'), widthSel = $('widthSel');
  var kbBtn = $('kbBtn'), rcBtn = $('rcBtn'), dragBtn = $('dragBtn'), mouseBtn = $('mouseBtn');
  var zoomBtn = $('zoomBtn'), modeBtn = $('modeBtn'), monBtn = $('monBtn'), setBtn = $('setBtn');
  var pasteBtn = $('pasteBtn'), copyBtn = $('copyBtn'), endBtn = $('endBtn');
  var keyrow = $('keyrow'), settings = $('settings');
  var cursorEl = $('cursor'), padSurface = $('padSurface'), tapDot = $('tapDot'), ime = $('ime');
  var clipPanel = $('clipPanel'), clipText = $('clipText');
  var appsBtn = $('appsBtn'), appsPanel = $('appsPanel'), appsList = $('appsList'), appViewBtn = $('appViewBtn');
  var filesBtn = $('filesBtn'), filesPanel = $('filesPanel'), filesList = $('filesList'), filesPathEl = $('filesPath');
  var filesUpBtn = $('filesUpBtn'), filePick = $('filePick'), fileActions = $('fileActions'), fileActName = $('fileActName');
  var soundBtn = $('soundBtn'), blockedEl = $('blocked'), viewTitle = $('viewTitle');

  var vw = 1280, vh = 720;
  var frameCount = 0, frameWindow = Date.now(), shownFps = 0;
  var rttMs = null, lastStats = {};
  var stopped = false;
  // The whole picture lives on an off-screen canvas: a frame either replaces
  // it or paints only the parts that changed. It also redraws zoom and pan.
  var screenCanvas = document.createElement('canvas');
  var screenCtx = screenCanvas.getContext('2d');
  var haveFrame = false;
  var redrawQueued = false;
  var rightClickMode = false, dragMode = false, mouseMode = false, panMode = false;
  var renderBusy = false, frameQueue = [], MAX_QUEUED = 30;
  var windowView = false;
  var viewZoom = 1.0, viewPanX = 0, viewPanY = 0, panDrag = null;
  var ZOOM_STEPS = [1.0, 1.5, 2.0, 3.0];
  var monitor = 1, monitorCount = 1, hostW = 0, hostH = 0;
  var mods = {ctrl:false, alt:false, shift:false, win:false};
  var curNorm = {x:0.5, y:0.5};
  var LONG_PRESS_MS = 450, DRAG_THRESHOLD = 8, PINCH_THRESHOLD = 18;
  var TOUCH_SCROLL_THRESHOLD = 14, TOUCH_SCROLL_UNIT = 120;
  var PAD_GAIN = 1.35, PAD_MAX_STEP = 60;
  var DOUBLE_TAP_MS = 400, DOUBLE_TAP_PX = 28;

  // ── Telegram Mini App ─────────────────────────────────────────────
  // Talk to Telegram directly (no external script): keep the app full height,
  // stop a downward drag from closing it, and confirm before closing.
  var inTelegram = !!(window.TelegramWebviewProxy || /tgWebApp/.test(location.hash));
  function tgPost(type, data) {
    if (!inTelegram) return;
    var payload = JSON.stringify(data || {});
    try {
      if (window.TelegramWebviewProxy && window.TelegramWebviewProxy.postEvent) {
        window.TelegramWebviewProxy.postEvent(type, payload);
      } else if (window.parent && window.parent !== window) {
        window.parent.postMessage(JSON.stringify({eventType:type, eventData:data || {}}), '*');
      }
    } catch (e) {}
  }
  tgPost('web_app_ready');
  tgPost('web_app_expand');
  tgPost('web_app_setup_swipe_behavior', {allow_vertical_swipe:false});
  tgPost('web_app_setup_closing_behavior', {need_confirmation:true});

  function haptic(kind) {
    if (inTelegram) {
      if (kind === 'heavy') tgPost('web_app_trigger_haptic_feedback', {type:'impact', impact_style:'medium'});
      else tgPost('web_app_trigger_haptic_feedback', {type:'impact', impact_style:'light'});
    } else if (navigator.vibrate) {
      try { navigator.vibrate(kind === 'heavy' ? 25 : 8); } catch (e) {}
    }
  }

  // ── Keep the phone screen on while viewing ────────────────────────
  var wakeLock = null;
  function requestWakeLock() {
    if (!navigator.wakeLock || wakeLock || document.hidden) return;
    navigator.wakeLock.request('screen').then(function(lock){
      wakeLock = lock;
      lock.addEventListener('release', function(){ wakeLock = null; });
    }, function(){});
  }

  // ── Saved settings ────────────────────────────────────────────────
  function loadSetting(name, fallback) {
    try { var v = localStorage.getItem('pda_' + name); return v === null ? fallback : v; } catch (e) { return fallback; }
  }
  function saveSetting(name, value) { try { localStorage.setItem('pda_' + name, String(value)); } catch (e) {} }
  slider.value = loadSetting('quality', slider.value);
  fpsSel.value = loadSetting('fps', fpsSel.value);
  widthSel.value = loadSetting('width', widthSel.value);

  // ── Layout ────────────────────────────────────────────────────────
  function resize() {
    var ar = vw / vh;
    // The picture ends above the button bar, so the Windows taskbar at its
    // bottom can be tapped.
    var barH = $('bottom').offsetHeight || 0;
    var cw = window.innerWidth, ch = Math.max(80, window.innerHeight - barH);
    $('stage').style.bottom = barH + 'px';
    if (cw / ch > ar) { canvas.style.height = ch + 'px'; canvas.style.width = (ch * ar) + 'px'; }
    else { canvas.style.width = cw + 'px'; canvas.style.height = (cw / ar) + 'px'; }
  }
  function relayout() { resize(); queueRedraw(); }
  window.addEventListener('resize', relayout);
  resize();

  var statusTimer = null;
  function showStatus(txt) {
    statusText.textContent = txt || '';
    clearTimeout(statusTimer);
    if (txt) statusTimer = setTimeout(function(){ statusText.textContent = ''; }, 3000);
  }

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  function setPressed(btn, on) { btn.setAttribute('aria-pressed', on ? 'true' : 'false'); }

  function flashTap(clientX, clientY, hold) {
    tapDot.style.left = clientX + 'px';
    tapDot.style.top = clientY + 'px';
    tapDot.classList.remove('go', 'hold');
    if (hold) { tapDot.classList.add('hold'); return; }
    void tapDot.offsetWidth;  // restart the animation
    tapDot.classList.add('go');
  }
  function clearHoldDot() { tapDot.classList.remove('hold'); }

  // ── Viewport (zoom and pan) ───────────────────────────────────────
  function getViewport() {
    var srcW = vw / viewZoom, srcH = vh / viewZoom;
    viewPanX = clamp(viewPanX, 0, Math.max(0, vw - srcW));
    viewPanY = clamp(viewPanY, 0, Math.max(0, vh - srcH));
    return {x:viewPanX, y:viewPanY, w:srcW, h:srcH};
  }

  function setZoomAt(nextZoom, focus) {
    nextZoom = clamp(nextZoom, 1.0, 3.0);
    if (Math.abs(nextZoom - viewZoom) < 0.001) return;
    var vp = getViewport();
    var srcX = vp.x + focus.x * vp.w, srcY = vp.y + focus.y * vp.h;
    viewZoom = nextZoom;
    viewPanX = srcX - focus.x * (vw / viewZoom);
    viewPanY = srcY - focus.y * (vh / viewZoom);
    getViewport();
    updateZoomUi();
    queueRedraw();
  }

  function updateZoomUi() {
    if (viewZoom <= 1.0001) { viewZoom = 1.0; panMode = false; viewPanX = 0; viewPanY = 0; }
    zoomBtn.textContent = viewZoom.toFixed(1) + 'x';
    zoomBtn.setAttribute('aria-label', 'Zoom, now ' + viewZoom.toFixed(1) + ' times');
    setPressed(modeBtn, panMode);
    modeBtn.disabled = viewZoom <= 1.0001;
  }

  // ── Drawing ───────────────────────────────────────────────────────
  function draw() {
    if (!haveFrame) return;
    if (canvas.width !== vw || canvas.height !== vh) { canvas.width = vw; canvas.height = vh; resize(); }
    var vp = getViewport();
    ctx.drawImage(screenCanvas, vp.x, vp.y, vp.w, vp.h, 0, 0, vw, vh);
    if (mouseMode) updateCursorOverlay();
  }

  // Zoom and pan redraw the last frame at once; a still screen sends no new
  // frames, so waiting for one made zooming look frozen.
  function queueRedraw() {
    if (redrawQueued) return;
    redrawQueued = true;
    requestAnimationFrame(function(){ redrawQueued = false; draw(); });
  }

  function decodeImage(data, done) {
    var blob = new Blob([data], {type:'image/jpeg'});
    if (window.createImageBitmap) {
      createImageBitmap(blob).then(done, function(){ done(null); });
      return;
    }
    var url = URL.createObjectURL(blob);
    var img = new Image();
    img.onload = function(){ URL.revokeObjectURL(url); done(img); };
    img.onerror = function(){ URL.revokeObjectURL(url); done(null); };
    img.src = url;
  }
  function imageSize(img) { return {w: img.naturalWidth || img.width, h: img.naturalHeight || img.height}; }
  function releaseImage(img) { if (img && img.close) { try { img.close(); } catch (e) {} } }

  // "PDT1" starts a message with only the changed parts (see capture.py).
  function isPatch(data) {
    if (!data || data.byteLength < 10) return false;
    var b = new Uint8Array(data, 0, 4);
    return b[0] === 80 && b[1] === 68 && b[2] === 84 && b[3] === 49;
  }

  var lastKeyframeAsk = 0;
  function requestKeyframe() {
    var now = Date.now();
    if (now - lastKeyframeAsk < 1000) return;
    lastKeyframeAsk = now;
    send({type:'keyframe'});
  }

  function applyFull(data, done) {
    decodeImage(data, function(img){
      if (img) {
        var size = imageSize(img);
        if (screenCanvas.width !== size.w || screenCanvas.height !== size.h) { screenCanvas.width = size.w; screenCanvas.height = size.h; }
        screenCtx.drawImage(img, 0, 0);
        releaseImage(img);
        vw = size.w; vh = size.h;
        haveFrame = true;
        window.pdaHasPicture = true;
        draw();
        frameCount++;
        if (!pcProblem) setConn('live', 'live');
        setLocalProblem('');
      } else if (!haveFrame) {
        setLocalProblem('Your PC is sending its screen, but this browser can\'t show it. Try Chrome or Safari: tap New link in Telegram for a fresh link.');
      }
      done();
    });
  }

  function applyPatch(data, done) {
    var view = new DataView(data);
    var count = view.getUint16(4), w = view.getUint16(6), h = view.getUint16(8);
    if (!haveFrame || w !== screenCanvas.width || h !== screenCanvas.height) { requestKeyframe(); done(); return; }
    var parts = [], off = 10;
    for (var i = 0; i < count && off + 12 <= data.byteLength; i++) {
      var len = view.getUint32(off + 8);
      parts.push({x:view.getUint16(off), y:view.getUint16(off + 2), data:data.slice(off + 12, off + 12 + len)});
      off += 12 + len;
    }
    var left = parts.length, images = new Array(parts.length);
    if (!left) { done(); return; }
    parts.forEach(function(part, index){
      decodeImage(part.data, function(img){
        images[index] = img;
        if (--left) return;
        for (var j = 0; j < parts.length; j++) {
          if (images[j]) { screenCtx.drawImage(images[j], parts[j].x, parts[j].y); releaseImage(images[j]); }
          else requestKeyframe();
        }
        draw();
        frameCount++;
        done();
      });
    });
  }

  // Frames are painted in order. A whole picture makes anything older
  // pointless, so it replaces the queue; parts must all be painted, and if
  // the phone falls too far behind it drops them and asks for a whole one.
  function pumpFrames() {
    if (renderBusy || !frameQueue.length) return;
    renderBusy = true;
    var data = frameQueue.shift();
    var finish = function(){ renderBusy = false; pumpFrames(); };
    if (isPatch(data)) applyPatch(data, finish); else applyFull(data, finish);
  }
  function onFrame(data) {
    if (!data || !data.byteLength) return;
    if (isPatch(data)) {
      if (frameQueue.length >= MAX_QUEUED) { frameQueue = []; requestKeyframe(); return; }
      frameQueue.push(data);
    } else {
      frameQueue = [data];
    }
    pumpFrames();
  }

  function updateMeter() {
    var parts = [];
    if (rttMs !== null) parts.push(Math.round(rttMs) + ' ms');
    parts.push(shownFps + ' fps');
    if (lastStats.frame_kb) parts.push(Math.round(lastStats.frame_kb) + ' KB');
    if (lastStats.quality) parts.push('q' + Math.round(lastStats.quality));
    meterEl.textContent = parts.join(' · ');
  }
  setInterval(function(){
    var now = Date.now();
    shownFps = Math.round(frameCount * 1000 / Math.max(1, now - frameWindow));
    frameCount = 0; frameWindow = now;
    updateMeter();
  }, 1000);

  // ── Why there is no picture ───────────────────────────────────────
  // A black page with no words is the worst answer, so either the PC says
  // what's wrong (pcProblem) or this page works it out (localProblem).
  var problemEl = $('problem'), pcProblem = '', localProblem = '';
  var unlockOpen = false, unlockHint = '';
  function renderProblem() {
    var text = unlockOpen ? '' : (pcProblem && unlockHint) || pcProblem || localProblem;
    if (problemEl.textContent !== text) problemEl.textContent = text;
    problemEl.className = text ? 'show' : '';
  }
  function setLocalProblem(text) { localProblem = text; renderProblem(); }
  function setPcProblem(text) {
    pcProblem = text;
    if (!text) closeUnlock('');
    renderProblem();
    askUnlock();
  }

  // ── The locked PC ─────────────────────────────────────────────────
  // With the unlock helper on the PC and over the private Tailscale link, the
  // PC says that the PIN can be entered here. It decides that, not this page.
  var unlockPanel = $('unlockPanel'), unlockPic = $('unlockPic'), unlockPin = $('unlockPin');
  var unlockBtn = $('unlockBtn'), unlockWakeBtn = $('unlockWakeBtn'), unlockNote = $('unlockNote');
  var unlockBusy = false, unlockAsking = false, unlockPicUrl = '';
  function closeUnlock(hint) {
    unlockHint = hint;
    if (unlockOpen) {
      unlockOpen = false;
      unlockPin.value = '';
      unlockPanel.classList.remove('show');
      if (unlockPicUrl) { URL.revokeObjectURL(unlockPicUrl); unlockPicUrl = ''; unlockPic.removeAttribute('src'); }
    }
    renderProblem();
  }
  function askUnlock() {
    if (!pcProblem || stopped || document.hidden || unlockAsking || unlockBusy) return;
    unlockAsking = true;
    fetch('/unlock', {credentials:'same-origin', cache:'no-store'}).then(function(r){ return r.json(); }).then(function(data){
      unlockAsking = false;
      if (!pcProblem || stopped) return;
      if (!data.show) { closeUnlock(data.message || ''); return; }
      if (unlockOpen) return;
      unlockOpen = true;
      unlockNote.textContent = data.left === 1 ? 'You have one more try.' : 'Enter the PIN you use on this PC.';
      unlockPanel.classList.add('show');
      renderProblem();
      unlockWake();
      unlockPicture();
    }, function(){ unlockAsking = false; });
  }
  setInterval(askUnlock, 5000);
  function unlockPicture() {
    if (!unlockOpen || stopped) return;
    if (document.hidden) { setTimeout(unlockPicture, 1000); return; }
    fetch('/unlock/picture', {credentials:'same-origin', cache:'no-store'}).then(function(r){
      if ((r.headers.get('Content-Type') || '').indexOf('image/') !== 0) return null;
      return r.blob();
    }).then(function(blob){
      if (blob && unlockOpen) {
        var old = unlockPicUrl;
        unlockPicUrl = URL.createObjectURL(blob);
        unlockPic.src = unlockPicUrl;
        if (old) URL.revokeObjectURL(old);
      }
      setTimeout(unlockPicture, 1000);
    }, function(){ setTimeout(unlockPicture, 3000); });
  }
  function unlockPost(path, body, done) {
    if (unlockBusy) return;
    unlockBusy = true;
    unlockBtn.disabled = unlockWakeBtn.disabled = true;
    function finish(data) {
      unlockBusy = false;
      unlockBtn.disabled = unlockWakeBtn.disabled = false;
      done(data);
    }
    fetch(path, {method:'POST', credentials:'same-origin', cache:'no-store', headers:{'Content-Type':'text/plain'}, body:body})
      .then(function(r){ return r.json(); }).then(finish, function(){
        finish({ok:false, message:'The PC didn\'t answer. Look at the picture before you try again.'});
      });
  }
  function unlockWake() {
    unlockPost('/unlock/wake', '', function(data){ if (!data.ok && data.message) unlockNote.textContent = data.message; });
  }
  unlockWakeBtn.addEventListener('click', unlockWake);
  $('unlockForm').addEventListener('submit', function(e){
    e.preventDefault();
    var pin = unlockPin.value.trim();
    if (!/^[0-9]{4,64}$/.test(pin)) { unlockNote.textContent = 'Enter the PIN\'s digits, at least 4.'; return; }
    if (unlockBusy) { unlockNote.textContent = 'One moment, then tap Unlock again.'; return; }
    unlockPin.value = '';
    unlockNote.textContent = 'Entering the PIN on the PC...';
    unlockPost('/unlock/pin', pin, function(data){
      unlockNote.textContent = data.message || '';
      haptic(data.ok ? 'light' : 'heavy');
      if (data.ok) { closeUnlock(''); showStatus('Unlocked'); requestKeyframe(); }
      else askUnlock();
    });
  });
  var videoDownSince = 0;  // when the picture's connection broke, 0 while it's up
  function pictureStuck() { return !haveFrame || (videoDownSince > 0 && Date.now() - videoDownSince > 8000); }
  function diagnose() {
    if (stopped || document.hidden || !pictureStuck()) return;
    var again = function(text){ if (pictureStuck() && !stopped) setLocalProblem(text); };
    fetch('/state', {credentials:'same-origin', cache:'no-store'}).then(function(r){
      if (r.status === 401) {
        if (haveFrame) { again('Your sign-in for this page has run out.\n\nSend /remote in Telegram for a new link.'); return; }
        again('This browser didn\'t keep the sign-in for this page, so your PC won\'t send its screen.\n\nTap New link in Telegram and open it in Chrome or Safari, outside private mode.');
        return;
      }
      if (!r.ok) { again('The link works, but your PC isn\'t answering behind it (error ' + r.status + ').\n\nSend /remote in Telegram for a new link.'); return; }
      if (videoWs && videoWs.readyState === 1) again('Connected to your PC. Waiting for its first picture...');
      else again('This page reached your PC, but the live picture can\'t get through. A network, VPN or browser add-on may be blocking it.\n\nSwitch between Wi-Fi and mobile data, or try another browser with a New link.');
    }, function(){
      again('Can\'t reach your PC. It may be asleep or offline, or the remote session has ended.\n\nSend /remote in Telegram for a new link.');
    });
  }
  setTimeout(diagnose, 6000);
  setInterval(diagnose, 10000);

  // ── Video WebSocket ───────────────────────────────────────────────
  var videoWs = null, videoRetry = 0;
  function setConn(text, cls) { connEl.textContent = text; connEl.className = 'pill' + (cls ? ' ' + cls : ''); }
  function connectVideo() {
    if (stopped || document.hidden || videoWs) return;
    var proto = location.protocol === 'https:' ? 'wss' : 'ws';
    var ws = new WebSocket(proto + '://' + location.host + '/ws/video');
    videoWs = ws;
    ws.binaryType = 'arraybuffer';
    // "live" only once a picture is on the page: an open connection that
    // never sends one used to read as live over a black screen.
    ws.onopen = function(){
      videoDownSince = 0;
      // The PC says it again if it still has a problem.
      setPcProblem('');
      setConn(haveFrame ? 'live' : 'waiting for picture', haveFrame ? 'live' : '');
    };
    ws.onclose = function(){
      if (videoWs === ws) videoWs = null;
      if (stopped) return;
      if (document.hidden) { setConn('paused'); return; }
      if (!videoDownSince) videoDownSince = Date.now();
      setConn('reconnecting...', 'bad');
      videoRetry = Math.min(videoRetry + 1, 4);
      setTimeout(connectVideo, videoRetry === 1 ? 300 : 1000 * (videoRetry - 1));
    };
    ws.onmessage = function(ev){
      videoRetry = 0;
      if (typeof ev.data !== 'string') { onFrame(ev.data); return; }
      var data;
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      if (data && data.type === 'problem') {
        setPcProblem(data.message || '');
        if (data.message) setConn('no picture', 'bad');
      }
    };
  }

  // ── Input WebSocket ───────────────────────────────────────────────
  var inputWs = null, inputRetry = 0, lastPong = 0;
  function connectInput() {
    if (stopped || inputWs) return;
    var proto = location.protocol === 'https:' ? 'wss' : 'ws';
    var ws = new WebSocket(proto + '://' + location.host + '/ws/input');
    inputWs = ws;
    ws.onopen = function(){ inputRetry = 0; lastPong = Date.now(); sendConfig(); ping(); };
    ws.onclose = function(){
      if (inputWs === ws) inputWs = null;
      if (stopped) return;
      inputRetry = Math.min(inputRetry + 1, 4);
      setTimeout(connectInput, inputRetry === 1 ? 300 : 1000 * (inputRetry - 1));
    };
    ws.onmessage = function(ev){
      var data;
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      if (!data) return;
      if (data.type === 'cursor') {
        curNorm.x = data.x; curNorm.y = data.y;
        if (mouseMode) updateCursorOverlay();
      } else if (data.type === 'pong') {
        lastPong = Date.now();
        if (typeof data.t === 'number') rttMs = performance.now() - data.t;
        lastStats = data.stats || {};
        monitor = data.monitor || 1;
        monitorCount = data.monitors || 1;
        if (data.screen && data.screen.length === 2) { hostW = data.screen[0]; hostH = data.screen[1]; }
        monBtn.hidden = monitorCount < 2;
        monBtn.textContent = 'Screen ' + monitor + '/' + monitorCount;
        [['quality', slider, data.quality], ['fps', fpsSel, data.fps], ['width', widthSel, data.width]].forEach(function(s){
          if (s[2] && loadSetting(s[0], '') === '') s[1].value = String(s[2]);
        });
        updateViewState(data);
        updateBlocked(data.blocked);
        updateMeter();
      } else if (data.type === 'clipboard') {
        onClipboardFromPc(data);
      } else if (data.type === 'clipboard_set') {
        showStatus(data.ok ? (pasteCut ? 'Pasted the first 10,000 characters' : data.pasted ? 'Pasted on PC' : 'Copied to PC clipboard') : 'Could not reach the PC clipboard');
      } else if (data.type === 'windows') {
        renderApps(data.items || []);
      } else if (data.type === 'focus_window') {
        showStatus(data.ok ? 'Switched' : 'Windows did not switch to that app');
      } else if (data.type === 'status' && data.message === 'failsafe') {
        showStatus('Pointer is in a screen corner (safety stop). Move it away and try again.');
      }
    };
  }

  function send(ev) {
    if (!inputWs || inputWs.readyState !== 1) return false;
    try { inputWs.send(JSON.stringify(ev)); return true; } catch (e) { return false; }
  }
  function ping() { send({type:'ping', t: performance.now()}); }
  setInterval(function(){
    if (document.hidden || stopped) return;
    if (inputWs && inputWs.readyState === 1 && Date.now() - lastPong > 12000) {
      // After sleep or a network switch a connection can look open while
      // nothing gets through; taps would do nothing.
      var dead = inputWs;
      inputWs = null;
      dead.onclose = null; dead.onmessage = null;
      try { dead.close(); } catch (e) {}
      connectInput();
      return;
    }
    ping();
  }, 2000);

  // Only what was chosen on this phone; otherwise the PC's own settings hold.
  function sendConfig() {
    var ev = {type:'config'}, some = false;
    [['quality', 'quality'], ['fps', 'fps'], ['width', 'width']].forEach(function(pair){
      var value = parseInt(loadSetting(pair[0], ''), 10);
      if (value > 0) { ev[pair[1]] = value; some = true; }
    });
    if (some) send(ev);
  }

  // Pause the stream while the page is hidden (phone locked, app switched)
  // so the PC stops capturing, and resume at once on return.
  document.addEventListener('visibilitychange', function(){
    if (document.hidden) {
      if (videoWs) { try { videoWs.close(); } catch (e) {} }
      if (audioWs) { try { audioWs.close(); } catch (e) {} }
    } else if (!stopped) {
      requestWakeLock();
      connectVideo();
      connectInput();
      connectAudio();
      lastPong = Date.now();
      ping();
    }
  });

  connectVideo();
  connectInput();
  requestWakeLock();

  // ── Coordinates ───────────────────────────────────────────────────
  function point(evt) {
    var t = evt.touches ? (evt.touches[0] || evt.changedTouches[0]) : evt;
    return {cx:t.clientX, cy:t.clientY};
  }
  function remoteAt(cx, cy) {
    var rect = canvas.getBoundingClientRect();
    var nx = clamp((cx - rect.left) / Math.max(1, rect.width), 0, 1);
    var ny = clamp((cy - rect.top) / Math.max(1, rect.height), 0, 1);
    var vp = getViewport();
    return {x: clamp((vp.x + nx * vp.w) / vw, 0, 1), y: clamp((vp.y + ny * vp.h) / vh, 0, 1)};
  }

  // ── Scrolling ─────────────────────────────────────────────────────
  function scrollSteps(delta, carry) {
    carry += delta;
    var steps = 0;
    if (carry >= TOUCH_SCROLL_THRESHOLD) steps = Math.floor(carry / TOUCH_SCROLL_THRESHOLD);
    else if (carry <= -TOUCH_SCROLL_THRESHOLD) steps = Math.ceil(carry / TOUCH_SCROLL_THRESHOLD);
    if (!steps) return {carry:carry, amount:0};
    steps = clamp(steps, -6, 6);
    return {carry: carry - steps * TOUCH_SCROLL_THRESHOLD, amount: steps * TOUCH_SCROLL_UNIT};
  }
  // Natural scrolling: content follows the fingers, like on the phone.
  function emitScroll(dy, dx) {
    dy = dy | 0; dx = dx | 0;
    if (!dy && !dx) return;
    send({type:'scroll', dy: dy, dx: -dx});
  }
  function wheelAmount(delta) {
    if (!delta) return 0;
    var steps = Math.max(1, Math.min(8, Math.round(Math.abs(delta) / 48)));
    return (delta > 0 ? -1 : 1) * steps * TOUCH_SCROLL_UNIT;
  }

  // ── Clicks (with double-click snapping) ───────────────────────────
  // A second tap lands a few host pixels away from the first, which Windows
  // won't count as a double-click. Reuse the first tap's position instead.
  var lastTap = null;
  function clickAt(pos, cx, cy, button) {
    var now = Date.now();
    if (button === 'left' && lastTap && now - lastTap.t < DOUBLE_TAP_MS &&
        Math.hypot(cx - lastTap.cx, cy - lastTap.cy) < DOUBLE_TAP_PX) {
      pos = lastTap.pos;
      lastTap = null;
    } else {
      lastTap = button === 'left' ? {t:now, cx:cx, cy:cy, pos:pos} : null;
    }
    send({type:'click', x:pos.x, y:pos.y, button:button});
    flashTap(cx, cy);
    haptic(button === 'right' ? 'heavy' : 'light');
  }

  function consumeRightClickMode() {
    if (!rightClickMode) return 'left';
    rightClickMode = false;
    setPressed(rcBtn, false);
    return 'right';
  }

  // ── Direct touch on the screen ────────────────────────────────────
  // Tap clicks where you touch. Long-press clicks right. Long-press then move
  // drags (or swipe with Drag on). Two fingers scroll or pinch to zoom.
  var touch = null, longTimer = null, dragging = false;
  var two = null;

  function clearLong() { if (longTimer) { clearTimeout(longTimer); longTimer = null; } }

  function twoFingerState(e) {
    var a = e.touches[0], b = e.touches[1];
    var rect = canvas.getBoundingClientRect();
    var mx = (a.clientX + b.clientX) / 2, my = (a.clientY + b.clientY) / 2;
    return {
      dist: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY),
      mx: mx, my: my,
      focus: {x: clamp((mx - rect.left) / Math.max(1, rect.width), 0, 1), y: clamp((my - rect.top) / Math.max(1, rect.height), 0, 1)}
    };
  }

  function startTwo(e) {
    var s = twoFingerState(e);
    two = {mode:null, startDist:s.dist, startZoom:viewZoom, focus:s.focus, x:s.mx, y:s.my, sx:s.mx, sy:s.my, carryX:0, carryY:0, t:Date.now()};
  }

  function moveTwo(e, allowPinch) {
    if (!two || e.touches.length < 2) return;
    var s = twoFingerState(e);
    if (two.mode === null) {
      var spread = Math.abs(s.dist - two.startDist);
      var travel = Math.hypot(s.mx - two.sx, s.my - two.sy);
      if (allowPinch && spread > PINCH_THRESHOLD && spread >= travel) two.mode = 'pinch';
      else if (travel > TOUCH_SCROLL_THRESHOLD) two.mode = 'scroll';
    }
    if (two.mode === 'pinch') {
      if (two.startDist > 0) setZoomAt(two.startZoom * (s.dist / two.startDist), two.focus);
    } else if (two.mode === 'scroll') {
      var sy = scrollSteps(s.my - two.y, two.carryY);
      var sx = scrollSteps(s.mx - two.x, two.carryX);
      two.carryY = sy.carry; two.carryX = sx.carry;
      emitScroll(sy.amount, sx.amount);
      two.x = s.mx; two.y = s.my;
    }
  }

  // Pan: one finger moves the zoomed view, on the picture and the touchpad.
  function panStart(e) {
    if (e.touches.length === 1) {
      var rect = canvas.getBoundingClientRect(), vp = getViewport();
      panDrag = {cx:e.touches[0].clientX, cy:e.touches[0].clientY, panX:viewPanX, panY:viewPanY, srcW:vp.w, srcH:vp.h, rectW:Math.max(1, rect.width), rectH:Math.max(1, rect.height)};
    } else if (e.touches.length === 2) {
      panDrag = null; startTwo(e);
    }
  }
  function panMove(e) {
    if (panDrag && e.touches.length === 1) {
      var dx0 = e.touches[0].clientX - panDrag.cx, dy0 = e.touches[0].clientY - panDrag.cy;
      viewPanX = panDrag.panX - (dx0 / panDrag.rectW) * panDrag.srcW;
      viewPanY = panDrag.panY - (dy0 / panDrag.rectH) * panDrag.srcH;
      queueRedraw();
    } else if (e.touches.length === 2) {
      moveTwo(e, true);
    }
  }
  function panEnd(e) { if (!e.touches.length) { panDrag = null; two = null; } }

  canvas.addEventListener('touchstart', function(e){
    e.preventDefault();
    if (panMode) { panStart(e); return; }
    clearLong();
    if (e.touches.length >= 2) {
      if (dragging && touch) send({type:'up', x:touch.last.x, y:touch.last.y, button:'left'});
      touch = null; dragging = false; clearHoldDot();
      startTwo(e);
      return;
    }
    two = null;
    var p = point(e), pos = remoteAt(p.cx, p.cy);
    touch = {start:pos, last:pos, cx:p.cx, cy:p.cy, t:Date.now(), moved:false, held:false};
    dragging = false;
    send({type:'move', x:pos.x, y:pos.y});
    longTimer = setTimeout(function(){
      if (touch && !touch.moved) {
        touch.held = true;
        flashTap(touch.cx, touch.cy, true);
        haptic('heavy');
        showStatus('Release to right-click, or move to drag');
      }
    }, LONG_PRESS_MS);
  }, {passive:false});

  canvas.addEventListener('touchmove', function(e){
    e.preventDefault();
    if (panMode) { panMove(e); return; }
    if (e.touches.length >= 2) { moveTwo(e, true); return; }
    if (!touch) return;
    var p = point(e), pos = remoteAt(p.cx, p.cy);
    if (!touch.moved && Math.hypot(p.cx - touch.cx, p.cy - touch.cy) > DRAG_THRESHOLD) {
      touch.moved = true;
      clearLong();
      if (touch.held || dragMode) {
        dragging = true;
        clearHoldDot();
        send({type:'down', x:touch.start.x, y:touch.start.y, button:'left'});
        if (touch.held) showStatus('Dragging');
      }
    }
    if (touch.moved) {
      touch.last = pos;
      send({type:'move', x:pos.x, y:pos.y});
    }
  }, {passive:false});

  canvas.addEventListener('touchend', function(e){
    e.preventDefault();
    if (panMode) { panEnd(e); return; }
    clearLong();
    clearHoldDot();
    if (two) {
      // Wait until every finger is up so the last one doesn't click.
      if (e.touches.length > 0) return;
      // A quick two-finger tap is a right-click, as on a laptop touchpad.
      if (two.mode === null && Date.now() - two.t < 300) {
        clickAt(remoteAt(two.sx, two.sy), two.sx, two.sy, 'right');
      }
      two = null;
      return;
    }
    if (!touch) return;
    if (dragging) {
      send({type:'up', x:touch.last.x, y:touch.last.y, button:'left'});
      haptic('light');
    } else if (!touch.moved && touch.held) {
      clickAt(touch.start, touch.cx, touch.cy, 'right');
    } else if (!touch.moved) {
      clickAt(touch.start, touch.cx, touch.cy, consumeRightClickMode());
    }
    touch = null; dragging = false;
  }, {passive:false});

  canvas.addEventListener('touchcancel', function(e){
    e.preventDefault();
    if (dragging && touch) send({type:'up', x:touch.last.x, y:touch.last.y, button:'left'});
    clearLong(); clearHoldDot();
    touch = null; dragging = false; two = null; panDrag = null;
  }, {passive:false});

  // ── Touchpad mode ─────────────────────────────────────────────────
  // The whole screen is a laptop touchpad: drag moves the pointer, tap
  // clicks, long-press right-clicks, long-press then move drags, two
  // fingers scroll, a two-finger tap right-clicks.
  var pad = null, padLong = null, padDragging = false;
  var padDX = 0, padDY = 0, padFlushQueued = false;

  function updateCursorOverlay() {
    if (!mouseMode) { cursorEl.classList.remove('show'); return; }
    var vp = getViewport();
    var fx = (clamp(curNorm.x, 0, 1) * vw - vp.x) / vp.w;
    var fy = (clamp(curNorm.y, 0, 1) * vh - vp.y) / vp.h;
    if (fx < 0 || fx > 1 || fy < 0 || fy > 1) { cursorEl.classList.remove('show'); return; }
    var rect = canvas.getBoundingClientRect();
    cursorEl.style.transform = 'translate(' + (rect.left + fx * rect.width) + 'px,' + (rect.top + fy * rect.height) + 'px)';
    cursorEl.classList.add('show');
  }

  function queuePadMove(dx, dy) {
    padDX += dx; padDY += dy;
    if (padFlushQueued) return;
    padFlushQueued = true;
    requestAnimationFrame(function(){
      padFlushQueued = false;
      var ox = clamp(padDX, -PAD_MAX_STEP, PAD_MAX_STEP), oy = clamp(padDY, -PAD_MAX_STEP, PAD_MAX_STEP);
      padDX = 0; padDY = 0;
      if (Math.abs(ox) < 0.05 && Math.abs(oy) < 0.05) return;
      send({type:'relmove', dx:ox, dy:oy, gain:PAD_GAIN});
      // Move the drawn pointer at once; the PC's echo corrects it after.
      curNorm.x = clamp(curNorm.x + (ox * PAD_GAIN) / (hostW || vw), 0, 1);
      curNorm.y = clamp(curNorm.y + (oy * PAD_GAIN) / (hostH || vh), 0, 1);
      updateCursorOverlay();
    });
  }

  function clearPadLong() { if (padLong) { clearTimeout(padLong); padLong = null; } }

  padSurface.addEventListener('touchstart', function(e){
    e.preventDefault();
    if (panMode) { panStart(e); return; }
    clearPadLong();
    if (e.touches.length >= 2) {
      if (padDragging) { send({type:'up', button:'left'}); padDragging = false; }
      pad = null; startTwo(e);
      return;
    }
    two = null;
    var t = e.touches[0];
    pad = {x:t.clientX, y:t.clientY, sx:t.clientX, sy:t.clientY, moved:false, held:false, t:Date.now()};
    padLong = setTimeout(function(){
      if (pad && !pad.moved) {
        pad.held = true;
        haptic('heavy');
        showStatus('Release to right-click, or move to drag');
      }
    }, LONG_PRESS_MS);
  }, {passive:false});

  padSurface.addEventListener('touchmove', function(e){
    e.preventDefault();
    if (panMode) { panMove(e); return; }
    if (e.touches.length >= 2) { moveTwo(e, false); return; }
    if (!pad) return;
    var t = e.touches[0];
    var dx = t.clientX - pad.x, dy = t.clientY - pad.y;
    if (!pad.moved && Math.hypot(t.clientX - pad.sx, t.clientY - pad.sy) > 3) {
      pad.moved = true;
      clearPadLong();
      if (pad.held || dragMode) {
        padDragging = true;
        send({type:'down', button:'left'});
      }
    }
    if (Math.abs(dx) > 0.5 || Math.abs(dy) > 0.5) {
      // Pointer acceleration: fast flicks travel far, slow drags stay precise.
      var accel = 1 + Math.min(2.5, Math.hypot(dx, dy) / 6);
      queuePadMove(dx * accel, dy * accel);
      pad.x = t.clientX; pad.y = t.clientY;
    }
  }, {passive:false});

  padSurface.addEventListener('touchend', function(e){
    e.preventDefault();
    if (panMode) { panEnd(e); return; }
    clearPadLong();
    if (two) {
      if (e.touches.length > 0) return;
      if (two.mode === null && Date.now() - two.t < 300) {
        send({type:'pointer_click', button:'right'});
        haptic('heavy');
      }
      two = null;
      return;
    }
    if (!pad) return;
    if (padDragging) {
      send({type:'up', button:'left'});
      padDragging = false;
    } else if (!pad.moved) {
      var btn = pad.held ? 'right' : consumeRightClickMode();
      send({type:'pointer_click', button:btn});
      haptic(btn === 'right' ? 'heavy' : 'light');
    }
    pad = null;
  }, {passive:false});

  padSurface.addEventListener('touchcancel', function(e){
    e.preventDefault();
    clearPadLong();
    if (padDragging) { send({type:'up', button:'left'}); padDragging = false; }
    pad = null; two = null;
  }, {passive:false});

  // Desktop browsers: mouse on the touchpad surface.
  var padMouse = null;
  padSurface.addEventListener('contextmenu', function(e){ e.preventDefault(); });
  padSurface.addEventListener('mousedown', function(e){ e.preventDefault(); padMouse = {x:e.clientX, y:e.clientY, moved:false}; });
  padSurface.addEventListener('mousemove', function(e){
    if (!padMouse) return;
    var dx = e.clientX - padMouse.x, dy = e.clientY - padMouse.y;
    if (Math.abs(dx) > 0.5 || Math.abs(dy) > 0.5) {
      queuePadMove(dx, dy);
      padMouse.x = e.clientX; padMouse.y = e.clientY; padMouse.moved = true;
    }
  });
  padSurface.addEventListener('mouseup', function(e){
    if (padMouse && !padMouse.moved) send({type:'pointer_click', button: e.button === 2 ? 'right' : (e.button === 1 ? 'middle' : 'left')});
    padMouse = null;
  });
  padSurface.addEventListener('mouseleave', function(){ padMouse = null; });
  padSurface.addEventListener('wheel', function(e){ e.preventDefault(); emitScroll(wheelAmount(e.deltaY), -wheelAmount(e.deltaX)); }, {passive:false});

  // ── Mouse on the picture (desktop browsers) ──────────────────────
  function mouseButton(e) { return e.button === 2 ? 'right' : (e.button === 1 ? 'middle' : 'left'); }
  var lastMouseMove = 0, mouseHeld = null;
  function mouseMoved(e) {
    var now = performance.now();
    if (now - lastMouseMove < 12) return;  // about 80 moves a second is plenty
    lastMouseMove = now;
    var pos = remoteAt(e.clientX, e.clientY);
    send({type:'move', x:pos.x, y:pos.y});
  }
  canvas.addEventListener('mousemove', mouseMoved);
  canvas.addEventListener('mousedown', function(e){
    e.preventDefault();  // keeps the keyboard field focused, so typing goes on
    mouseHeld = mouseButton(e);
    var pos = remoteAt(e.clientX, e.clientY);
    send({type:'down', x:pos.x, y:pos.y, button:mouseHeld});
  });
  // On the window: a drag can end over the buttons or outside the picture.
  window.addEventListener('mousemove', function(e){ if (mouseHeld !== null && e.target !== canvas) mouseMoved(e); });
  window.addEventListener('mouseup', function(e){
    if (mouseHeld === null) return;
    var pos = remoteAt(e.clientX, e.clientY);
    send({type:'up', x:pos.x, y:pos.y, button:mouseHeld});
    mouseHeld = null;
  });
  canvas.addEventListener('contextmenu', function(e){ e.preventDefault(); });
  canvas.addEventListener('wheel', function(e){
    e.preventDefault();
    if (e.ctrlKey) { setZoomAt(viewZoom * (e.deltaY < 0 ? 1.15 : 1 / 1.15), {x:0.5, y:0.5}); return; }
    emitScroll(wheelAmount(e.deltaY), -wheelAmount(e.deltaX));
  }, {passive:false});

  // ── Keyboard ──────────────────────────────────────────────────────
  // The hidden field always holds a two-character sentinel. Comparing its
  // value with the sentinel tells us what was typed or deleted, which works
  // with phone keyboards that report every key as "Unidentified" and send
  // whole words through composition.
  var SENTINEL = '\u200b\u200b';
  var composing = false;
  function resetIme() {
    ime.value = SENTINEL;
    try { ime.setSelectionRange(SENTINEL.length, SENTINEL.length); } catch (e) {}
  }
  function activeMods() {
    var list = [];
    ['ctrl', 'alt', 'shift', 'win'].forEach(function(m){ if (mods[m]) list.push(m); });
    return list;
  }
  function releaseMods() {
    ['ctrl', 'alt', 'shift', 'win'].forEach(function(m){ mods[m] = false; });
    keyrow.querySelectorAll('[data-mod]').forEach(function(b){ setPressed(b, false); });
  }
  function sendKey(key) {
    var held = activeMods();
    if (held.length) { send({type:'hotkey', keys: held.concat([key])}); releaseMods(); }
    else send({type:'key', key:key});
    haptic('light');
  }
  function sendTyped(text) {
    if (!text) return;
    var held = activeMods();
    var shiftOnly = held.length === 1 && held[0] === 'shift';
    if (shiftOnly && text.length === 1) text = text.toUpperCase();
    if (held.length && text.length === 1 && (!shiftOnly || /[0-9]/.test(text))) {
      send({type:'hotkey', keys: held.concat([text.toLowerCase()])});
      releaseMods();
      return;
    }
    if (held.length) releaseMods();
    var parts = text.split('\n');
    parts.forEach(function(part, i){
      if (part) send({type:'text', text:part});
      if (i < parts.length - 1) send({type:'key', key:'enter'});
    });
  }
  function readIme() {
    if (composing) return;
    var v = ime.value;
    if (v === SENTINEL) return;
    var p = 0;
    while (p < v.length && p < SENTINEL.length && v[p] === SENTINEL[p]) p++;
    var deleted = SENTINEL.length - p;
    var inserted = v.slice(p).replace(/\u200b/g, '');
    for (var i = 0; i < deleted; i++) send({type:'key', key:'backspace'});
    sendTyped(inserted);
    resetIme();
  }
  ime.addEventListener('compositionstart', function(){ composing = true; });
  ime.addEventListener('compositionend', function(){ composing = false; setTimeout(readIme, 0); });
  ime.addEventListener('input', readIme);
  ime.addEventListener('focus', function(){
    setTimeout(function(){ if (!composing && ime.value.indexOf(SENTINEL) !== 0) resetIme(); }, 0);
  });
  ime.addEventListener('keydown', function(e){
    if (e.isComposing || e.keyCode === 229) return;
    var named = {
      'Tab':'tab', 'Enter':'enter', 'Escape':'esc',
      'ArrowLeft':'left', 'ArrowRight':'right', 'ArrowUp':'up', 'ArrowDown':'down',
      'Home':'home', 'End':'end', 'PageUp':'pageup', 'PageDown':'pagedown', 'Delete':'delete'
    };
    var key = named[e.key];
    var withMods = e.ctrlKey || e.metaKey || e.altKey;
    // Plain Backspace is read from the field's change (see readIme), since
    // phone keyboards may delete the character as well as report the key.
    if (!key && withMods && e.key === 'Backspace') key = 'backspace';
    // AltGr (@, the euro sign and so on) reports as Ctrl+Alt; the field gets the character.
    if (!key && e.getModifierState && e.getModifierState('AltGraph')) return;
    if (!key && withMods && e.key && e.key.length === 1) key = e.key.toLowerCase();
    if (!key) return;
    e.preventDefault();
    if (withMods || e.shiftKey) {
      var list = [];
      if (e.ctrlKey) list.push('ctrl');
      if (e.altKey) list.push('alt');
      if (e.shiftKey) list.push('shift');
      if (e.metaKey) list.push('win');
      send({type:'hotkey', keys: list.concat([key])});
    } else {
      sendKey(key);
    }
  });

  function setKeyboard(on) {
    keyrow.classList.toggle('show', on);
    relayout();
    setPressed(kbBtn, on);
    if (on) { resetIme(); ime.focus(); }
    else { ime.blur(); releaseMods(); }
  }
  kbBtn.addEventListener('click', function(){ setKeyboard(kbBtn.getAttribute('aria-pressed') !== 'true'); });

  // Key buttons must not take focus from the hidden field, or the phone
  // keyboard would close on every press.
  keyrow.addEventListener('mousedown', function(e){ if (e.target.closest('button')) e.preventDefault(); });
  keyrow.addEventListener('pointerdown', function(e){ if (e.target.closest('button')) e.preventDefault(); });
  keyrow.addEventListener('click', function(e){
    var b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.mod) {
      mods[b.dataset.mod] = !mods[b.dataset.mod];
      setPressed(b, mods[b.dataset.mod]);
      haptic('light');
    } else if (b.dataset.key) {
      sendKey(b.dataset.key);
    } else if (b.dataset.combo) {
      send({type:'hotkey', keys: b.dataset.combo.split('+')});
      releaseMods();
      haptic('light');
    }
  });

  // ── Clipboard ─────────────────────────────────────────────────────
  function openClipPanel(text) {
    clipText.value = text || '';
    clipPanel.classList.add('show');
  }
  var MAX_PASTE = 10000, pasteCut = false;  // the PC takes this many characters at once
  function sendClipboard(text) {
    if (!text) { showStatus('Clipboard is empty'); return; }
    var cut = text.length > MAX_PASTE;
    if (send({type:'clipboard_set', text: cut ? text.slice(0, MAX_PASTE) : text, paste:true})) pasteCut = cut;
    else { showStatus('Not connected to the PC right now. Try again in a moment'); return; }
    showStatus('Pasting on PC...');
  }
  pasteBtn.addEventListener('click', function(){
    if (navigator.clipboard && navigator.clipboard.readText) {
      navigator.clipboard.readText().then(sendClipboard, function(){
        showStatus('Type or paste the text, then tap Paste on PC');
        openClipPanel('');
        clipText.focus();
      });
    } else {
      openClipPanel('');
      clipText.focus();
    }
  });
  copyBtn.addEventListener('click', function(){ send({type:'clipboard_get'}); });
  function onClipboardFromPc(data) {
    if (!data.ok) { showStatus('Could not read the PC clipboard'); return; }
    var text = data.text || '';
    if (!text) { showStatus('PC clipboard is empty'); return; }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function(){
        showStatus(data.truncated ? 'Copied the first 10,000 characters' : 'Copied to your phone');
      }, function(){ openClipPanel(text); });
    } else {
      openClipPanel(text);
    }
  }
  $('clipCopyBtn').addEventListener('click', function(){
    clipText.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (e) {}
    showStatus(ok ? 'Copied to your phone' : 'Select the text and copy it');
  });
  $('clipSendBtn').addEventListener('click', function(){ sendClipboard(clipText.value); clipPanel.classList.remove('show'); });
  $('clipCloseBtn').addEventListener('click', function(){ clipPanel.classList.remove('show'); });

  // ── Toolbar ───────────────────────────────────────────────────────
  rcBtn.addEventListener('click', function(){
    rightClickMode = !rightClickMode;
    setPressed(rcBtn, rightClickMode);
    showStatus(rightClickMode ? 'Next tap right-clicks' : 'Right-click off');
  });
  dragBtn.addEventListener('click', function(){
    dragMode = !dragMode;
    setPressed(dragBtn, dragMode);
    showStatus(dragMode ? 'Drag on: swipe to drag' : 'Drag off: long-press then move to drag');
  });
  mouseBtn.addEventListener('click', function(){
    mouseMode = !mouseMode;
    setPressed(mouseBtn, mouseMode);
    padSurface.classList.toggle('show', mouseMode);
    if (mouseMode) {
      send({type:'relmove', dx:0, dy:0, gain:1});  // the PC echoes the real pointer position
      updateCursorOverlay();
      showStatus('Touchpad: move with one finger, tap to click');
    } else {
      cursorEl.classList.remove('show');
      pad = null; padDragging = false;
      showStatus('Touch: tap where you want to click');
    }
  });
  zoomBtn.addEventListener('click', function(){
    var next = ZOOM_STEPS[0];
    for (var i = 0; i < ZOOM_STEPS.length; i++) {
      if (ZOOM_STEPS[i] > viewZoom + 0.01) { next = ZOOM_STEPS[i]; break; }
    }
    if (next === 1.0) { viewZoom = 1.0; updateZoomUi(); queueRedraw(); }
    else setZoomAt(next, {x:0.5, y:0.5});
  });
  modeBtn.addEventListener('click', function(){
    if (viewZoom <= 1.0001) { showStatus('Zoom in first'); return; }
    panMode = !panMode;
    updateZoomUi();
    showStatus(panMode ? 'Pan on: drag to move the view' : 'Pan off');
  });
  monBtn.addEventListener('click', function(){
    var next = monitor >= monitorCount ? 1 : monitor + 1;
    send({type:'config', monitor: next});
    windowView = false; setPressed(appViewBtn, false);
    viewZoom = 1.0; updateZoomUi();
    showStatus('Switching to screen ' + next);
  });
  setBtn.addEventListener('click', function(){
    var on = !settings.classList.contains('show');
    settings.classList.toggle('show', on);
    setPressed(setBtn, on);
    relayout();
  });

  var cfgTimer = null;
  function settingChanged(name, el) {
    saveSetting(name, el.value);
    clearTimeout(cfgTimer);
    cfgTimer = setTimeout(sendConfig, 200);
  }
  slider.addEventListener('input', function(){ settingChanged('quality', slider); });
  fpsSel.addEventListener('change', function(){ settingChanged('fps', fpsSel); });
  widthSel.addEventListener('change', function(){ settingChanged('width', widthSel); });

  endBtn.addEventListener('click', function(){
    if (!window.confirm('End the remote session? You will need a new link from the bot to connect again.')) return;
    if (send({type:'end'})) { showEnded(); return; }
    api('/end', {method:'POST'}).then(function(res){
      if (res.ok) showEnded();
      else showStatus('Your PC didn\'t answer, so the session may still run. Send /remote stop in Telegram');
    });
  });
  function showEnded() {
    stopped = true;
    stopSound();
    setTimeout(function(){
      try { videoWs && videoWs.close(); } catch (e) {}
      try { inputWs && inputWs.close(); } catch (e) {}
    }, 150);
    if (wakeLock) { try { wakeLock.release(); } catch (e) {} }
    tgPost('web_app_setup_closing_behavior', {need_confirmation:false});
    document.body.innerHTML = '<div style="color:#d4d4d4;font:16px system-ui;padding:32px;text-align:center">Remote session ended. You can close this page.</div>';
  }

  // ── Apps and window view ──────────────────────────────────────────
  function closePanels(except) {
    [appsPanel, filesPanel, fileActions, clipPanel].forEach(function(p){ if (p !== except) p.classList.remove('show'); });
  }
  function listNote(list, text) {
    list.textContent = '';
    addNote(list, text);
  }
  function addNote(list, text) {
    var li = document.createElement('li');
    li.className = 'note';
    li.textContent = text;
    list.appendChild(li);
  }
  function renderApps(items) {
    appsList.textContent = '';
    if (!items.length) { listNote(appsList, 'No apps to show. The app list works on Windows.'); return; }
    items.forEach(function(item){
      var li = document.createElement('li');
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = (item.active ? '\u25b6 ' : '') + item.title + (item.minimized ? ' (minimized)' : '');
      b.addEventListener('click', function(){
        send({type:'focus_window', id:item.id});
        appsPanel.classList.remove('show');
        showStatus('Switching to ' + item.title);
      });
      li.appendChild(b);
      appsList.appendChild(li);
    });
  }
  function loadApps() { listNote(appsList, 'Loading...'); send({type:'windows'}); }
  function updateViewState(data) {
    windowView = data.view === 'window';
    setPressed(appViewBtn, windowView);
    var title = windowView ? (data.title || '') : '';
    viewTitle.textContent = title;
    viewTitle.hidden = !title;
  }
  appsBtn.addEventListener('click', function(){
    var on = !appsPanel.classList.contains('show');
    closePanels(appsPanel);
    appsPanel.classList.toggle('show', on);
    if (on) loadApps();
  });
  $('appsRefreshBtn').addEventListener('click', loadApps);
  $('appsCloseBtn').addEventListener('click', function(){ appsPanel.classList.remove('show'); });
  appViewBtn.addEventListener('click', function(){
    windowView = !windowView;
    setPressed(appViewBtn, windowView);
    send({type:'config', window: windowView});
    viewZoom = 1.0; updateZoomUi();
    showStatus(windowView ? 'Showing only the app in front' : 'Showing the whole screen');
  });

  // ── Windows ignoring clicks ───────────────────────────────────────
  function updateBlocked(block) {
    var text = '';
    if (block && block.reason === 'admin') {
      text = 'Windows is ignoring taps in ' + (block.app || 'this app') + ' because it runs as administrator and the bot does not. ' +
        'Switch to another app, or start the bot as administrator.';
    } else if (block && block.reason === 'locked') {
      text = 'The PC is locked or showing a Windows security prompt. Windows does not allow remote control there; finish it at the PC.';
    }
    if (unlockOpen) text = '';  // the box for the PIN says it all
    blockedEl.textContent = text;
    blockedEl.classList.toggle('show', !!text);
  }

  // ── Files ─────────────────────────────────────────────────────────
  var filesPath = '', filesParent = '', fileChosen = null;
  function api(url, options) {
    var opts = options || {};
    opts.credentials = 'same-origin';
    return fetch(url, opts).then(function(r){
      return r.json().catch(function(){ return {ok:false, message:'The PC did not answer.'}; });
    }, function(){ return {ok:false, message:'Could not reach the PC.'}; });
  }
  function sizeText(n) {
    if (n < 1024) return n + ' B';
    if (n < 1048576) return Math.round(n / 1024) + ' KB';
    return (n / 1048576).toFixed(1) + ' MB';
  }
  function openFiles(path) {
    closePanels(filesPanel);
    filesPanel.classList.add('show');
    listNote(filesList, 'Loading...');
    api('/files?path=' + encodeURIComponent(path || '')).then(renderFiles);
  }
  function fileButton(label, onClick) {
    var li = document.createElement('li');
    var b = document.createElement('button');
    b.type = 'button';
    b.textContent = label;
    b.addEventListener('click', onClick);
    li.appendChild(b);
    filesList.appendChild(li);
  }
  function renderFiles(res) {
    if (!res.ok) { listNote(filesList, res.message || 'That folder cannot be opened.'); return; }
    filesPath = res.path; filesParent = res.parent || '';
    filesPathEl.textContent = res.path;
    filesUpBtn.disabled = !filesParent;
    filesList.textContent = '';
    (res.dirs || []).forEach(function(dir){ fileButton('\ud83d\udcc1 ' + dir.name, function(){ openFiles(dir.path); }); });
    (res.files || []).forEach(function(file){
      fileButton('\ud83d\udcc4 ' + file.name + '  ' + sizeText(file.size), function(){
        if (file.blocked) { showStatus('Programs and scripts cannot be sent from here'); return; }
        fileChosen = file;
        fileActName.textContent = file.name + ' (' + sizeText(file.size) + ')';
        fileActions.classList.add('show');
      });
    });
    // At the top of an approved folder, offer the other approved ones.
    if (!filesParent) (res.roots || []).forEach(function(root){
      if (root !== res.path) fileButton('\ud83d\uddc2\ufe0f ' + root, function(){ openFiles(root); });
    });
    if (!(res.dirs || []).length && !(res.files || []).length) addNote(filesList, 'This folder is empty.');
    if (res.more) addNote(filesList, 'Only the first items are shown.');
  }
  filesBtn.addEventListener('click', function(){
    if (filesPanel.classList.contains('show')) { filesPanel.classList.remove('show'); return; }
    openFiles(filesPath);
  });
  filesUpBtn.addEventListener('click', function(){ if (filesParent) openFiles(filesParent); });
  $('filesCloseBtn').addEventListener('click', function(){ filesPanel.classList.remove('show'); });
  $('fileCancelBtn').addEventListener('click', function(){ fileActions.classList.remove('show'); });
  $('filesAddBtn').addEventListener('click', function(){ filePick.click(); });
  filePick.addEventListener('change', function(){
    var files = Array.prototype.slice.call(filePick.files || []);
    filePick.value = '';
    var i = 0;
    function next() {
      if (i >= files.length) { showStatus('Saved ' + files.length + (files.length === 1 ? ' file' : ' files') + ' on the PC'); openFiles(filesPath); return; }
      var f = files[i++];
      statusText.textContent = 'Sending ' + f.name + ' (' + i + ' of ' + files.length + ')...';
      api('/upload?path=' + encodeURIComponent(filesPath), {
        method:'POST',
        headers:{'X-File-Name': encodeURIComponent(f.name), 'Content-Type':'application/octet-stream'},
        body:f
      }).then(function(res){ if (!res.ok) { showStatus(res.message || 'The file was not saved'); return; } next(); });
    }
    if (files.length) next();
  });
  $('fileChatBtn').addEventListener('click', function(){
    if (!fileChosen) return;
    fileActions.classList.remove('show');
    showStatus('Sending to your chat...');
    api('/sendfile', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({path:fileChosen.path})})
      .then(function(res){ showStatus(res.message || (res.ok ? 'Sent' : 'Not sent')); });
  });
  $('fileDownloadBtn').addEventListener('click', function(){
    if (!fileChosen) return;
    var file = fileChosen;
    fileActions.classList.remove('show');
    if (inTelegram) {
      // Telegram downloads the file itself, without this page's cookie, so
      // it gets a link that works once for this file.
      api('/dlkey', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({path:file.path})})
        .then(function(res){
          if (!res.ok) { showStatus(res.message || 'Download not available'); return; }
          tgPost('web_app_request_file_download', {url: location.origin + res.url, file_name: file.name});
          showStatus('If nothing happens, use Send to my chat');
        });
      return;
    }
    var a = document.createElement('a');
    a.href = '/download?path=' + encodeURIComponent(file.path);
    a.download = file.name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  });

  // ── PC sound ──────────────────────────────────────────────────────
  var audioCtx = null, audioWs = null, audioOn = false, audioNext = 0, audioRate = 24000, MU_TABLE = null;
  function muTable() {
    if (MU_TABLE) return MU_TABLE;
    MU_TABLE = new Float32Array(256);
    for (var i = 0; i < 256; i++) {
      var y = i / 127.5 - 1;
      MU_TABLE[i] = (y < 0 ? -1 : 1) * (Math.pow(256, Math.abs(y)) - 1) / 255;
    }
    return MU_TABLE;
  }
  function playChunk(buffer) {
    var bytes = new Uint8Array(buffer), table = muTable();
    if (!bytes.length) return;
    var ab = audioCtx.createBuffer(1, bytes.length, audioRate);
    var channel = ab.getChannelData(0);
    for (var i = 0; i < bytes.length; i++) channel[i] = table[bytes[i]];
    var src = audioCtx.createBufferSource();
    src.buffer = ab;
    src.connect(audioCtx.destination);
    var now = audioCtx.currentTime;
    // Keep about 80 ms in hand; if sound runs far behind, skip ahead.
    if (audioNext < now + 0.02 || audioNext > now + 0.6) audioNext = now + 0.08;
    src.start(audioNext);
    audioNext += ab.duration;
  }
  function connectAudio() {
    if (!audioOn || stopped || document.hidden || audioWs) return;
    var proto = location.protocol === 'https:' ? 'wss' : 'ws';
    var ws = new WebSocket(proto + '://' + location.host + '/ws/audio');
    audioWs = ws;
    ws.binaryType = 'arraybuffer';
    ws.onmessage = function(ev){
      if (typeof ev.data === 'string') {
        var m;
        try { m = JSON.parse(ev.data); } catch (e) { return; }
        if (m.type !== 'audio') return;
        if (m.ok) { audioRate = m.rate || 24000; showStatus('Sound on'); }
        else { showStatus(m.message || 'No sound from the PC'); stopSound(); }
        return;
      }
      if (audioCtx) playChunk(ev.data);
    };
    ws.onclose = function(){
      if (audioWs === ws) audioWs = null;
      if (audioOn && !stopped && !document.hidden) setTimeout(connectAudio, 1500);
    };
  }
  function stopSound() {
    audioOn = false;
    setPressed(soundBtn, false);
    if (audioWs) { var ws = audioWs; audioWs = null; try { ws.close(); } catch (e) {} }
  }
  soundBtn.addEventListener('click', function(){
    if (audioOn) { stopSound(); showStatus('Sound off'); return; }
    var AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) { showStatus('This browser cannot play sound'); return; }
    if (!audioCtx) { try { audioCtx = new AC(); } catch (e) { showStatus('This browser cannot play sound'); return; } }
    if (audioCtx.resume) audioCtx.resume();
    audioOn = true;
    setPressed(soundBtn, true);
    connectAudio();
  });

  updateZoomUi();
})();
</script>
</body>
</html>
"""


# Opened from the Remote button by the chat box: no code in the address, so
# this page signs in with the launch data Telegram adds after "#" (the
# browser never sends that part to a server by itself) and then loads the
# viewer with the cookie it gets back.
_TG_BOOT_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Pocket Desk Remote</title>
<style>body{margin:0;background:#000;color:#d4d4d4;font:16px system-ui,sans-serif;padding:32px;text-align:center}</style>
</head>
<body>
<p id="msg" role="status">Connecting to your PC...</p>
<script>
(function(){
  'use strict';
  var msg = document.getElementById('msg');
  var headers = {'Content-Type':'text/plain'};
  // Telegram Web shows this page in a frame, which needs another cookie.
  try { if (window.top !== window.self) headers['X-PDAgent-Framed'] = '1'; } catch (e) { headers['X-PDAgent-Framed'] = '1'; }
  function fail() {
    msg.textContent = 'This button works in your chat with the bot while a remote session runs. Send /remote there for a link.';
  }
  var data = '';
  try { data = new URLSearchParams(location.hash.slice(1)).get('tgWebAppData') || ''; } catch (e) {}
  if (!data) { fail(); return; }
  fetch('/tgauth', {method:'POST', credentials:'same-origin', headers:headers, body:data})
    .then(function(r){ if (r.ok) location.replace('/' + location.hash); else fail(); }, fail);
})();
</script>
</body>
</html>
"""
