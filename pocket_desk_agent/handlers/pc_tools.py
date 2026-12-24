"""PC tools reachable from Telegram: settings, bot log, PC health, file actions,
saving files sent to the bot, and media / lock buttons.

Every button that changes something carries a one-time token that works only
for the person who asked, for a few minutes (``_offer``/``_take``), so an old
message can't close a program or delete a file later.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import secrets
import shutil
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent.config import Config

logger = logging.getLogger(__name__)

PC_PREFIX = "pc"
_TOKEN_TTL = 300
_MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # what a bot may download through the Bot API
_tokens: dict[str, tuple[int, float, str, tuple]] = {}


def _offer(user_id: int, action: str, *data: Any) -> str:
    now = time.time()
    for token in [t for t, v in _tokens.items() if now - v[1] > _TOKEN_TTL]:
        _tokens.pop(token, None)
    token = secrets.token_urlsafe(6)
    _tokens[token] = (user_id, now, action, data)
    return token


def _take(user_id: int, token: str, action: str) -> Optional[tuple]:
    entry = _tokens.get(token)
    if not entry or entry[0] != user_id or entry[2] != action or time.time() - entry[1] > _TOKEN_TTL:
        return None
    _tokens.pop(token, None)
    return entry[3]


# ── Settings (with the bot log inside) ──────────────────────────────────
APPROVAL_CHOICES = (5, 15, 30, 60)


def _approval_minutes() -> int:
    try:
        return int(os.getenv("APPROVAL_TIMEOUT_MINUTES", "15"))
    except ValueError:
        return 15


def _startup_manager():
    from pocket_desk_agent.startup_manager import StartupManager

    return StartupManager()


def _startup_state() -> Optional[bool]:
    try:
        manager = _startup_manager()
        if not manager.is_supported():
            return None
        return bool(getattr(manager.get_status(), "enabled", False))
    except Exception as exc:
        logger.debug("Startup status unavailable: %s", exc)
        return None


def settings_text() -> str:
    startup = _startup_state()
    lines = [
        "⚙️ Settings",
        "",
        "Start with Windows: " + ("on" if startup else "off" if startup is False else "not available on this PC"),
        "Update notices: " + ("on" if Config.AUTO_UPDATE_ENABLED else "off") + " (a message when a new version is out)",
        f"Approval wait: {_approval_minutes()} minutes (how long an agent's request waits for your tap)",
    ]
    return "\n".join(lines)


def settings_markup(user_id: int) -> InlineKeyboardMarkup:
    startup = _startup_state()
    rows = []
    if startup is not None:
        rows.append([InlineKeyboardButton(
            "🪟 Start with Windows: turn " + ("off" if startup else "on"),
            callback_data=f"{PC_PREFIX}:set:startup:{'off' if startup else 'on'}",
        )])
    rows.append([InlineKeyboardButton(
        "⬆️ Update notices: turn " + ("off" if Config.AUTO_UPDATE_ENABLED else "on"),
        callback_data=f"{PC_PREFIX}:set:update:{'off' if Config.AUTO_UPDATE_ENABLED else 'on'}",
    )])
    current = _approval_minutes()
    rows.append([
        InlineKeyboardButton(("• " if m == current else "") + f"{m} min", callback_data=f"{PC_PREFIX}:set:wait:{m}")
        for m in APPROVAL_CHOICES
    ])
    rows.append([
        InlineKeyboardButton("🔧 Check setup", callback_data=f"{PC_PREFIX}:setup"),
        InlineKeyboardButton("📜 Bot log", callback_data=f"{PC_PREFIX}:log"),
    ])
    return InlineKeyboardMarkup(rows)


def _save_feature(key: str, env_name: str, value: str) -> None:
    from pocket_desk_agent import configure

    configure.ensure_app_dir()
    path = configure.config_path()
    parser = configure.read_ini(path)
    if not parser.has_section("features"):
        parser["features"] = {}
    parser["features"][key] = value
    configure.write_config_file(path, parser)
    configure.set_saved_env(**{env_name: value})
    Config.load()


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    args = [a.lower() for a in (context.args or [])]
    if args[:1] == ["log"]:
        await update.message.reply_text(await asyncio.to_thread(log_text))
        return
    text, markup = await asyncio.to_thread(_settings_view, update.effective_user.id)
    await update.message.reply_text(text, reply_markup=markup)


def _settings_view(user_id: int, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Text and buttons together (reading the Windows startup task runs schtasks)."""
    return settings_text() + (f"\n\n{note}" if note else ""), settings_markup(user_id)


# ── Bot log ─────────────────────────────────────────────────────────────
_SECRET_PATTERNS = (
    re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}"),                 # Telegram bot token in a URL
    re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"),                # bare bot token
    re.compile(r"\b(sk|rk|pk)-[A-Za-z0-9_-]{12,}"),              # OpenAI / Anthropic / OpenRouter style keys
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),                     # Google API keys
    re.compile(r"\bAQ\.[0-9A-Za-z_-]{20,}"),
    re.compile(r"\bya29\.[0-9A-Za-z._-]+"),                      # Google access tokens
    re.compile(r"\b1//[0-9A-Za-z_-]{20,}"),                      # Google refresh tokens
    re.compile(r"(?i)(authorization|api[_-]?key|token|secret|password|code)(\"?\s*[:=]\s*\"?)[^\s\"',}]+"),
)


def redact(line: str) -> str:
    from pocket_desk_agent.log_redaction import redact_secrets

    line = redact_secrets(line)
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            line = pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}[hidden]", line)
        else:
            line = pattern.sub("[hidden]", line)
    return line


def log_path() -> Path:
    from pocket_desk_agent.app_paths import existing_app_path

    return existing_app_path("bot.log")


def log_text(lines: int = 40, limit: int = 3800) -> str:
    path = log_path()
    if not path.exists():
        return "There's no bot log yet."
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        tail = list(deque(handle, maxlen=lines))
    body = "".join(redact(line) for line in tail).strip()
    if len(body) > limit:
        body = "…" + body[-limit:]
    return f"📜 Last {len(tail)} lines of the bot log (keys and tokens hidden):\n\n{body or '(empty)'}"


# ── PC health ───────────────────────────────────────────────────────────
_NEVER_CLOSE = {
    "system", "system idle process", "registry", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
    "services.exe", "lsass.exe", "svchost.exe", "dwm.exe", "fontdrvhost.exe", "memcompression",
    "explorer.exe", "init", "systemd", "launchd", "kernel_task",
}


def _bot_pids() -> set[int]:
    import psutil

    me = psutil.Process()
    pids = {me.pid}
    try:
        pids |= {p.pid for p in me.parents()}
        pids |= {p.pid for p in me.children(recursive=True)}
    except psutil.Error:
        pass
    return pids


def _size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def health_snapshot(top: int = 5) -> tuple[str, list[tuple[int, str, float, float]]]:
    """(text, busiest programs as (pid, name, memory MB, created))."""
    import psutil

    cpu = psutil.cpu_percent(interval=0.5)
    memory = psutil.virtual_memory()
    lines = [
        "🩺 PC health",
        "",
        f"Processor: {cpu:.0f}% busy",
        f"Memory: {memory.percent:.0f}% used ({_size(memory.used)} of {_size(memory.total)})",
    ]
    seen: set[str] = set()
    for part in psutil.disk_partitions(all=False):
        if part.mountpoint in seen or "cdrom" in part.opts or not part.fstype:
            continue
        seen.add(part.mountpoint)
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except (PermissionError, OSError):
            continue
        lines.append(f"Disk {part.mountpoint}: {_size(usage.free)} free of {_size(usage.total)}")
    if hasattr(psutil, "sensors_battery"):
        battery = psutil.sensors_battery()
        if battery is not None:
            lines.append(f"Battery: {battery.percent:.0f}%{' charging' if battery.power_plugged else ''}")
    skip = _bot_pids()
    procs = []
    for proc in psutil.process_iter(["pid", "name", "memory_info", "create_time"]):
        info = proc.info
        name = (info.get("name") or "").strip()
        if not name or info["pid"] in skip or name.lower() in _NEVER_CLOSE or not info.get("memory_info"):
            continue
        procs.append((info["pid"], name, info["memory_info"].rss / (1024 * 1024), info.get("create_time") or 0.0))
    procs.sort(key=lambda p: p[2], reverse=True)
    busiest = procs[:top]
    if busiest:
        lines += ["", "Using the most memory:"]
        lines += [f"{i + 1}. {name}: {mem:.0f} MB" for i, (_pid, name, mem, _c) in enumerate(busiest)]
    return "\n".join(lines), busiest


def health_markup(user_id: int, busiest: list[tuple[int, str, float, float]]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"✖️ Close {name[:24]}", callback_data=f"{PC_PREFIX}:kill:{_offer(user_id, 'kill', pid, name, created)}")]
        for pid, name, _mem, created in busiest
    ]
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data=f"{PC_PREFIX}:health")])
    return InlineKeyboardMarkup(rows)


async def sysinfo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    text, busiest = await asyncio.to_thread(health_snapshot)
    await update.message.reply_text(text, reply_markup=health_markup(update.effective_user.id, busiest))


def close_program(pid: int, name: str, created: float) -> str:
    import psutil

    try:
        proc = psutil.Process(pid)
        if proc.name() != name or abs((proc.create_time() or 0) - created) > 1:
            return f"{name} has already closed."
        if pid in _bot_pids() or name.lower() in _NEVER_CLOSE:
            return f"{name} can't be closed from here."
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except psutil.TimeoutExpired:
            return f"{name} was asked to close and is still running. It may be waiting on a save prompt."
        return f"✅ Closed {name}."
    except psutil.NoSuchProcess:
        return f"{name} has already closed."
    except psutil.AccessDenied:
        return f"Windows didn't let the bot close {name}."


# ── File actions ────────────────────────────────────────────────────────
FILE_USAGE = (
    "File actions in your current folder:\n"
    "/file new <folder name>\n"
    "/file rename <old name> -> <new name>\n"
    "/file move <name> -> <folder>\n"
    "/file delete <name>   (asks first; folders only when empty)\n"
    "Send any file to the bot to save it in the current folder."
)


def _split_arrow(text: str) -> Optional[tuple[str, str]]:
    if "->" not in text:
        return None
    left, right = (part.strip().strip('"') for part in text.split("->", 1))
    return (left, right) if left and right else None


def _resolve(user_id: int, name: str) -> tuple[Optional[Path], str]:
    from pocket_desk_agent.handlers._shared import file_manager

    target = (file_manager.get_current_dir(user_id) / name).resolve()
    if not file_manager._is_safe_path(target):
        return None, "That's outside your approved folders."
    return target, ""


def _is_protected_item(path: Path) -> bool:
    """An approved folder itself, or the folder you're in, is never renamed, moved or deleted."""
    from pocket_desk_agent.handlers._shared import file_manager

    roots = {Path(p).resolve() for p in file_manager.approved_dirs}
    return path.resolve() in roots or any(path.resolve() == Path(d).resolve() for d in file_manager.current_dirs.values())


def rename_or_move(user_id: int, source: str, destination: str, move: bool) -> str:
    src, error = _resolve(user_id, source)
    if src is None:
        return error
    if not src.exists():
        return f"{source} isn't in this folder."
    if _is_protected_item(src):
        return "An approved folder, or the folder you're in, can't be renamed or moved from here."
    if move:
        folder, error = _resolve(user_id, destination)
        if folder is None:
            return error
        if not folder.is_dir():
            return f"{destination} isn't a folder."
        if folder == src or src in folder.parents:
            return "A folder can't be moved into itself."
        dest = folder / src.name
    else:
        if any(sep in destination for sep in ("/", "\\")):
            return "A new name can't contain a folder. Use /file move to move it."
        dest, error = _resolve(user_id, str(src.parent / destination))
        if dest is None:
            return error
    from pocket_desk_agent.handlers._shared import file_manager

    if not file_manager._is_safe_path(dest):
        return "That's outside your approved folders."
    # "Photo.JPG" to "photo.jpg" is the same file to Windows, so not in the way.
    if dest.exists() and not (dest.name != src.name and os.path.samefile(src, dest)):
        return f"{dest.name} already exists there."
    shutil.move(str(src), str(dest))
    return f"✅ {'Moved' if move else 'Renamed'} to {dest}"


def delete_path(path: Path) -> str:
    from pocket_desk_agent.handlers._shared import file_manager

    if not file_manager._is_safe_path(path) or not path.exists():
        return "That item isn't there anymore."
    if _is_protected_item(path):
        return "An approved folder, or the folder you're in, can't be deleted from here."
    if path.is_dir():
        if any(path.iterdir()):
            return f"{path.name} isn't empty, so it wasn't deleted."
        path.rmdir()
    else:
        path.unlink()
    return f"🗑 Deleted {path.name}."


async def file_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    user_id = update.effective_user.id
    text = (update.message.text or "").partition(" ")[2].strip()
    sub, _, rest = text.partition(" ")
    sub, rest = sub.lower(), rest.strip().strip('"')
    from pocket_desk_agent.handlers._shared import file_manager

    if sub in ("new", "mkdir") and rest:
        ok, message = await asyncio.to_thread(file_manager.create_directory, user_id, rest)
        await update.message.reply_text(message)
    elif sub in ("rename", "move") and _split_arrow(rest):
        source, dest = _split_arrow(rest)
        try:
            message = await asyncio.to_thread(rename_or_move, user_id, source, dest, sub == "move")
        except OSError as exc:
            message = f"That didn't work: {exc.strerror or exc}"
        await update.message.reply_text(message)
    elif sub == "upload":
        folder = file_manager.get_current_dir(user_id)
        await update.message.reply_text(
            f"Send the file here (as a file, up to 20 MB) and I'll save it in {folder}. "
            "Use /cd first to pick another folder."
        )
    elif sub == "delete" and rest:
        target, error = _resolve(user_id, rest)
        if target is None or not target.exists():
            await update.message.reply_text(error or f"{rest} isn't in this folder.")
            return
        if _is_protected_item(target):
            await update.message.reply_text("An approved folder, or the folder you're in, can't be deleted from here.")
            return
        kind = "folder" if target.is_dir() else "file"
        token = _offer(user_id, "del", str(target))
        await update.message.reply_text(
            f"Delete the {kind} {target.name}? This can't be undone.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 Delete", callback_data=f"{PC_PREFIX}:del:{token}"),
                InlineKeyboardButton("Keep it", callback_data=f"{PC_PREFIX}:keep"),
            ]]),
        )
    else:
        await update.message.reply_text(FILE_USAGE)


# ── Files sent to the bot ───────────────────────────────────────────────
def _free_name(folder: Path, name: str) -> Path:
    stem, suffix = os.path.splitext(name)
    candidate = folder / name
    count = 1
    while candidate.exists():
        candidate = folder / f"{stem} ({count}){suffix}"
        count += 1
    return candidate


_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def safe_upload_name(name: str) -> str:
    """A plain file name: no folders, no characters or names Windows refuses."""
    name = os.path.basename((name or "").replace("\\", "/")).strip()
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).rstrip(" .")
    if name in ("", ".", ".."):
        return f"upload-{int(time.time())}"
    if name.split(".")[0].lower() in _RESERVED:
        name = "_" + name
    return name[:200]


async def handle_document_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Save a file sent to the bot (not a picture) into the current folder.

    Telegram delivers videos, music and voice notes as kinds of their own.
    """
    message = update.message
    if not message or not update.effective_user:
        return
    kinds = {"video": ".mp4", "audio": ".mp3", "voice": ".ogg", "video_note": ".mp4"}
    document = message.document
    fallback = "file"
    for kind, suffix in kinds.items():
        if document is None and getattr(message, kind, None):
            document = getattr(message, kind)
            fallback = f"{kind.replace('_', '-')}-{time.strftime('%Y%m%d-%H%M%S')}{suffix}"
    if document is None:
        return
    if str(getattr(document, "mime_type", "") or "").lower().startswith("image/"):
        return  # pictures go to the AI, as before
    from pocket_desk_agent.handlers._shared import file_manager, run_beside

    user_id = update.effective_user.id
    if (document.file_size or 0) > _MAX_UPLOAD_BYTES:
        await update.message.reply_text("Telegram only lets bots download files up to 20 MB, so this one can't be saved.")
        return
    folder = file_manager.get_current_dir(user_id)
    target = _free_name(folder, safe_upload_name(getattr(document, "file_name", None) or fallback))
    if not file_manager._is_safe_path(target):
        await update.message.reply_text("Your current folder isn't an approved folder. Use /cd to pick one first.")
        return
    if file_manager.is_blocked_download_file(target):
        await update.message.reply_text("That kind of file can't be saved here.")
        return

    async def save() -> None:
        # Named here, so two files with one name sent together both survive.
        final = _free_name(folder, target.name)
        telegram_file = await document.get_file()
        await telegram_file.download_to_drive(custom_path=str(final))
        await update.message.reply_text(f"💾 Saved to {final}")

    return run_beside(update, context, "saving the file", "files", save)


# ── Media and lock ──────────────────────────────────────────────────────
MEDIA_KEYS = {
    "voldown": ("🔉", "volumedown"), "mute": ("🔇", "volumemute"), "volup": ("🔊", "volumeup"),
    "prev": ("⏮", "prevtrack"), "play": ("⏯", "playpause"), "next": ("⏭", "nexttrack"),
}


def media_markup() -> InlineKeyboardMarkup:
    keys = list(MEDIA_KEYS.items())
    rows = [
        [InlineKeyboardButton(icon, callback_data=f"{PC_PREFIX}:media:{key}") for key, (icon, _k) in keys[:3]],
        [InlineKeyboardButton(icon, callback_data=f"{PC_PREFIX}:media:{key}") for key, (icon, _k) in keys[3:]],
        [InlineKeyboardButton("🔒 Lock the PC", callback_data=f"{PC_PREFIX}:lock")],
    ]
    return InlineKeyboardMarkup(rows)


def press_media(key: str) -> None:
    import pyautogui

    from pocket_desk_agent.automation_utils import press_key

    press_key(pyautogui, MEDIA_KEYS[key][1])


def lock_pc() -> str:
    if platform.system() != "Windows":
        return "Locking works on Windows only."
    import ctypes

    ok = ctypes.windll.user32.LockWorkStation()
    return "🔒 The PC is locked." if ok else "Windows didn't lock the PC."


async def media_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text("🎵 Media and lock", reply_markup=media_markup())


# ── Buttons ─────────────────────────────────────────────────────────────
def is_pc_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(PC_PREFIX + ":")


async def handle_pc_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    query = update.callback_query
    if not query or not is_pc_callback(query.data):
        return False
    user_id = update.effective_user.id
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "set" and len(parts) == 4:
        what, value = parts[2], parts[3]
        note = ""
        if what == "startup":
            manager = _startup_manager()
            ok, note = await asyncio.to_thread(manager.enable_startup if value == "on" else manager.disable_startup)
        elif what == "update":
            await asyncio.to_thread(_save_feature, "auto_update_enabled", "AUTO_UPDATE_ENABLED", "true" if value == "on" else "false")
            note = f"Update notices are {value}."
        elif what == "wait" and value.isdigit() and int(value) in APPROVAL_CHOICES:
            await asyncio.to_thread(_save_feature, "approval_timeout_minutes", "APPROVAL_TIMEOUT_MINUTES", value)
            note = f"Agents' requests now wait {value} minutes for your tap."
        text, markup = await asyncio.to_thread(_settings_view, user_id, note or "")
        await query.edit_message_text(text, reply_markup=markup)
    elif action == "log":
        await query.message.reply_text(await asyncio.to_thread(log_text))
    elif action == "setup":
        from pocket_desk_agent import setup_check
        from pocket_desk_agent.updater import VERSION

        report = await asyncio.to_thread(setup_check.check, VERSION)
        await query.message.reply_text(
            report.text() or "✅ I checked this PC's setup, and nothing is missing.",
            reply_markup=setup_check.markup({*report.todo, *report.offers}),
        )
    elif action == "health":
        text, busiest = await asyncio.to_thread(health_snapshot)
        await query.edit_message_text(text, reply_markup=health_markup(user_id, busiest))
    elif action == "kill" and len(parts) == 3:
        data = _tokens.get(parts[2])
        if not data or data[0] != user_id or data[2] != "kill":
            await query.message.reply_text("This button is out of date. Open PC health again.")
            return True
        pid, name, created = data[3]
        token = _offer(user_id, "killyes", pid, name, created)
        await query.message.reply_text(
            f"Close {name}? Anything unsaved in it may be lost.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(f"✖️ Close {name[:20]}", callback_data=f"{PC_PREFIX}:killyes:{token}"),
                InlineKeyboardButton("Keep it", callback_data=f"{PC_PREFIX}:keep"),
            ]]),
        )
    elif action == "killyes" and len(parts) == 3:
        data = _take(user_id, parts[2], "killyes")
        if data is None:
            await query.edit_message_text("This button is out of date. Open PC health again.")
            return True
        await query.edit_message_text(await asyncio.to_thread(close_program, *data))
    elif action == "del" and len(parts) == 3:
        data = _take(user_id, parts[2], "del")
        if data is None:
            await query.edit_message_text("This button is out of date. Run /file delete again.")
            return True
        try:
            message = await asyncio.to_thread(delete_path, Path(data[0]))
        except OSError as exc:
            message = f"That didn't work: {exc.strerror or exc}"
        await query.edit_message_text(message)
    elif action == "keep":
        await query.edit_message_text("Nothing was changed.")
    elif action == "media" and len(parts) == 3 and parts[2] in MEDIA_KEYS:
        try:
            await asyncio.to_thread(press_media, parts[2])
        except Exception as exc:
            await query.message.reply_text(f"That key didn't reach the PC: {exc}")
    elif action == "lock":
        await query.message.reply_text(await asyncio.to_thread(lock_pc))
    return True
