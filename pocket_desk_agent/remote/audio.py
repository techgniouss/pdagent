"""The PC's sound for the remote viewer (optional).

Records what the PC plays (WASAPI loopback of the default speakers) with
the optional ``soundcard`` library and sends it as 8-bit mu-law, 24 kHz
mono, in 40 ms chunks: about 24 KB/s, small enough for a phone link and
simple for the browser to play. Nothing is recorded unless a viewer turned
Sound on, and recording stops when it leaves.

Install with ``pip install soundcard`` (it brings numpy). Without it the
viewer says what to install and everything else works as before.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import AsyncIterator, Callable

logger = logging.getLogger(__name__)

RATE = 24000
_CAPTURE_RATE = 48000
_CHUNK_SECS = 0.04
_SILENCE = 2e-4


def unavailable_reason() -> str:
    """Empty when sound can be sent; otherwise what the user can do."""
    if sys.platform != "win32":
        return "The PC's sound can be sent from Windows only."
    try:
        import numpy  # noqa: F401
        import soundcard  # noqa: F401
    except Exception:
        return "To hear the PC, install the sound add-on on the PC: pip install soundcard"
    return ""


def mulaw_encode(samples) -> bytes:
    """Float samples in -1..1 (numpy array) to 8-bit mu-law bytes (G.711)."""
    import numpy as np

    mu = 255.0
    x = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
    y = np.sign(x) * np.log1p(mu * np.abs(x)) / np.log1p(mu)
    return ((y + 1.0) * 127.5).round().clip(0, 255).astype(np.uint8).tobytes()


def mulaw_decode(data: bytes):
    """Inverse of :func:`mulaw_encode` (the viewer does the same in JavaScript)."""
    import numpy as np

    mu = 255.0
    y = np.frombuffer(data, dtype=np.uint8).astype(np.float32) / 127.5 - 1.0
    return np.sign(y) * np.expm1(np.abs(y) * np.log1p(mu)) / mu


def to_mono_24k(block):
    """Frames x channels at 48 kHz to mono at 24 kHz (average pairs)."""
    import numpy as np

    data = np.asarray(block, dtype=np.float32)
    if data.ndim == 2:
        data = data.mean(axis=1)
    usable = len(data) - (len(data) % 2)
    return data[:usable].reshape(-1, 2).mean(axis=1)


def _recorder():
    import soundcard as sc  # type: ignore

    speaker = sc.default_speaker()
    loopback = sc.get_microphone(id=str(speaker.name), include_loopback=True)
    # All of the speakers' channels (stereo or surround) are mixed to mono.
    return loopback.recorder(samplerate=_CAPTURE_RATE, blocksize=int(_CAPTURE_RATE * _CHUNK_SECS))


async def chunks(session, stop: Callable[[], bool]) -> AsyncIterator[bytes]:
    """Yield mu-law chunks until ``stop()`` or the session ends. Silence is skipped."""
    import numpy as np

    frames = int(_CAPTURE_RATE * _CHUNK_SECS)
    queue: asyncio.Queue = asyncio.Queue(maxsize=25)
    loop = asyncio.get_running_loop()
    done = {"stop": False}

    def _record() -> None:
        # COM must be set up on the thread that records.
        try:
            import ctypes

            ctypes.windll.ole32.CoInitializeEx(None, 0)  # type: ignore[attr-defined]
        except Exception:
            pass
        try:
            with _recorder() as recorder:
                while not done["stop"]:
                    block = recorder.record(numframes=frames)
                    loop.call_soon_threadsafe(_offer, block)
        except Exception as exc:  # pragma: no cover - needs a sound device
            loop.call_soon_threadsafe(_offer, exc)

    def _offer(item) -> None:
        if queue.full():
            try:
                queue.get_nowait()  # keep the newest sound, drop the oldest
            except asyncio.QueueEmpty:
                pass
        queue.put_nowait(item)

    worker = loop.run_in_executor(None, _record)
    try:
        while not stop() and not session.torn_down:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            if isinstance(item, Exception):
                raise item
            mono = to_mono_24k(item)
            if mono.size == 0 or float(np.abs(mono).max()) < _SILENCE:
                continue
            yield mulaw_encode(mono)
    finally:
        done["stop"] = True
        try:
            await asyncio.wait_for(asyncio.shield(worker), timeout=2)
        except Exception:
            pass
