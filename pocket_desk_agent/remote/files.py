"""Moving files between the phone and the PC inside the remote viewer.

The same rules as the bot's file commands apply: only approved folders,
never the bot's own or other credential stores (``FileManager._is_safe_path``),
and no programs or scripts (``FileManager.is_blocked_download_file``).

* ``GET /files?path=`` lists a folder (the bot's current folder by default).
* ``GET /download?path=`` sends a file to the phone. Telegram's own
  downloader can't send the viewer's cookie, so ``POST /dlkey`` hands out a
  link for one file that works once, for two minutes.
* ``POST /sendfile`` (JSON ``{"path"}``) sends a file to the Telegram chat,
  which is the easy way inside Telegram, where downloads can be awkward.
* ``POST /upload`` (raw body, name in ``X-File-Name``) saves a file from the
  phone into the folder the viewer is showing.

Every route needs the session cookie; the ones that change something also
need the viewer's own origin.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote

logger = logging.getLogger(__name__)

_MAX_LIST_ITEMS = 300
_TELEGRAM_SEND_LIMIT = 50 * 1024 * 1024  # what a bot may upload through the Bot API


def _file_manager():
    from pocket_desk_agent.handlers._shared import file_manager

    return file_manager


def _session_and_check(request: Any, write: bool = False):
    from aiohttp import web  # type: ignore

    from pocket_desk_agent.remote.web_server import _authorize_http

    session = request.app["session"]
    reject = _authorize_http(session, request, write=write)
    if reject:
        logger.info("[remote] %s %s refused (%s)", request.method, request.path, reject)
        return session, web.json_response({"ok": False, "message": "Not allowed."}, status=401)
    session.touch()
    return session, None


def _folder(session, raw: str) -> tuple[Optional[Path], str]:
    manager = _file_manager()
    current = manager.get_current_dir(session.user_id)
    target = Path(raw) if raw else current
    if not target.is_absolute():
        target = current / target
    try:
        target = target.resolve()
    except OSError:
        return None, "That folder can't be opened."
    if not manager._is_safe_path(target):
        return None, "That folder isn't one of your approved folders."
    if not target.is_dir():
        return None, "That folder doesn't exist."
    return target, ""


def list_folder(session, raw: str = "") -> dict:
    """The folder's folders and files, for the viewer's Files panel."""
    manager = _file_manager()
    folder, problem = _folder(session, raw)
    if folder is None:
        return {"ok": False, "message": problem}
    dirs, files = [], []
    try:
        entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return {"ok": False, "message": "That folder can't be read."}
    more = False
    for entry in entries:
        if len(dirs) + len(files) >= _MAX_LIST_ITEMS:
            more = True
            break
        try:
            if not manager._is_safe_path(entry):
                continue
            if entry.is_dir():
                dirs.append({"name": entry.name, "path": str(entry)})
            elif entry.is_file():
                files.append({
                    "name": entry.name,
                    "path": str(entry),
                    "size": entry.stat().st_size,
                    "blocked": manager.is_blocked_download_file(entry),
                })
        except OSError:
            continue
    parent = folder.parent
    roots = [str(p) for p in manager.approved_dirs]
    return {
        "ok": True,
        "path": str(folder),
        "parent": str(parent) if parent != folder and manager._is_safe_path(parent) else "",
        "roots": roots,
        "dirs": dirs,
        "files": files,
        "more": more,
    }


def _file(session, raw: str) -> tuple[Optional[Path], str]:
    manager = _file_manager()
    ok, resolved = manager.resolve_downloadable_file(session.user_id, raw or "")
    if not ok:
        return None, str(resolved)
    if manager.is_blocked_download_file(resolved):
        return None, "Programs and scripts can't be sent from here."
    return resolved, ""


async def handle_list(request: Any) -> Any:
    from aiohttp import web  # type: ignore

    session, refused = _session_and_check(request)
    if refused is not None:
        return refused
    result = await asyncio.to_thread(list_folder, session, request.query.get("path", ""))
    return web.json_response(result, status=200 if result.get("ok") else 400)


_DOWNLOAD_KEY_SECS = 120


def take_download_key(session, key: str, path: str) -> bool:
    """True (and the key is used up) when ``key`` was issued for ``path``."""
    import hmac
    import time

    now = time.time()
    for stale in [k for k, (_p, expires) in session.download_keys.items() if expires < now]:
        session.download_keys.pop(stale, None)
    for issued, (issued_path, _expires) in list(session.download_keys.items()):
        if key and hmac.compare_digest(issued.encode(), key.encode()):
            session.download_keys.pop(issued, None)
            return issued_path == path
    return False


async def handle_download_key(request: Any) -> Any:
    import time
    from urllib.parse import quote

    from aiohttp import web  # type: ignore

    session, refused = _session_and_check(request, write=True)
    if refused is not None:
        return refused
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "Bad request."}, status=400)
    path, problem = await asyncio.to_thread(_file, session, str((body or {}).get("path", "")))
    if path is None:
        return web.json_response({"ok": False, "message": problem}, status=400)
    if len(session.download_keys) > 20:
        session.download_keys.clear()
    key = secrets.token_urlsafe(24)
    session.download_keys[key] = (str(path), time.time() + _DOWNLOAD_KEY_SECS)
    return web.json_response({"ok": True, "url": f"/download?path={quote(str(path))}&k={key}"})


async def handle_download(request: Any) -> Any:
    from aiohttp import web  # type: ignore

    from pocket_desk_agent.remote.web_server import _authorize_http

    session = request.app["session"]
    raw = request.query.get("path", "")
    if _authorize_http(session, request) is not None:
        key = request.query.get("k", "")
        if session.torn_down or not key:
            return web.json_response({"ok": False, "message": "Not allowed."}, status=401)
        resolved, _problem = await asyncio.to_thread(_file, session, raw)
        if resolved is None or not take_download_key(session, key, str(resolved)):
            return web.json_response({"ok": False, "message": "Not allowed."}, status=401)
    session.touch()
    path, problem = await asyncio.to_thread(_file, session, raw)
    if path is None:
        return web.json_response({"ok": False, "message": problem}, status=400)
    from urllib.parse import quote

    response = web.FileResponse(path)
    safe = path.name.replace('"', "")
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{safe.encode("ascii", "replace").decode()}"; '
        f"filename*=UTF-8''{quote(path.name)}"
    )
    response.headers["Cache-Control"] = "no-store"
    return response


async def handle_send_to_chat(request: Any) -> Any:
    from aiohttp import web  # type: ignore

    session, refused = _session_and_check(request, write=True)
    if refused is not None:
        return refused
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "Bad request."}, status=400)
    path, problem = await asyncio.to_thread(_file, session, str((body or {}).get("path", "")))
    if path is None:
        return web.json_response({"ok": False, "message": problem}, status=400)
    if path.stat().st_size > _TELEGRAM_SEND_LIMIT:
        return web.json_response(
            {"ok": False, "message": "Telegram only takes files up to 50 MB from a bot. Use Download instead."},
            status=400,
        )
    if session.bot is None:
        return web.json_response({"ok": False, "message": "The chat isn't reachable from here."}, status=400)
    try:
        with path.open("rb") as handle:
            await session.bot.send_document(chat_id=session.chat_id, document=handle, filename=path.name)
    except Exception as exc:
        logger.info("[remote] send to chat failed: %s", exc)
        return web.json_response({"ok": False, "message": "Telegram didn't take the file."}, status=502)
    return web.json_response({"ok": True, "message": f"Sent {path.name} to your chat."})


async def handle_upload(request: Any) -> Any:
    """Save the request body as a file in the chosen approved folder."""
    from aiohttp import web  # type: ignore

    from pocket_desk_agent.config import Config
    from pocket_desk_agent.handlers.pc_tools import _free_name, safe_upload_name

    session, refused = _session_and_check(request, write=True)
    if refused is not None:
        return refused
    manager = _file_manager()
    folder, problem = await asyncio.to_thread(_folder, session, request.query.get("path", ""))
    if folder is None:
        return web.json_response({"ok": False, "message": problem}, status=400)
    name = safe_upload_name(unquote(request.headers.get("X-File-Name", "")))
    limit = Config.REMOTE_UPLOAD_MAX_MB * 1024 * 1024
    if request.content_length is not None and request.content_length > limit:
        return web.json_response(
            {"ok": False, "message": f"Files up to {Config.REMOTE_UPLOAD_MAX_MB} MB can be sent this way."},
            status=413,
        )
    target = _free_name(folder, name)
    if not manager._is_safe_path(target):
        return web.json_response({"ok": False, "message": "That folder isn't one of your approved folders."}, status=400)
    if manager.is_blocked_download_file(target):
        return web.json_response({"ok": False, "message": "Programs and scripts can't be saved this way."}, status=400)
    partial = target.with_name(f"{target.name}.{secrets.token_hex(4)}.part")
    written = 0
    try:
        with partial.open("xb") as handle:
            async for chunk in request.content.iter_chunked(256 * 1024):
                written += len(chunk)
                if written > limit:
                    raise ValueError("too big")
                await asyncio.to_thread(handle.write, chunk)
        final = _free_name(folder, name)
        os.replace(partial, final)
    except ValueError:
        partial.unlink(missing_ok=True)
        return web.json_response(
            {"ok": False, "message": f"Files up to {Config.REMOTE_UPLOAD_MAX_MB} MB can be sent this way."},
            status=413,
        )
    except asyncio.CancelledError:
        # The session ended or the phone went away in the middle.
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        raise
    except Exception as exc:
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        logger.info("[remote] upload failed: %s", exc)
        return web.json_response({"ok": False, "message": "The file couldn't be saved."}, status=500)
    logger.info("[remote] saved an upload of %d bytes for user %s", written, session.user_id)
    return web.json_response({"ok": True, "message": f"Saved to {final}", "path": str(final)})
