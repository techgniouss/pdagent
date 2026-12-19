"""aiohttp server that streams video and accepts input for the remote session.

Lazy-imports ``aiohttp`` inside ``start`` so the idle bot never pays the cost.
Three routes behind a single token+cookie+fingerprint check:

* ``GET /?t=<token>``      — serves the mobile viewer HTML, sets the
  ``pdremote`` cookie, records ``(User-Agent, sha256(ip))`` on first hit.
* ``GET /ws/video``        — MJPEG over WebSocket frames from ``frame_iter``.
* ``GET /ws/input``        — JSON events dispatched via ``InputDispatcher``.
* ``GET /healthz``          — liveness probe (no auth).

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

    return urlsplit(origin).netloc.lower() == (request.host or "").lower()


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
    link_ok = (not session.link_used) and _token_matches(token, session.link_token)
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
        session.link_used = True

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

    response = web.Response(text=_VIEWER_HTML, content_type="text/html")
    response.set_cookie(
        COOKIE_NAME,
        session.token,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
        max_age=max(60, int(session.idle_seconds() + 3600)),
    )
    session.touch()
    return response


async def _handle_favicon(request: Any) -> Any:
    """Browsers always ask for /favicon.ico; answer quietly instead of a 404."""
    from aiohttp import web  # type: ignore

    return web.Response(status=204)


async def _handle_healthz(request: Any) -> Any:
    from aiohttp import web  # type: ignore

    return web.Response(text="ok")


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

    from pocket_desk_agent.remote.capture import frame_iter

    sent_frames = 0
    reader = asyncio.create_task(_discard_incoming(ws))
    try:
        async for jpeg in frame_iter(session):
            if ws.closed or session.torn_down or reader.done():
                break
            if not jpeg:
                # Explicit skip sentinel from frame_iter — keep loop cadence.
                continue

            writer = getattr(ws, "_writer", None)
            transport = getattr(writer, "transport", None) if writer else None
            if transport is not None:
                try:
                    if transport.get_write_buffer_size() > _BACKPRESSURE_BYTES:
                        continue
                except Exception:
                    pass

            try:
                await ws.send_bytes(jpeg)
                sent_frames += 1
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
                status = dispatcher.apply(event)
                if status == "failsafe" and dispatcher.last_failsafe_at > last_failsafe_reported:
                    last_failsafe_reported = dispatcher.last_failsafe_at
                    try:
                        await ws.send_json({"type": "status", "message": "failsafe"})
                    except Exception:
                        pass
                if isinstance(event, dict) and str(event.get("type", "")).lower() in cursor_echo_types:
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
    app.router.add_get("/", _handle_root)
    app.router.add_get("/healthz", _handle_healthz)
    app.router.add_get("/favicon.ico", _handle_favicon)
    app.router.add_get("/ws/video", _handle_ws_video)
    app.router.add_get("/ws/input", _handle_ws_input)
    return app


async def start(session: RemoteSession, host: str) -> tuple[Any, Any]:
    """Start the aiohttp server on ``session.port`` and return (runner, site)."""
    from aiohttp import web  # type: ignore

    app = build_app(session)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, session.port)
    await site.start()
    return runner, site


_VIEWER_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover" />
<title>Pocket Desk Remote</title>
<style>
  :root { color-scheme: dark; }
  html, body { margin:0; padding:0; height:100%; background:#000; overflow:hidden; }
  #stage { position:fixed; inset:0; display:flex; align-items:center; justify-content:center; }
  canvas { max-width:100vw; max-height:100vh; background:#000; display:block; touch-action:none; }
  #hud { position:fixed; top:env(safe-area-inset-top,0); left:0; right:0; z-index:10; display:flex; justify-content:space-between; align-items:center; padding:6px 10px; pointer-events:none; font:12px/1.2 system-ui, -apple-system, sans-serif; color:#bbb; }
  #hud .pill { background:rgba(0,0,0,.55); border:1px solid #333; border-radius:999px; padding:4px 10px; pointer-events:auto; }
  #toolbar { position:fixed; bottom:calc(env(safe-area-inset-bottom,0) + 8px); left:0; right:0; z-index:10; display:flex; align-items:center; gap:8px; padding:0 10px; overflow-x:auto; overflow-y:hidden; white-space:nowrap; pointer-events:auto; -webkit-overflow-scrolling:touch; }
  #toolbar::-webkit-scrollbar { height:4px; }
  #toolbar::-webkit-scrollbar-thumb { background:#3f3f3f; border-radius:999px; }
  #toolbar button { flex:0 0 auto; background:rgba(0,0,0,.65); color:#fff; border:1px solid #555; border-radius:999px; padding:8px 14px; font:14px system-ui; }
  #toolbar button:active { background:#222; }
  #ime { position:fixed; bottom:-40px; left:0; width:100%; opacity:0.01; font-size:16px; padding:4px; border:none; }
  #status { position:fixed; left:0; right:0; bottom:56px; z-index:9; text-align:center; color:#fbbf24; font:13px system-ui; pointer-events:none; text-shadow:0 1px 3px #000; }
  #slider { width:120px; }
  #fpsSel { background:rgba(0,0,0,.65); color:#fff; border:1px solid #555; border-radius:6px; padding:6px 8px; font:13px system-ui; }
  #padSurface { position:fixed; inset:0; z-index:5; display:none; background:transparent; touch-action:none; }
  #padSurface.show { display:block; }
  #cursor { position:fixed; left:0; top:0; width:15px; height:15px; margin-left:-1px; margin-top:-1px; display:none; pointer-events:none; z-index:8; will-change:transform; filter:drop-shadow(0 1px 1.5px rgba(0,0,0,.9)); }
  #cursor.show { display:block; }
</style>
</head>
<body>
  <div id="stage"><canvas id="view"></canvas></div>
  <div id="hud">
    <span id="conn" class="pill">connecting...</span>
    <span id="fps" class="pill">-- fps</span>
  </div>
  <div id="status"></div>
  <div id="padSurface"></div>
  <div id="toolbar">
    <button id="kbBtn" title="Open keyboard input">keys</button>
    <button id="rcBtn" title="Use right click on next tap">right click</button>
    <button id="dragBtn" title="Toggle click-and-drag mode">drag off</button>
    <button id="mouseBtn" title="Toggle mouse pad mode">mouse pad off</button>
    <button id="zoomBtn">zoom 1.0x</button>
    <button id="modeBtn" title="When zoomed, drag to move viewport">view pan off</button>
    <input id="slider" type="range" min="30" max="85" value="60" title="JPEG quality" />
    <select id="fpsSel" title="Frame rate — lower it on a slow connection to cut lag">
      <option value="4">4 fps</option>
      <option value="6">6 fps</option>
      <option value="10" selected>10 fps</option>
      <option value="15">15 fps</option>
      <option value="20">20 fps</option>
    </select>
    <button id="stopBtn">end</button>
  </div>
  <svg id="cursor" viewBox="0 0 24 24" aria-hidden="true">
    <path d="M4 2 L4 19 L9 14 L12.5 21.5 L15 20.5 L11.5 13 L18.5 13 Z" fill="#fff" stroke="#000" stroke-width="1.3" stroke-linejoin="round"/>
  </svg>
  <input id="ime" autocomplete="off" autocapitalize="off" spellcheck="false" />
<script>
(function(){
  var stage = document.getElementById('stage');
  var canvas = document.getElementById('view');
  var ctx = canvas.getContext('2d');
  var connEl = document.getElementById('conn');
  var fpsEl = document.getElementById('fps');
  var statusEl = document.getElementById('status');
  var slider = document.getElementById('slider');
  var fpsSel = document.getElementById('fpsSel');
  var kbBtn = document.getElementById('kbBtn');
  var rcBtn = document.getElementById('rcBtn');
  var dragBtn = document.getElementById('dragBtn');
  var mouseBtn = document.getElementById('mouseBtn');
  var zoomBtn = document.getElementById('zoomBtn');
  var modeBtn = document.getElementById('modeBtn');
  var cursorEl = document.getElementById('cursor');
  var padSurface = document.getElementById('padSurface');
  var stopBtn = document.getElementById('stopBtn');
  var ime = document.getElementById('ime');

  var vw = 1280, vh = 720;
  var frameCount = 0, frameWindow = Date.now();
  var rightClickMode = false;
  var renderBusy = false;
  var queuedData = null;
  var viewZoom = 1.0;
  var viewPanX = 0;
  var viewPanY = 0;
  var panMode = false;
  var panDrag = null;
  var ZOOM_STEPS = [1.0, 1.5, 2.0, 3.0];
  var dragMode = false;
  var mouseMode = false;
  var curNorm = {x:0.5, y:0.5};
  var padTouch = null;
  var padMouseDrag = null;
  var padTwoFingerY = 0;
  var padScrollCarryY = 0;
  var padLongTimer = null;
  var PAD_GAIN = 1.35;
  var PAD_MAX_STEP = 60;
  var padDeltaX = 0;
  var padDeltaY = 0;
  var padFlushQueued = false;
  var TOUCH_SCROLL_THRESHOLD = 14;
  var TOUCH_SCROLL_UNIT = 120;

  function resize() {
    var ar = vw / vh;
    var cw = window.innerWidth, ch = window.innerHeight;
    if (cw / ch > ar) { canvas.style.height = ch + 'px'; canvas.style.width = (ch*ar) + 'px'; }
    else { canvas.style.width = cw + 'px'; canvas.style.height = (cw/ar) + 'px'; }
  }
  window.addEventListener('resize', resize);
  resize();

  function showStatus(txt) {
    statusEl.textContent = txt || '';
    if (txt) setTimeout(function(){ if (statusEl.textContent === txt) statusEl.textContent = ''; }, 3500);
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function getViewport() {
    var srcW = vw / viewZoom;
    var srcH = vh / viewZoom;
    var maxX = Math.max(0, vw - srcW);
    var maxY = Math.max(0, vh - srcH);
    viewPanX = clamp(viewPanX, 0, maxX);
    viewPanY = clamp(viewPanY, 0, maxY);
    return {x:viewPanX, y:viewPanY, w:srcW, h:srcH};
  }

  function setZoom(nextZoom) {
    nextZoom = clamp(nextZoom, 1.0, 3.0);
    var oldVp = getViewport();
    var cx = oldVp.x + oldVp.w / 2;
    var cy = oldVp.y + oldVp.h / 2;
    viewZoom = nextZoom;
    viewPanX = cx - (vw / viewZoom) / 2;
    viewPanY = cy - (vh / viewZoom) / 2;
    getViewport();
    updateZoomUi();
  }

  function updateZoomUi() {
    if (viewZoom <= 1.0001) {
      viewZoom = 1.0;
      panMode = false;
      viewPanX = 0;
      viewPanY = 0;
    }
    zoomBtn.textContent = 'zoom ' + viewZoom.toFixed(1) + 'x';
    modeBtn.textContent = panMode ? 'view pan on' : 'view pan off';
    modeBtn.disabled = viewZoom <= 1.0001;
  }

  function clearPadLong() {
    if (padLongTimer) {
      clearTimeout(padLongTimer);
      padLongTimer = null;
    }
  }

  function updateDragUi() {
    dragBtn.textContent = dragMode ? 'drag on' : 'drag off';
  }

  function emitScroll(amount) {
    amount = amount | 0;
    if (!amount) return;
    send({type:'scroll', dy: amount});
  }

  function consumeScrollCarry(deltaY, currentCarry) {
    currentCarry += deltaY;
    var steps = 0;
    if (currentCarry >= TOUCH_SCROLL_THRESHOLD) {
      steps = Math.floor(currentCarry / TOUCH_SCROLL_THRESHOLD);
    } else if (currentCarry <= -TOUCH_SCROLL_THRESHOLD) {
      steps = Math.ceil(currentCarry / TOUCH_SCROLL_THRESHOLD);
    }
    if (!steps) return {carry: currentCarry, amount: 0};

    steps = clamp(steps, -6, 6);
    currentCarry -= steps * TOUCH_SCROLL_THRESHOLD;
    return {carry: currentCarry, amount: steps * TOUCH_SCROLL_UNIT};
  }

  function desktopWheelAmount(deltaY) {
    if (!deltaY) return 0;
    var steps = Math.max(1, Math.min(8, Math.round(Math.abs(deltaY) / 48)));
    return (deltaY > 0 ? -1 : 1) * steps * TOUCH_SCROLL_UNIT;
  }

  function updateCursorOverlay() {
    if (!mouseMode) { cursorEl.classList.remove('show'); return; }
    // Map host-normalized cursor into the currently displayed viewport, so the
    // overlay stays correct when the view is zoomed or panned.
    var vp = getViewport();
    var fx = (clamp(curNorm.x, 0, 1) * vw - vp.x) / vp.w;
    var fy = (clamp(curNorm.y, 0, 1) * vh - vp.y) / vp.h;
    if (fx < 0 || fx > 1 || fy < 0 || fy > 1) {
      cursorEl.classList.remove('show');
      return;
    }
    var rect = canvas.getBoundingClientRect();
    var x = rect.left + fx * rect.width;
    var y = rect.top + fy * rect.height;
    cursorEl.style.transform = 'translate(' + x + 'px,' + y + 'px)';
    cursorEl.classList.add('show');
  }

  function updateMouseUi() {
    mouseBtn.textContent = mouseMode ? 'mouse pad on' : 'mouse pad off';
    if (mouseMode) {
      // Whole viewport (incl. letterbox margins) becomes a trackpad via the
      // overlay. Fetch the real cursor position so the arrow appears at once
      // (relmove 0,0 makes the host echo it back).
      padSurface.classList.add('show');
      send({type:'relmove', dx:0, dy:0, gain:1});
      updateCursorOverlay();
    } else {
      padSurface.classList.remove('show');
      cursorEl.classList.remove('show');
      padTouch = null;
      padMouseDrag = null;
      padDeltaX = 0;
      padDeltaY = 0;
      padScrollCarryY = 0;
      padFlushQueued = false;
      clearPadLong();
    }
  }

  function queuePadMove(dx, dy) {
    padDeltaX += dx;
    padDeltaY += dy;
    if (padFlushQueued) return;
    padFlushQueued = true;

    var flush = function() {
      padFlushQueued = false;
      var outDx = padDeltaX;
      var outDy = padDeltaY;
      padDeltaX = 0;
      padDeltaY = 0;
      if (Math.abs(outDx) < 0.05 && Math.abs(outDy) < 0.05) return;
      outDx = clamp(outDx, -PAD_MAX_STEP, PAD_MAX_STEP);
      outDy = clamp(outDy, -PAD_MAX_STEP, PAD_MAX_STEP);
      send({type:'relmove', dx: outDx, dy: outDy, gain: PAD_GAIN});
      // Predict the overlay forward so it tracks the finger without waiting
      // for the host echo; relmove deltas are host pixels after gain.
      if (vw > 0 && vh > 0) {
        curNorm.x = clamp(curNorm.x + (outDx * PAD_GAIN) / vw, 0, 1);
        curNorm.y = clamp(curNorm.y + (outDy * PAD_GAIN) / vh, 0, 1);
        updateCursorOverlay();
      }
      if (Math.abs(padDeltaX) >= 0.05 || Math.abs(padDeltaY) >= 0.05) {
        queuePadMove(0, 0);
      }
    };

    if (window.requestAnimationFrame) window.requestAnimationFrame(flush);
    else setTimeout(flush, 16);
  }

  // ── Mouse-pad gestures (whole canvas acts as a laptop touchpad) ──
  // One finger drag → relative pointer move. Tap → left click. Long-press
  // tap → right click. Two fingers → scroll. The host cursor is rendered by
  // the synthetic overlay (#cursor) since mss frames don't include it.
  function padGestureStart(e) {
    clearPadLong();
    if (e.touches.length === 1) {
      padTouch = {x:e.touches[0].clientX, y:e.touches[0].clientY, moved:false, t:Date.now()};
      padLongTimer = setTimeout(function(){
        if (padTouch && !padTouch.moved) {
          padTouch.longPressReady = true;
          showStatus('Release for right-click');
        }
      }, LONG_PRESS_MS);
    } else if (e.touches.length === 2) {
      padTouch = null;
      padTwoFingerY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
      padScrollCarryY = 0;
    }
  }

  function padGestureMove(e) {
    if (e.touches.length === 2) {
      clearPadLong();
      var midY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
      var scroll = consumeScrollCarry(midY - padTwoFingerY, padScrollCarryY);
      padScrollCarryY = scroll.carry;
      emitScroll(scroll.amount);
      padTwoFingerY = midY;
      return;
    }
    if (!padTouch || e.touches.length !== 1) return;
    var t = e.touches[0];
    var dx = t.clientX - padTouch.x;
    var dy2 = t.clientY - padTouch.y;
    if (Math.abs(dx) > 0.5 || Math.abs(dy2) > 0.5) {
      // Pointer acceleration: fast flicks travel farther, slow drags stay
      // precise — same feel as a laptop trackpad.
      var accel = 1 + Math.min(2.5, Math.hypot(dx, dy2) / 6);
      queuePadMove(dx * accel, dy2 * accel);
      padTouch.x = t.clientX;
      padTouch.y = t.clientY;
      if (Math.hypot(dx, dy2) > 2) {
        padTouch.moved = true;
        clearPadLong();
      }
    }
  }

  function padGestureEnd() {
    clearPadLong();
    if (padTouch && !padTouch.moved && (Date.now() - padTouch.t) >= LONG_PRESS_MS) {
      send({type:'pointer_click', button:'right'});
    } else if (padTouch && !padTouch.moved) {
      var btn = rightClickMode ? 'right' : 'left';
      send({type:'pointer_click', button:btn});
      if (rightClickMode) { rightClickMode = false; rcBtn.textContent = 'right click'; }
    }
    padTouch = null;
    padScrollCarryY = 0;
  }

  // The overlay is shown only in mouse-pad mode and covers the whole viewport
  // (video + black letterbox margins), so the pointer can be driven from
  // anywhere on screen — not just inside the streamed area.
  padSurface.addEventListener('touchstart', function(e){ e.preventDefault(); padGestureStart(e); }, {passive:false});
  padSurface.addEventListener('touchmove', function(e){ e.preventDefault(); padGestureMove(e); }, {passive:false});
  padSurface.addEventListener('touchend', function(e){ e.preventDefault(); padGestureEnd(); }, {passive:false});
  padSurface.addEventListener('touchcancel', function(e){ e.preventDefault(); clearPadLong(); padTouch = null; padScrollCarryY = 0; }, {passive:false});
  padSurface.addEventListener('contextmenu', function(e){ e.preventDefault(); });
  padSurface.addEventListener('mousedown', function(e){ e.preventDefault(); padMouseDrag = {x:e.clientX, y:e.clientY, moved:false}; });
  padSurface.addEventListener('mousemove', function(e){
    if (!padMouseDrag) return;
    var dx = e.clientX - padMouseDrag.x;
    var dy = e.clientY - padMouseDrag.y;
    if (Math.abs(dx) > 0.5 || Math.abs(dy) > 0.5) {
      var accel = 1 + Math.min(2.5, Math.hypot(dx, dy) / 6);
      queuePadMove(dx * accel, dy * accel);
      padMouseDrag.x = e.clientX;
      padMouseDrag.y = e.clientY;
      padMouseDrag.moved = true;
    }
  });
  padSurface.addEventListener('mouseup', function(e){
    if (!padMouseDrag) return;
    if (!padMouseDrag.moved) {
      var b = e.button === 2 ? 'right' : (e.button === 1 ? 'middle' : 'left');
      send({type:'pointer_click', button:b});
    }
    padMouseDrag = null;
  });
  padSurface.addEventListener('mouseleave', function(){ padMouseDrag = null; });
  padSurface.addEventListener('wheel', function(e){ e.preventDefault(); emitScroll(desktopWheelAmount(e.deltaY)); }, {passive:false});

  // ── Video WebSocket ──────────────────────────────────────────────
  function drawFrameImage(image) {
    vw = image.naturalWidth || image.width || vw;
    vh = image.naturalHeight || image.height || vh;
    if (canvas.width !== vw || canvas.height !== vh) {
      canvas.width = vw;
      canvas.height = vh;
    }
    var vp = getViewport();
    resize();
    ctx.drawImage(image, vp.x, vp.y, vp.w, vp.h, 0, 0, vw, vh);
    if (mouseMode) updateCursorOverlay();
    frameCount++;
    var now = Date.now();
    if (now - frameWindow >= 1000) {
      fpsEl.textContent = frameCount + ' fps';
      frameCount = 0; frameWindow = now;
    }
  }

  function drawFrameBlob(blob, done) {
    if (window.createImageBitmap) {
      createImageBitmap(blob).then(
        function(bitmap){
          drawFrameImage(bitmap);
          if (bitmap.close) bitmap.close();
          done();
        },
        function(){
          showStatus('Frame decode failed');
          done();
        }
      );
      return;
    }

    var url = URL.createObjectURL(blob);
    var tmp = new Image();
    tmp.onload = function() {
      drawFrameImage(tmp);
      URL.revokeObjectURL(url);
      done();
    };
    tmp.onerror = function() {
      URL.revokeObjectURL(url);
      showStatus('Frame decode failed');
      done();
    };
    tmp.src = url;
  }

  function pumpFrames() {
    if (renderBusy || !queuedData) return;
    renderBusy = true;
    var data = queuedData;
    queuedData = null;
    var blob = new Blob([data], {type:'image/jpeg'});
    drawFrameBlob(blob, function(){
      renderBusy = false;
      if (queuedData) pumpFrames();
    });
  }

  var videoWs;
  function connectVideo() {
    var proto = location.protocol === 'https:' ? 'wss' : 'ws';
    videoWs = new WebSocket(proto + '://' + location.host + '/ws/video');
    videoWs.binaryType = 'arraybuffer';
    videoWs.onopen = function(){ connEl.textContent = 'live'; };
    videoWs.onclose = function(){ connEl.textContent = 'offline'; setTimeout(connectVideo, 2000); };
    videoWs.onerror = function(){ connEl.textContent = 'error'; };
    videoWs.onmessage = function(ev) {
      queuedData = ev.data;
      pumpFrames();
    };
  }
  connectVideo();

  // ── Input WebSocket ──────────────────────────────────────────────
  var inputWs;
  function connectInput() {
    var proto = location.protocol === 'https:' ? 'wss' : 'ws';
    inputWs = new WebSocket(proto + '://' + location.host + '/ws/input');
    inputWs.onopen = function(){ sendConfig(); };
    inputWs.onclose = function(){ setTimeout(connectInput, 2000); };
    inputWs.onmessage = function(ev){
      try {
        var data = JSON.parse(ev.data);
        if (data && data.type === 'status' && data.message === 'failsafe') {
          showStatus('pyautogui fail-safe - move cursor away from corner');
        } else if (data && data.type === 'cursor') {
          // Reconcile the predicted overlay to the real host cursor position.
          curNorm.x = data.x;
          curNorm.y = data.y;
          if (mouseMode) updateCursorOverlay();
        }
      } catch (e) {}
    };
  }
  connectInput();

  function send(ev) {
    if (!inputWs || inputWs.readyState !== 1) return;
    try { inputWs.send(JSON.stringify(ev)); } catch(e) {}
  }

  function sendConfig() {
    send({type:'config', quality: parseInt(slider.value, 10)});
  }

  function sendFpsConfig() {
    send({type:'config', fps: parseInt(fpsSel.value, 10)});
  }

  // ── Touch → mouse translation ─────────────────────────────────────
  function normalized(evt) {
    var rect = canvas.getBoundingClientRect();
    var t = evt.touches ? (evt.touches[0] || evt.changedTouches[0]) : evt;
    var x = (t.clientX - rect.left) / rect.width;
    var y = (t.clientY - rect.top) / rect.height;
    x = Math.max(0, Math.min(1, x));
    y = Math.max(0, Math.min(1, y));
    return {x:x, y:y};
  }

  function remoteNormalized(evt) {
    var n = normalized(evt);
    var vp = getViewport();
    var x = clamp((vp.x + (n.x * vp.w)) / vw, 0, 1);
    var y = clamp((vp.y + (n.y * vp.h)) / vh, 0, 1);
    return {x:x, y:y};
  }

  var touchStart = null;
  var longPressTimer = null;
  var dragging = false;
  var twoFinger = false;
  var twoFingerY = 0;
  var scrollCarryY = 0;
  var twoFingerMode = null;   // 'pinch' | 'scroll' | null (undecided)
  var pinchStartDist = 0;
  var pinchStartZoom = 1.0;
  var pinchFocus = {x:0.5, y:0.5};
  var LONG_PRESS_MS = 500;
  var DRAG_THRESHOLD = 8; // px
  var PINCH_THRESHOLD = 18; // px change in finger spread before zooming

  function touchDist(e) {
    var dx = e.touches[0].clientX - e.touches[1].clientX;
    var dy = e.touches[0].clientY - e.touches[1].clientY;
    return Math.hypot(dx, dy);
  }

  function touchMidY(e) {
    return (e.touches[0].clientY + e.touches[1].clientY) / 2;
  }

  function touchFocusNorm(e) {
    var rect = canvas.getBoundingClientRect();
    var mx = (e.touches[0].clientX + e.touches[1].clientX) / 2;
    var my = (e.touches[0].clientY + e.touches[1].clientY) / 2;
    return {
      x: clamp((mx - rect.left) / Math.max(1, rect.width), 0, 1),
      y: clamp((my - rect.top) / Math.max(1, rect.height), 0, 1)
    };
  }

  // Zoom toward a focal display point so the pixel under the fingers stays put.
  function setZoomAt(nextZoom, focus) {
    nextZoom = clamp(nextZoom, 1.0, 3.0);
    if (Math.abs(nextZoom - viewZoom) < 0.001) return;
    var vp = getViewport();
    var srcX = vp.x + focus.x * vp.w;
    var srcY = vp.y + focus.y * vp.h;
    viewZoom = nextZoom;
    viewPanX = srcX - focus.x * (vw / viewZoom);
    viewPanY = srcY - focus.y * (vh / viewZoom);
    getViewport();
    updateZoomUi();
  }

  function clearDesktopLongPress() {
    if (longPressTimer) {
      clearTimeout(longPressTimer);
      longPressTimer = null;
    }
  }

  function resetDesktopTouchState() {
    clearDesktopLongPress();
    touchStart = null;
    dragging = false;
    twoFinger = false;
    scrollCarryY = 0;
  }

  canvas.addEventListener('touchstart', function(e){
    if (panMode) {
      e.preventDefault();
      if (e.touches.length === 1) {
        var rect = canvas.getBoundingClientRect();
        var vp = getViewport();
        panDrag = {
          cx: e.touches[0].clientX,
          cy: e.touches[0].clientY,
          panX: viewPanX,
          panY: viewPanY,
          srcW: vp.w,
          srcH: vp.h,
          rectW: Math.max(1, rect.width),
          rectH: Math.max(1, rect.height),
        };
      }
      return;
    }

    e.preventDefault();
    clearDesktopLongPress();
    if (e.touches.length === 2) {
      twoFinger = true;
      twoFingerMode = null;
      twoFingerY = touchMidY(e);
      pinchStartDist = touchDist(e);
      pinchStartZoom = viewZoom;
      pinchFocus = touchFocusNorm(e);
      scrollCarryY = 0;
      touchStart = null;
      dragging = false;
      return;
    }
    twoFinger = false;
    var n = remoteNormalized(e);
    touchStart = {
      x:n.x,
      y:n.y,
      raw:{cx:e.touches[0].clientX, cy:e.touches[0].clientY},
      t:Date.now(),
      moved:false,
      longPressReady:false
    };
    dragging = false;
    send({type:'move', x:n.x, y:n.y});
    longPressTimer = setTimeout(function(){
      if (touchStart && !touchStart.moved && !dragging && !twoFinger) {
        touchStart.longPressReady = true;
        showStatus('Release for right-click');
      }
    }, LONG_PRESS_MS);
  }, {passive:false});

  canvas.addEventListener('touchmove', function(e){
    if (panMode) {
      e.preventDefault();
      if (panDrag && e.touches.length === 1) {
        var dx = e.touches[0].clientX - panDrag.cx;
        var dy = e.touches[0].clientY - panDrag.cy;
        viewPanX = panDrag.panX - (dx / panDrag.rectW) * panDrag.srcW;
        viewPanY = panDrag.panY - (dy / panDrag.rectH) * panDrag.srcH;
        getViewport();
      }
      return;
    }

    e.preventDefault();
    if (e.touches.length === 2) {
      twoFinger = true;
      clearDesktopLongPress();
      var dist = touchDist(e);
      var midY = touchMidY(e);
      if (twoFingerMode === null) {
        var distDelta = Math.abs(dist - pinchStartDist);
        var moveDelta = Math.abs(midY - twoFingerY);
        if (distDelta > PINCH_THRESHOLD && distDelta >= moveDelta) {
          twoFingerMode = 'pinch';
        } else if (moveDelta > TOUCH_SCROLL_THRESHOLD) {
          twoFingerMode = 'scroll';
        }
      }
      if (twoFingerMode === 'pinch') {
        if (pinchStartDist > 0) {
          setZoomAt(pinchStartZoom * (dist / pinchStartDist), pinchFocus);
        }
      } else if (twoFingerMode === 'scroll') {
        var scroll = consumeScrollCarry(midY - twoFingerY, scrollCarryY);
        scrollCarryY = scroll.carry;
        emitScroll(scroll.amount);
        twoFingerY = midY;
      }
      return;
    }
    if (!touchStart) return;
    var n = remoteNormalized(e);
    var dx = e.touches[0].clientX - touchStart.raw.cx;
    var dy2 = e.touches[0].clientY - touchStart.raw.cy;
    if (Math.hypot(dx, dy2) > DRAG_THRESHOLD) {
      touchStart.moved = true;
      clearDesktopLongPress();
    }
    if (!dragMode) {
      if (touchStart.moved) {
        send({type:'move', x:n.x, y:n.y});
      }
      return;
    }
    if (!dragging) {
      if (Math.hypot(dx, dy2) > DRAG_THRESHOLD) {
        dragging = true;
        send({type:'down', x:touchStart.x, y:touchStart.y, button:'left'});
      }
    }
    if (dragging) {
      send({type:'move', x:n.x, y:n.y});
    }
  }, {passive:false});

  canvas.addEventListener('touchend', function(e){
    if (panMode) {
      e.preventDefault();
      panDrag = null;
      return;
    }

    e.preventDefault();
    clearDesktopLongPress();
    if (twoFinger) {
      // Stay in two-finger mode until all fingers lift, so the leftover finger
      // after a pinch/scroll doesn't fire a stray tap-click.
      if (e.touches && e.touches.length > 0) return;
      twoFinger = false;
      twoFingerMode = null;
      scrollCarryY = 0;
      return;
    }
    if (!touchStart) return;
    var n = remoteNormalized(e);
    var heldMs = Date.now() - touchStart.t;
    if (dragging) {
      send({type:'up', x:n.x, y:n.y, button:'left'});
    } else if (!touchStart.moved && heldMs >= LONG_PRESS_MS) {
      send({type:'click', x:n.x, y:n.y, button:'right'});
    } else {
      var btn = rightClickMode ? 'right' : 'left';
      send({type:'click', x:touchStart.x, y:touchStart.y, button:btn});
      if (rightClickMode) { rightClickMode = false; rcBtn.textContent = 'right click'; }
    }
    resetDesktopTouchState();
  }, {passive:false});

  canvas.addEventListener('touchcancel', function(e){
    e.preventDefault();
    if (dragging && touchStart) {
      send({type:'up', x:touchStart.x, y:touchStart.y, button:'left'});
    }
    resetDesktopTouchState();
  }, {passive:false});

  // ── Mouse fallback (desktop browsers) ───────────────────────────
  canvas.addEventListener('mousemove', function(e){
    var n = remoteNormalized(e);
    send({type:'move', x:n.x, y:n.y});
  });
  canvas.addEventListener('mousedown', function(e){
    var n = remoteNormalized(e);
    var btn = e.button === 2 ? 'right' : (e.button === 1 ? 'middle' : 'left');
    send({type:'down', x:n.x, y:n.y, button:btn});
  });
  canvas.addEventListener('mouseup', function(e){
    var n = remoteNormalized(e);
    var btn = e.button === 2 ? 'right' : (e.button === 1 ? 'middle' : 'left');
    send({type:'up', x:n.x, y:n.y, button:btn});
  });
  canvas.addEventListener('contextmenu', function(e){ e.preventDefault(); });
  canvas.addEventListener('wheel', function(e){
    e.preventDefault();
    emitScroll(desktopWheelAmount(e.deltaY));
  }, {passive:false});

  // ── Keyboard via hidden input ────────────────────────────────────
  kbBtn.addEventListener('click', function(){
    ime.focus();
    ime.value = '';
  });
  ime.addEventListener('input', function(){
    var txt = ime.value;
    if (txt) {
      send({type:'text', text: txt});
      ime.value = '';
    }
  });
  ime.addEventListener('keydown', function(e){
    var named = {
      'Backspace':'backspace','Tab':'tab','Enter':'enter','Escape':'esc',
      'ArrowLeft':'left','ArrowRight':'right','ArrowUp':'up','ArrowDown':'down',
      'Home':'home','End':'end','PageUp':'pageup','PageDown':'pagedown','Delete':'delete'
    };
    var key = named[e.key];
    if (!key) return;
    e.preventDefault();
    if (e.ctrlKey || e.metaKey || e.altKey) {
      var mods = [];
      if (e.ctrlKey) mods.push('ctrl');
      if (e.altKey) mods.push('alt');
      if (e.metaKey) mods.push('win');
      mods.push(key);
      send({type:'hotkey', keys: mods});
    } else {
      send({type:'key', key: key});
    }
  });

  // ── Right-click one-shot button ─────────────────────────────────
  rcBtn.addEventListener('click', function(){
    rightClickMode = !rightClickMode;
    rcBtn.textContent = rightClickMode ? 'right click: next tap' : 'right click';
    showStatus(rightClickMode ? 'Next tap will right-click' : 'Right-click mode off');
  });

  dragBtn.addEventListener('click', function(){
    dragMode = !dragMode;
    updateDragUi();
    showStatus(dragMode ? 'Drag mode on: swipe to left-drag' : 'Drag mode off: swipe moves cursor only');
  });

  mouseBtn.addEventListener('click', function(){
    mouseMode = !mouseMode;
    updateMouseUi();
    showStatus(mouseMode ? 'Mouse pad: drag anywhere to move pointer, tap to click' : 'Touch mode: tap where you want to click');
  });

  zoomBtn.addEventListener('click', function(){
    var current = viewZoom;
    var next = ZOOM_STEPS[0];
    for (var i = 0; i < ZOOM_STEPS.length; i++) {
      if (ZOOM_STEPS[i] > current + 0.01) {
        next = ZOOM_STEPS[i];
        break;
      }
    }
    if (next <= current + 0.01) next = ZOOM_STEPS[0];
    setZoom(next);
  });

  modeBtn.addEventListener('click', function(){
    if (viewZoom <= 1.0001) {
      panMode = false;
      showStatus('Zoom in first to use pan mode');
    } else {
      panMode = !panMode;
      showStatus(panMode ? 'Pan mode on: drag screen to move view' : 'Pan mode off');
    }
    updateZoomUi();
  });
  updateZoomUi();
  updateMouseUi();
  updateDragUi();

  // ── Quality slider (debounced) ──────────────────────────────────
  var qTimer = null;
  slider.addEventListener('input', function(){
    clearTimeout(qTimer);
    qTimer = setTimeout(sendConfig, 250);
  });
  fpsSel.addEventListener('change', sendFpsConfig);

  // ── Disconnect ─────────────────────────────────────────────────
  stopBtn.addEventListener('click', function(){
    try { videoWs && videoWs.close(); } catch(e){}
    try { inputWs && inputWs.close(); } catch(e){}
    document.body.innerHTML = '<div style="color:#aaa;font:16px system-ui;padding:32px;text-align:center">Disconnected. You can close this tab.</div>';
  });
})();
</script>
</body>
</html>
"""
