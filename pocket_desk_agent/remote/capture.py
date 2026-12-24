"""JPEG frame generator for the live remote-desktop stream.

Captures the chosen monitor at a tunable FPS, downscales to
``session.max_width``, encodes as JPEG, and emits bytes.

Unchanged frames are skipped before any image work: the raw screen bytes are
hashed with xxhash (about a millisecond for a 1080p frame), so even a
one-pixel change such as a blinking text cursor or a typed letter is sent at
once. An earlier 64x64 thumbnail hash averaged small changes away, so typing
often showed up only at the next keyframe. A periodic keyframe keeps the link
alive and lets a reconnecting viewer recover.

After the first whole picture, a frame carries only the parts that changed
(``FrameStream``; format next to ``PATCH_MAGIC``), so typing or a blinking
cursor costs a few KB instead of a whole screen. When much changes at once a
whole picture is sent instead. Window view crops the picture to the app in
front, and ``REMOTE_CAPTURE=dxcam`` uses Windows' faster Desktop Duplication
when that optional library is installed.

All heavy imports (mss, PIL, xxhash) happen inside the generator body so
that importing this module costs nothing.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from typing import Any, AsyncIterator, Optional

from pocket_desk_agent.remote.session import RemoteSession

logger = logging.getLogger(__name__)

_KEYFRAME_INTERVAL_SECS = 5.0


def _try_import_mss():
    try:
        import mss  # type: ignore

        return mss
    except Exception:
        return None


def _new_mss(mss_module):
    """An mss capture object; mss 10.2 renamed ``mss.mss()`` to ``mss.MSS()``."""
    return (getattr(mss_module, "MSS", None) or mss_module.mss)()


class _PlainHasher:
    """Stands in for xxhash when it isn't there or Windows blocks its file."""

    @staticmethod
    def xxh64_intdigest(data: bytes) -> int:
        import hashlib

        return int.from_bytes(hashlib.blake2b(data, digest_size=8).digest(), "big")


def _load_hasher() -> Any:
    try:
        import xxhash  # type: ignore

        return xxhash
    except Exception as exc:
        logger.info("[remote] xxhash unavailable, using a slower built-in one: %s", exc)
        return _PlainHasher


# ── Why there is no picture ─────────────────────────────────────────────
LOCKED_TEXT = (
    "The PC is locked or shows a Windows permission prompt, so its screen can't be seen from here. "
    "Unlock it at the PC and the picture comes back by itself."
)
BLACK_TEXT = (
    "The PC is sending a black picture. Its screen may be off or asleep, or a Windows Remote Desktop "
    "window to it was closed. Wake the screen at the PC, or try the Screen button if it has two."
)
MISSING_TEXT = (
    "A part the bot needs to take the picture ({part}) is missing or blocked on the PC. "
    "On the PC run: python -m pip install --upgrade --force-reinstall {part}\n"
    "Then send /restart and /remote. If it stays, Windows Security or Smart App Control may be blocking it."
)
FAILED_TEXT = (
    "Windows doesn't let the bot see the screen. This happens when nobody is signed in at the PC, "
    "its screen is off, or the bot was started from a service or another session. "
    "Sign in at the PC, run: pdagent restart, then send /remote again."
)
# A picture whose brightest point is darker than this shows nothing.
_BLACK_LEVEL = 8


def _is_locked() -> bool:
    from pocket_desk_agent.remote import winstate

    block = winstate.input_block()
    return block is not None and block.get("reason") == "locked"


def problem_from_error(exc: BaseException) -> str:
    if isinstance(exc, ImportError):
        name = (getattr(exc, "name", None) or "").split(".")[0]
        # The pyautogui fallback only runs when mss couldn't take the picture.
        part = {"PIL": "pillow", "pyautogui": "mss"}.get(name, "pillow" if "imaging" in str(exc).lower() else "mss")
        return LOCKED_TEXT if _is_locked() else MISSING_TEXT.format(part=part)
    return LOCKED_TEXT if _is_locked() else FAILED_TEXT


def is_black(image) -> bool:
    try:
        return max(high for _low, high in image.convert("RGB").getextrema()) <= _BLACK_LEVEL
    except Exception:
        return False


def check_screen(session: RemoteSession) -> str:
    """Take one picture; "" when it shows something, else what's wrong. Blocking."""
    try:
        image = grab_screen(_try_import_mss(), session).image()
        _jpeg(scale_image(image, 640), 50)
    except Exception as exc:
        logger.warning("[remote] screen check failed: %s: %s", type(exc).__name__, exc)
        return problem_from_error(exc)
    if is_black(image):
        return LOCKED_TEXT if _is_locked() else BLACK_TEXT
    return ""


class Grab:
    """One captured frame: raw bytes for hashing and a lazily built PIL image."""

    def __init__(self, raw: bytes, size: tuple[int, int], decoder: str, image: Any = None) -> None:
        self.raw = raw
        self.size = size
        self._decoder = decoder
        self._image = image

    def image(self):
        if self._image is None:
            from PIL import Image  # type: ignore

            self._image = Image.frombytes("RGB", self.size, self.raw, "raw", self._decoder)
        return self._image


_dxcam_state: dict[str, Any] = {"camera": None, "failed": False, "last": None}


def _dxcam_grab(region: tuple[int, int, int, int]) -> Optional["Grab"]:
    """Grab ``region`` (left, top, width, height on the primary screen) with dxcam.

    dxcam uses Windows' Desktop Duplication, which is faster than mss's
    BitBlt and only hands out a picture when the screen changed. It is an
    optional extra (``REMOTE_CAPTURE=dxcam``); any failure turns it off for
    the rest of the run and mss takes over.
    """
    if _dxcam_state["failed"]:
        return None
    try:
        camera = _dxcam_state["camera"]
        if camera is None:
            import dxcam  # type: ignore

            camera = dxcam.create(output_color="RGB")
            if camera is None:
                raise RuntimeError("dxcam found no screen")
            _dxcam_state["camera"] = camera
        left, top, width, height = region
        box = (left, top, left + width, top + height)
        frame = camera.grab(region=box)
        if frame is None:
            # Nothing changed since the last grab: reuse that picture.
            last = _dxcam_state["last"]
            if last is not None and last[0] == box:
                return last[1]
            return None
        grab = Grab(frame.tobytes(), (int(frame.shape[1]), int(frame.shape[0])), "RGB")
        _dxcam_state["last"] = (box, grab)
        return grab
    except Exception as exc:
        logger.info("[remote] dxcam capture unavailable, using mss: %s", exc)
        _dxcam_state["failed"] = True
        return None


def _window_region(session: RemoteSession, virtual: dict) -> Optional[tuple[tuple[int, int, int, int], str]]:
    """The app in front, cut to the screens, when window view is on."""
    if not session.window_mode:
        return None
    from pocket_desk_agent.remote import winstate

    front = winstate.foreground_window()
    if not front:
        return None
    bounds = (int(virtual["left"]), int(virtual["top"]), int(virtual["width"]), int(virtual["height"]))
    rect = winstate.clip_rect(front[1], bounds)
    if rect is None:
        return None
    return rect, front[2]


def grab_screen(mss_module, session: RemoteSession) -> Grab:
    """Grab ``session.monitor_index`` (or the app in front) and record what was shown.

    mss grabs via a raw BitBlt call and is measurably faster per frame than
    pyautogui.screenshot(); fall back to pyautogui when mss is unavailable
    or a grab fails (that fallback only sees the primary monitor).
    """
    mss_error: Optional[Exception] = None
    if mss_module is not None:
        try:
            # A fresh mss() per grab avoids sharing capture state across
            # worker threads; asyncio.to_thread may use a different thread.
            with _new_mss(mss_module) as sct:
                monitors = sct.monitors  # [0] is all monitors combined
                count = max(1, len(monitors) - 1)
                index = min(max(1, int(session.monitor_index or 1)), count)
                monitor = monitors[index] if len(monitors) > 1 else monitors[0]
                session.monitor_count = count
                session.monitor_index = index
                session.monitor_rect = (
                    int(monitor["left"]),
                    int(monitor["top"]),
                    int(monitor["width"]),
                    int(monitor["height"]),
                )
                rect = session.monitor_rect
                title = ""
                window = _window_region(session, monitors[0])
                if window is not None:
                    rect, title = window
                session.capture_rect = rect if window is not None else None
                session.capture_title = title
                if _use_dxcam() and rect[0] >= 0 and rect[1] >= 0 and _on_primary(monitors, rect):
                    grab = _dxcam_grab(rect)
                    if grab is not None:
                        return grab
                region = {"left": rect[0], "top": rect[1], "width": rect[2], "height": rect[3]}
                raw = sct.grab(monitor if window is None else region)
                return Grab(bytes(raw.bgra), tuple(raw.size), "BGRX")
        except Exception as exc:
            mss_error = exc
            logger.debug("[remote] mss grab failed, using pyautogui: %s", exc)

    try:
        import pyautogui  # type: ignore
    except Exception:
        if mss_error is not None:
            raise mss_error  # the real reason, not the missing fallback
        raise
    image = pyautogui.screenshot().convert("RGB")
    session.monitor_count = 1
    session.monitor_index = 1
    session.monitor_rect = None
    session.capture_rect = None
    session.capture_title = ""
    return Grab(image.tobytes(), image.size, "RGB", image=image)


def _use_dxcam() -> bool:
    import sys

    from pocket_desk_agent.config import Config

    return sys.platform == "win32" and Config.REMOTE_CAPTURE == "dxcam" and not _dxcam_state["failed"]


def _on_primary(monitors: list, rect: tuple[int, int, int, int]) -> bool:
    """dxcam's default output is the primary screen, the one at (0, 0)."""
    for monitor in monitors[1:]:
        if int(monitor["left"]) == 0 and int(monitor["top"]) == 0:
            return rect[0] + rect[2] <= int(monitor["width"]) and rect[1] + rect[3] <= int(monitor["height"])
    return False


def scale_image(image, max_width: int):
    from PIL import Image  # type: ignore

    width, height = image.size
    if width > max_width:
        ratio = max_width / float(width)
        new_size = (max_width, max(1, int(height * ratio)))
        # reducing_gap does a fast integer pre-shrink before the filter,
        # which keeps text sharper than plain BILINEAR at the same cost.
        image = image.resize(new_size, Image.BILINEAR, reducing_gap=2.0)
    return image


def _jpeg(image, quality: int) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=False)
    return buffer.getvalue()


def encode_jpeg(image, quality: int, max_width: int) -> bytes:
    return _jpeg(scale_image(image, max_width), quality)


def make_frame(session: RemoteSession, mss_module, xxhash_module, last_hash: Optional[int], force: bool) -> tuple[bytes, Optional[int]]:
    """Grab one frame. Returns (jpeg or b"" when unchanged, new hash)."""
    started = time.perf_counter()
    grab = grab_screen(mss_module, session)
    current = xxhash_module.xxh64_intdigest(grab.raw)
    if not force and current == last_hash:
        return b"", last_hash
    captured = time.perf_counter()
    jpeg = encode_jpeg(grab.image(), session.quality, session.max_width)
    _record_stats(session, started, captured, len(jpeg))
    return jpeg, current


def _record_stats(session: RemoteSession, started: float, captured: float, size: int, patch: bool = False) -> None:
    session.stats = {
        "capture_ms": round((captured - started) * 1000, 1),
        "encode_ms": round((time.perf_counter() - captured) * 1000, 1),
        "frame_kb": round(size / 1024, 1),
        "quality": float(session.quality),
        "patch": 1.0 if patch else 0.0,
    }


# ── Changed parts only ──────────────────────────────────────────────────
# A message that starts with PATCH_MAGIC carries only the parts of the
# picture that changed since the last one, each as its own small JPEG:
#   b"PDT1", count:u16, width:u16, height:u16,
#   then per part: x:u16, y:u16, w:u16, h:u16, length:u32, JPEG bytes.
# Big-endian. width/height are the full picture's, so the viewer only
# draws parts onto a picture of the same size. A plain JPEG (starting
# FF D8) is still a whole picture.
PATCH_MAGIC = b"PDT1"
TILE = 64
_MAX_PATCH_SHARE = 0.5
_MAX_PATCH_PARTS = 48


def changed_rects(previous, current, tile: int = TILE) -> Optional[list[tuple[int, int, int, int]]]:
    """Rectangles (x, y, w, h) that differ between two same-size pictures.

    Returns [] when nothing changed and None when so much changed that a
    whole picture is smaller. Changed tiles next to each other on a row are
    joined into one rectangle.
    """
    from PIL import ImageChops  # type: ignore

    diff = ImageChops.difference(previous, current)
    bbox = diff.getbbox()
    if bbox is None:
        return []
    width, height = current.size
    first_col, last_col = bbox[0] // tile, (bbox[2] - 1) // tile
    first_row, last_row = bbox[1] // tile, (bbox[3] - 1) // tile
    rects: list[tuple[int, int, int, int]] = []
    area = 0
    for row in range(first_row, last_row + 1):
        y = row * tile
        h = min(tile, height - y)
        run_start = None
        for col in range(first_col, last_col + 2):
            changed = False
            if col <= last_col:
                x = col * tile
                w = min(tile, width - x)
                changed = diff.crop((x, y, x + w, y + h)).getbbox() is not None
            if changed and run_start is None:
                run_start = col
            elif not changed and run_start is not None:
                x0 = run_start * tile
                x1 = min(width, col * tile)
                rects.append((x0, y, x1 - x0, h))
                area += (x1 - x0) * h
                run_start = None
    if area > _MAX_PATCH_SHARE * width * height or len(rects) > _MAX_PATCH_PARTS:
        return None
    return rects


def encode_patch(image, rects: list[tuple[int, int, int, int]], quality: int) -> bytes:
    import struct

    width, height = image.size
    parts = [PATCH_MAGIC, struct.pack(">HHH", len(rects), width, height)]
    for x, y, w, h in rects:
        data = _jpeg(image.crop((x, y, x + w, y + h)), quality)
        parts.append(struct.pack(">HHHHI", x, y, w, h, len(data)))
        parts.append(data)
    return b"".join(parts)


def decode_patch(message: bytes) -> tuple[int, int, list[tuple[int, int, int, int, bytes]]]:
    """Inverse of :func:`encode_patch` (used by tests)."""
    import struct

    if not message.startswith(PATCH_MAGIC):
        raise ValueError("not a patch")
    count, width, height = struct.unpack(">HHH", message[4:10])
    offset = 10
    parts = []
    for _ in range(count):
        x, y, w, h, length = struct.unpack(">HHHHI", message[offset:offset + 12])
        offset += 12
        parts.append((x, y, w, h, message[offset:offset + length]))
        offset += length
    return width, height, parts


class FrameStream:
    """Frames for one viewer: a whole picture first, then only what changed.

    ``request_keyframe()`` makes the next frame a whole picture: the web
    server calls it when it had to drop a frame on a slow link (a dropped
    part would otherwise leave a stale patch on the phone), and the viewer
    asks for one when it falls behind.
    """

    def __init__(self, session: RemoteSession, *, patches: bool = True) -> None:
        self.session = session
        self.patches = patches
        self._want_keyframe = True
        self._last_hash: Optional[int] = None
        self._previous = None
        self._seen_requests = session.keyframe_requests

    def request_keyframe(self) -> None:
        self._want_keyframe = True

    def next_frame(self, mss_module, xxhash_module, force: bool) -> bytes:
        """Blocking: one message to send, or b"" when nothing changed."""
        session = self.session
        if session.keyframe_requests != self._seen_requests:
            self._seen_requests = session.keyframe_requests
            self._want_keyframe = True
        force = force or self._want_keyframe
        started = time.perf_counter()
        grab = grab_screen(mss_module, session)
        current = xxhash_module.xxh64_intdigest(grab.raw)
        if not force and current == self._last_hash:
            return b""
        self._last_hash = current
        captured = time.perf_counter()
        scaled = scale_image(grab.image(), session.max_width)
        previous, self._previous = self._previous, scaled
        if self.patches and not force and previous is not None and previous.size == scaled.size:
            rects = changed_rects(previous, scaled)
            if rects == []:
                return b""
            if rects is not None:
                patch = encode_patch(scaled, rects, session.quality)
                _record_stats(session, started, captured, len(patch), patch=True)
                return patch
        self._want_keyframe = False
        if is_black(scaled):
            session.picture_problem = LOCKED_TEXT if _is_locked() else BLACK_TEXT
        else:
            session.picture_problem = ""
        jpeg = _jpeg(scaled, session.quality)
        _record_stats(session, started, captured, len(jpeg))
        return jpeg

    async def frames(self) -> AsyncIterator[bytes]:
        """Yield messages until the session is torn down (b"" = nothing new)."""
        hasher = _load_hasher()
        session = self.session
        mss_module = _try_import_mss()
        last_settings: tuple[Any, ...] = ()
        loop = asyncio.get_running_loop()
        last_full_at = 0.0
        while not session.torn_down:
            target_interval = 1.0 / max(2, session.fps)
            next_t = loop.time() + target_interval
            # A new monitor, view, chosen quality or width must show at once,
            # even if the pixels on screen did not change.
            settings = (session.monitor_index, session.window_mode, session.target_quality, session.max_width)
            force = (
                settings != last_settings
                or (time.monotonic() - last_full_at) >= _KEYFRAME_INTERVAL_SECS
            )
            last_settings = settings
            try:
                message = await asyncio.to_thread(self.next_frame, mss_module, hasher, force)
            except Exception as exc:
                if not session.picture_problem:
                    # Once per problem; it is tried again every second.
                    logger.warning("[remote] capture failed: %s: %s", type(exc).__name__, exc)
                session.picture_problem = await asyncio.to_thread(problem_from_error, exc)
                self.request_keyframe()
                yield b""
                await asyncio.sleep(1.0)
                continue
            if message and not message.startswith(PATCH_MAGIC):
                last_full_at = time.monotonic()
            yield message
            delay = next_t - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)


async def frame_iter(session: RemoteSession, stream: Optional[FrameStream] = None) -> AsyncIterator[bytes]:
    """Yield frames forever until the session is torn down.

    Emits ``b""`` as a sentinel for skipped frames so the caller can keep
    its loop cadence; callers should ignore empty bytes.
    """
    stream = stream or FrameStream(session)
    async for message in stream.frames():
        yield message
