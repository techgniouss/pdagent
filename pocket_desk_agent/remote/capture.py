"""JPEG frame generator for the live remote-desktop stream.

Captures the chosen monitor at a tunable FPS, downscales to
``session.max_width``, encodes as JPEG, and emits bytes.

Unchanged frames are skipped before any image work: the raw screen bytes are
hashed with xxhash (about a millisecond for a 1080p frame), so even a
one-pixel change such as a blinking text cursor or a typed letter is sent at
once. An earlier 64x64 thumbnail hash averaged small changes away, so typing
often showed up only at the next keyframe. A periodic keyframe keeps the link
alive and lets a reconnecting viewer recover.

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


def grab_screen(mss_module, session: RemoteSession) -> Grab:
    """Grab ``session.monitor_index`` and record its rectangle on the session.

    mss grabs via a raw BitBlt call and is measurably faster per frame than
    pyautogui.screenshot(); fall back to pyautogui when mss is unavailable
    or a grab fails (that fallback only sees the primary monitor).
    """
    if mss_module is not None:
        try:
            # A fresh mss() per grab avoids sharing capture state across
            # worker threads; asyncio.to_thread may use a different thread.
            with mss_module.mss() as sct:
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
                raw = sct.grab(monitor)
                return Grab(bytes(raw.bgra), tuple(raw.size), "BGRX")
        except Exception as exc:
            logger.debug("[remote] mss grab failed, using pyautogui: %s", exc)

    import pyautogui  # type: ignore

    image = pyautogui.screenshot().convert("RGB")
    session.monitor_count = 1
    session.monitor_index = 1
    session.monitor_rect = None
    return Grab(image.tobytes(), image.size, "RGB", image=image)


def encode_jpeg(image, quality: int, max_width: int) -> bytes:
    from PIL import Image  # type: ignore

    width, height = image.size
    if width > max_width:
        ratio = max_width / float(width)
        new_size = (max_width, max(1, int(height * ratio)))
        # reducing_gap does a fast integer pre-shrink before the filter,
        # which keeps text sharper than plain BILINEAR at the same cost.
        image = image.resize(new_size, Image.BILINEAR, reducing_gap=2.0)

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=False)
    return buffer.getvalue()


def make_frame(session: RemoteSession, mss_module, xxhash_module, last_hash: Optional[int], force: bool) -> tuple[bytes, Optional[int]]:
    """Grab one frame. Returns (jpeg or b"" when unchanged, new hash)."""
    started = time.perf_counter()
    grab = grab_screen(mss_module, session)
    current = xxhash_module.xxh64_intdigest(grab.raw)
    if not force and current == last_hash:
        return b"", last_hash
    captured = time.perf_counter()
    jpeg = encode_jpeg(grab.image(), session.quality, session.max_width)
    session.stats = {
        "capture_ms": round((captured - started) * 1000, 1),
        "encode_ms": round((time.perf_counter() - captured) * 1000, 1),
        "frame_kb": round(len(jpeg) / 1024, 1),
        "quality": float(session.quality),
    }
    return jpeg, current


async def frame_iter(session: RemoteSession) -> AsyncIterator[bytes]:
    """Yield JPEG bytes forever until the session is torn down.

    Emits ``b""`` as a sentinel for skipped frames so the caller can keep
    its loop cadence; callers should ignore empty bytes.
    """
    import xxhash  # type: ignore

    mss_module = _try_import_mss()

    last_hash: Optional[int] = None
    last_settings: tuple[Any, ...] = ()
    loop = asyncio.get_running_loop()
    last_emit_at = 0.0

    while not session.torn_down:
        target_interval = 1.0 / max(2, session.fps)
        next_t = loop.time() + target_interval
        # A new monitor, chosen quality or width must show at once, even if the
        # pixels on screen did not change.
        settings = (session.monitor_index, session.target_quality, session.max_width)
        force_keyframe = (
            last_hash is None
            or settings != last_settings
            or (time.monotonic() - last_emit_at) >= _KEYFRAME_INTERVAL_SECS
        )
        last_settings = settings

        try:
            jpeg, last_hash = await asyncio.to_thread(
                make_frame, session, mss_module, xxhash, last_hash, force_keyframe
            )
        except Exception as exc:
            logger.warning("[remote] capture failed: %s", exc)
            yield b""
            await asyncio.sleep(1.0)
            continue

        if jpeg:
            last_emit_at = time.monotonic()
        yield jpeg

        delay = next_t - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)
