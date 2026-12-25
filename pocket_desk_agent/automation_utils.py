"""Utility functions for Windows automation commands."""

import io
import os
import platform
import re
import time
import logging
import ctypes
from difflib import SequenceMatcher
from typing import Any, Callable, List, Optional
from dataclasses import dataclass
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps

logger = logging.getLogger(__name__)

_UOI_NAME = 2


@dataclass
class OCRMatch:
    """Represents a text match found via OCR."""
    text: str
    x: int  # Center X coordinate
    y: int  # Center Y coordinate
    left: int
    top: int
    width: int
    height: int
    confidence: float


def validate_command_name(name: str) -> bool:
    """
    Validate that a command name contains only alphanumeric characters and underscores.
    
    Args:
        name: The command name to validate
        
    Returns:
        True if valid, False otherwise
    """
    # Max 32 chars: Telegram's own command-name limit, and it keeps the
    # overwrite_/delete_ callback_data well under Telegram's 64-byte cap.
    if not name or len(name) > 32:
        return False
    return bool(re.fullmatch(r'[a-zA-Z0-9_]+', name))


_EXACT_MATCH_SCORE = 1.0


def find_text_in_image(
    image: Image.Image, search_text: str, stop_on_exact: bool = False
) -> List[OCRMatch]:
    """
    Find all occurrences of text in an image using OCR with preprocessing.

    With ``stop_on_exact``, the remaining OCR passes are skipped once a pass
    reads exactly the searched text (ignoring case, spaces and punctuation).
    That is much faster, but a copy of the text that only a later pass can
    read is not returned, so leave it off when every match matters.
    """
    try:
        import pytesseract
    except ImportError:
        logger.error("pytesseract not installed")
        raise ImportError("pytesseract is required. Install: pip install pytesseract")

    _configure_tesseract(pytesseract)

    cleaned_search_text = search_text.strip()
    if not cleaned_search_text:
        return []

    normalized_search = _normalize_ocr_text(cleaned_search_text)
    compact_search = _compact_ocr_text(cleaned_search_text)
    search_words = _split_normalized_words(cleaned_search_text)
    max_window = max(1, min(max(len(search_words) + 2, 3), 8))
    scored_matches: list[tuple[float, OCRMatch]] = []

    try:
        for processed_image, upscale_factor, config in _build_ocr_passes(image):
            ocr_data = pytesseract.image_to_data(
                processed_image,
                output_type=pytesseract.Output.DICT,
                config=config,
            )
            words = _extract_ocr_words(ocr_data, upscale_factor)
            candidates = _build_phrase_candidates(words, max_window=max_window)
            for candidate in candidates:
                score = _score_ocr_candidate(
                    candidate["text"],
                    normalized_search,
                    compact_search,
                )
                if score is None:
                    continue
                match = OCRMatch(
                    text=candidate["text"],
                    x=candidate["x"],
                    y=candidate["y"],
                    left=candidate["left"],
                    top=candidate["top"],
                    width=candidate["width"],
                    height=candidate["height"],
                    confidence=max(candidate["confidence"], score * 100.0),
                )
                scored_matches.append((score, match))

            if stop_on_exact and any(
                score >= _EXACT_MATCH_SCORE for score, _ in scored_matches
            ):
                break

        matches = _dedupe_scored_matches(scored_matches)
        logger.info(f"OCR search: Found {len(matches)} occurrences of '{search_text}'")
        return matches

    except Exception as e:
        logger.error(f"OCR failed: {e}", exc_info=True)
        raise


_PHOTO_MAX_BYTES = 9_500_000  # Telegram takes photos up to 10 MB


def photo_bytes(image: Image.Image) -> io.BytesIO:
    """A picture as Telegram accepts it: PNG, or JPEG where the PNG is too big.

    A busy 4K screen or several monitors easily pass 10 MB as PNG.
    """
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    if buffer.tell() > _PHOTO_MAX_BYTES:
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=85)
    buffer.seek(0)
    return buffer


def grab_region(region: tuple[int, int, int, int]) -> Image.Image:
    """A picture of (left, top, width, height), also on a second monitor."""
    left, top, width, height = region
    if platform.system() == "Windows":
        from PIL import ImageGrab

        return ImageGrab.grab(bbox=(left, top, left + width, top + height), all_screens=True)
    import pyautogui

    return pyautogui.screenshot(region=region)


def wheel_delta(amount: int) -> int:
    """What pyautogui.scroll needs for ``amount`` steps of the mouse wheel.

    Windows counts one step as 120, so "scroll 5" used to move by a hair. Big
    numbers (the old default was 500) were already in Windows' own unit.
    """
    return amount * 120 if platform.system() == "Windows" and abs(amount) <= 50 else amount


def _configure_tesseract(pytesseract: Any) -> None:
    """Configure the Tesseract executable path on Windows when needed."""
    if platform.system() != "Windows":
        return

    try:
        pytesseract.get_tesseract_version()
        return
    except Exception:
        pass

    tesseract_paths = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
    ]
    for path in tesseract_paths:
        if os.path.exists(path):
            pytesseract.pytesseract.tesseract_cmd = path
            return


def _build_ocr_passes(image: Image.Image) -> List[tuple[Image.Image, int, str]]:
    """Create a small set of OCR-friendly image variants for button and screen text."""
    grayscale = ImageOps.grayscale(image)
    upscale_factor = 2
    base = grayscale.resize(
        (grayscale.width * upscale_factor, grayscale.height * upscale_factor),
        resample=Image.LANCZOS,
    )
    sharpened = base.filter(ImageFilter.SHARPEN)
    high_contrast = ImageOps.autocontrast(sharpened)
    thresholded = high_contrast.point(lambda px: 255 if px > 165 else 0)
    inverted = ImageOps.invert(thresholded)

    return [
        (base, upscale_factor, "--oem 3 --psm 11"),
        (high_contrast, upscale_factor, "--oem 3 --psm 6"),
        (thresholded, upscale_factor, "--oem 3 --psm 11"),
        (inverted, upscale_factor, "--oem 3 --psm 11"),
    ]


def _extract_ocr_words(ocr_data: dict[str, list[Any]], upscale_factor: int) -> List[dict[str, Any]]:
    """Normalize raw Tesseract word boxes into a simpler structure."""
    words: List[dict[str, Any]] = []
    for index, raw_text in enumerate(ocr_data.get("text", [])):
        text = str(raw_text).strip()
        normalized = _normalize_ocr_text(text)
        compact = _compact_ocr_text(text)
        if not compact:
            continue

        width = max(1, int(ocr_data["width"][index]) // upscale_factor)
        height = max(1, int(ocr_data["height"][index]) // upscale_factor)
        left = int(ocr_data["left"][index]) // upscale_factor
        top = int(ocr_data["top"][index]) // upscale_factor

        words.append(
            {
                "text": text,
                "normalized": normalized,
                "compact": compact,
                "left": left,
                "top": top,
                "width": width,
                "height": height,
                "x": left + width // 2,
                "y": top + height // 2,
                "confidence": _safe_float(ocr_data.get("conf", []), index),
                "line_key": (
                    ocr_data.get("block_num", [0])[index] if len(ocr_data.get("block_num", [])) > index else 0,
                    ocr_data.get("par_num", [0])[index] if len(ocr_data.get("par_num", [])) > index else 0,
                    ocr_data.get("line_num", [0])[index] if len(ocr_data.get("line_num", [])) > index else 0,
                ),
            }
        )

    return words


def _build_phrase_candidates(words: List[dict[str, Any]], max_window: int) -> List[dict[str, Any]]:
    """Build single-word and multi-word OCR candidates from nearby line text."""
    candidates: List[dict[str, Any]] = []
    for word in words:
        candidates.append(word)

    grouped_lines: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    for word in words:
        grouped_lines.setdefault(word["line_key"], []).append(word)

    for line_words in grouped_lines.values():
        ordered_words = sorted(line_words, key=lambda item: (item["left"], item["top"]))
        if len(ordered_words) < 2:
            continue

        for start in range(len(ordered_words)):
            for end in range(start + 2, min(len(ordered_words), start + max_window) + 1):
                chunk = ordered_words[start:end]
                left = min(item["left"] for item in chunk)
                top = min(item["top"] for item in chunk)
                right = max(item["left"] + item["width"] for item in chunk)
                bottom = max(item["top"] + item["height"] for item in chunk)
                phrase_text = " ".join(item["text"] for item in chunk)
                candidates.append(
                    {
                        "text": phrase_text,
                        "normalized": _normalize_ocr_text(phrase_text),
                        "compact": _compact_ocr_text(phrase_text),
                        "left": left,
                        "top": top,
                        "width": right - left,
                        "height": bottom - top,
                        "x": left + ((right - left) // 2),
                        "y": top + ((bottom - top) // 2),
                        "confidence": sum(item["confidence"] for item in chunk) / len(chunk),
                        "line_key": chunk[0]["line_key"],
                    }
                )

    return candidates


_MIN_SUBSTRING_MATCH_CHARS = 3


def _score_ocr_candidate(
    candidate_text: str,
    normalized_search: str,
    compact_search: str,
) -> Optional[float]:
    """Return a match score between 0 and 1, or None when not similar enough."""
    normalized_candidate = _normalize_ocr_text(candidate_text)
    compact_candidate = _compact_ocr_text(candidate_text)
    if not compact_candidate:
        return None

    if compact_candidate == compact_search:
        return _EXACT_MATCH_SCORE
    if normalized_candidate == normalized_search:
        return 0.99
    # Very short searches ("OK", "Run", "Yes") must match a whole OCR word:
    # as substrings they hit unrelated words ("Token", "Running", "Yesterday")
    # and the click lands on the wrong control.
    if len(compact_search) <= _MIN_SUBSTRING_MATCH_CHARS:
        return None
    # A longer text that contains it: the closer in length the better, and a
    # whole word ("Save as") beats a part of one ("Unsaved").
    share = len(compact_search) / len(compact_candidate)
    if normalized_search and f" {normalized_search} " in f" {normalized_candidate} ":
        return 0.93 + 0.05 * share
    if compact_search and compact_search in compact_candidate:
        return 0.88 + 0.04 * share

    compact_ratio = SequenceMatcher(None, compact_search, compact_candidate).ratio()
    normalized_ratio = SequenceMatcher(None, normalized_search, normalized_candidate).ratio()
    ratio = max(compact_ratio, normalized_ratio)

    if ratio >= 0.88:
        return ratio
    if ratio >= 0.76 and _token_overlap(normalized_search, normalized_candidate) >= 0.75:
        return ratio
    return None


def _token_overlap(left: str, right: str) -> float:
    """Measure how many search tokens appear in the OCR candidate."""
    left_tokens = left.split()
    right_tokens = set(right.split())
    if not left_tokens:
        return 0.0
    hits = sum(1 for token in left_tokens if token in right_tokens)
    return hits / len(left_tokens)


def _dedupe_scored_matches(scored_matches: List[tuple[float, OCRMatch]]) -> List[OCRMatch]:
    """Drop duplicate detections from multiple OCR passes while keeping the strongest hit."""
    ordered = sorted(
        scored_matches,
        key=lambda item: (
            -item[0],
            -item[1].confidence,
            item[1].top,
            item[1].left,
            item[1].width * item[1].height,
        ),
    )
    deduped: list[OCRMatch] = []
    for _, match in ordered:
        candidate_rect = (match.left, match.top, match.width, match.height, match.confidence)
        if any(_candidate_overlap(candidate_rect, (existing.left, existing.top, existing.width, existing.height, existing.confidence)) > 0.6 for existing in deduped):
            continue
        deduped.append(match)
    return deduped


def _normalize_ocr_text(value: str) -> str:
    """Normalize OCR text while preserving word boundaries for phrase matching."""
    cleaned = re.sub(r"[^a-z0-9]+", " ", value.lower())
    return " ".join(cleaned.split())


def _compact_ocr_text(value: str) -> str:
    """Normalize OCR text and strip separators for button-label matching."""
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _split_normalized_words(value: str) -> List[str]:
    """Split normalized OCR text into comparable words."""
    normalized = _normalize_ocr_text(value)
    if not normalized:
        return []
    return normalized.split()


def _safe_float(values: List[Any], index: int, default: float = -1.0) -> float:
    """Best-effort conversion for Tesseract confidence values."""
    if len(values) <= index:
        return default
    try:
        return float(values[index])
    except Exception:
        return default


def _candidate_overlap(
    left: tuple[int, int, int, int, float],
    right: tuple[int, int, int, int, float],
) -> float:
    """Compute overlap ratio using the smaller box as denominator."""
    lx, ly, lw, lh, _ = left
    rx, ry, rw, rh, _ = right

    inter_left = max(lx, rx)
    inter_top = max(ly, ry)
    inter_right = min(lx + lw, rx + rw)
    inter_bottom = min(ly + lh, ry + rh)
    if inter_right <= inter_left or inter_bottom <= inter_top:
        return 0.0

    intersection = (inter_right - inter_left) * (inter_bottom - inter_top)
    smaller_area = min(lw * lh, rw * rh)
    return intersection / max(smaller_area, 1)


def annotate_screenshot_with_markers(
    image: Image.Image,
    matches: List[OCRMatch]
) -> Image.Image:
    """
    Draw numbered markers on a screenshot at each match location.
    
    Args:
        image: PIL Image to annotate
        matches: List of OCRMatch objects to mark
        
    Returns:
        Annotated PIL Image
    """
    # Create a copy to avoid modifying original
    annotated = image.copy()
    draw = ImageDraw.Draw(annotated)
    
    # Try to load a font, fall back to default if not available
    try:
        font = ImageFont.truetype("arial.ttf", 24)
    except Exception:
        font = ImageFont.load_default()
    
    # Draw markers for each match
    for idx, match in enumerate(matches, start=1):
        # Draw clean bounding box outline around the element
        # This keeps the center (the icon itself) completely visible
        bbox_outline = [
            match.left - 2,
            match.top - 2,
            match.left + match.width + 2,
            match.top + match.height + 2
        ]
        draw.rectangle(bbox_outline, outline="red", width=2)
        
        # Prepare the number text
        number_text = str(idx)
        text_bbox = draw.textbbox((0, 0), number_text, font=font)
        text_width = text_bbox[2] - text_bbox[0]
        text_height = text_bbox[3] - text_bbox[1]
        
        # Position the text label tab at the top-left corner of the bounding box outline
        label_x = match.left - 2
        
        # Make sure the label doesn't go off the top of the screen
        label_y = match.top - 2 - text_height - 6
        if label_y < 0:
            label_y = match.top + match.height + 2  # Place it below if there's no room above
            
        bg_bbox = [
            label_x,
            label_y,
            label_x + text_width + 8,
            label_y + text_height + 8
        ]
        
        # Draw red label background with white text
        draw.rectangle(bg_bbox, fill="red")
        draw.text((label_x + 4, label_y + 2), number_text, fill="white", font=font)
    
    logger.info(f"Annotated screenshot with {len(matches)} markers")
    return annotated

# Key mapping for pyautogui
KEY_MAPPING = {
    'ctrl': 'ctrl',
    'control': 'ctrl',
    'alt': 'alt',
    'shift': 'shift',
    'win': 'win',
    'windows': 'win',
    'cmd': 'command',
    'command': 'command',
    'esc': 'escape',
    'escape': 'escape',
    'del': 'delete',
    'delete': 'delete',
    'backspace': 'backspace',
    'tab': 'tab',
    'enter': 'enter',
    'return': 'enter',
    'space': 'space',
    'up': 'up',
    'down': 'down',
    'left': 'left',
    'right': 'right',
    'pageup': 'pageup',
    'pagedown': 'pagedown',
    'home': 'home',
    'end': 'end',
    'insert': 'insert',
}

KEY_MAPPING.update({f"f{number}": f"f{number}" for number in range(1, 25)})
KEY_MAPPING.update({
    "plus": "+", "minus": "-", "comma": ",", "period": ".", "dot": ".", "spacebar": "space",
    "pgup": "pageup", "pgdn": "pagedown", "ins": "insert", "bksp": "backspace",
    "printscreen": "printscreen", "prtsc": "printscreen", "prtscr": "printscreen",
    "capslock": "capslock", "numlock": "numlock", "scrolllock": "scrolllock", "pause": "pause",
    "menu": "apps", "apps": "apps", "option": "option",
    "volumeup": "volumeup", "volumedown": "volumedown", "volumemute": "volumemute", "mute": "volumemute",
    "playpause": "playpause", "nexttrack": "nexttrack", "prevtrack": "prevtrack",
    "browserback": "browserback", "browserforward": "browserforward", "browserrefresh": "browserrefresh",
    "winleft": "winleft", "winright": "winright", "altleft": "altleft", "altright": "altright",
    "ctrlleft": "ctrlleft", "ctrlright": "ctrlright", "shiftleft": "shiftleft", "shiftright": "shiftright",
})
KEY_MAPPING.update({f"num{number}": f"num{number}" for number in range(10)})
# The rest of what pyautogui can press, under its own names.
KEY_MAPPING.update({name: name for name in (
    "accept", "add", "browserfavorites", "browserhome", "browsersearch", "browserstop", "clear", "convert",
    "decimal", "divide", "execute", "final", "fn", "hanguel", "hangul", "hanja", "help", "junja", "kana", "kanji",
    "launchapp1", "launchapp2", "launchmail", "launchmediaselect", "modechange", "multiply", "nonconvert",
    "optionleft", "optionright", "print", "prntscrn", "select", "separator", "sleep", "stop", "subtract", "yen",
)})


def map_keys_to_pyautogui(hotkey_str: str) -> List[str]:
    """
    Map a hotkey string (e.g., 'ctrl+c') to a list of pyautogui key names.

    Keys are separated by '+' or spaces; 'ctrl++' (or 'ctrl+plus') is Ctrl
    and the plus key. Raises ValueError for a key that doesn't exist, because
    pyautogui would press nothing and say nothing.
    """
    text = hotkey_str.strip().lower()
    if text == "+" or text.endswith("++"):
        text = text[:-1] + " plus"
    keys = text.replace("+", " ").split()

    mapped_keys = []
    for key in keys:
        if key in KEY_MAPPING:
            mapped_keys.append(KEY_MAPPING[key])
        elif len(key) == 1:  # Single character (letter/number)
            mapped_keys.append(key)
        else:
            raise ValueError(f"I don't know the key '{key}'. Examples: ctrl+c, alt+tab, win+d, f5, enter.")
    return mapped_keys


def _run_keyboard_only_action(
    pyautogui: Any,
    action: Callable[[], None],
    *,
    description: str,
) -> bool:
    """
    Run a keyboard-only PyAutoGUI action with a lock-screen-friendly fallback.

    PyAutoGUI raises FailSafeException whenever the mouse cursor is in a screen
    corner, even if the requested action only uses the keyboard. For scenarios
    like entering a Windows lock-screen PIN, retry once with FAILSAFE
    temporarily disabled while keeping the global default safety behavior for
    mouse actions.
    """
    _ensure_keyboard_automation_available()

    try:
        action()
        return False
    except pyautogui.FailSafeException:
        previous_failsafe = getattr(pyautogui, "FAILSAFE", True)
        if not previous_failsafe:
            raise

        logger.warning(
            "PyAutoGUI fail-safe triggered during keyboard-only action '%s'; "
            "retrying once with FAILSAFE disabled.",
            description,
        )
        pyautogui.FAILSAFE = False
        try:
            action()
            return True
        finally:
            pyautogui.FAILSAFE = previous_failsafe


def _paste_text_via_clipboard(pyautogui: Any, text: str) -> None:
    """Paste ``text`` with Ctrl+V, restoring the previous clipboard text after.

    ``pyautogui.write`` can only press keys that exist on a US keyboard and
    silently drops everything else (accents, Cyrillic, emoji, ...).
    """
    import pyperclip

    try:
        previous = pyperclip.paste()
    except Exception:
        previous = None
    try:
        pyperclip.copy(text)
        time.sleep(0.1)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.3)  # let the target app read the clipboard before restoring it
    finally:
        if previous is not None:
            try:
                pyperclip.copy(previous)
            except Exception:
                pass


def _type_text(pyautogui: Any, text: str, interval: float, method: str) -> None:
    """Type ``text``; non-ASCII text goes through the clipboard so nothing is dropped."""
    if text and not text.isascii():
        try:
            _paste_text_via_clipboard(pyautogui, text)
            return
        except ImportError:
            logger.warning("pyperclip unavailable; non-ASCII characters may be dropped")
    getattr(pyautogui, method)(text, interval=interval)


def write_text(pyautogui: Any, text: str, *, interval: float = 0.0) -> bool:
    """Type text via PyAutoGUI with a safe fail-safe retry for lock screens."""
    return _run_keyboard_only_action(
        pyautogui,
        lambda: _type_text(pyautogui, text, interval, "write"),
        description=f"write {len(text)} characters",
    )


def typewrite_text(pyautogui: Any, text: str, *, interval: float = 0.0) -> bool:
    """Type text via typewrite() with a safe fail-safe retry for lock screens."""
    return _run_keyboard_only_action(
        pyautogui,
        lambda: _type_text(pyautogui, text, interval, "typewrite"),
        description=f"typewrite {len(text)} characters",
    )


def press_key(pyautogui: Any, key: str) -> bool:
    """Press a key via PyAutoGUI with a safe fail-safe retry for lock screens."""
    return _run_keyboard_only_action(
        pyautogui,
        lambda: pyautogui.press(key),
        description=f"press '{key}'",
    )


def send_hotkey(pyautogui: Any, *keys: str) -> bool:
    """Send a hotkey via PyAutoGUI with a safe fail-safe retry for lock screens."""
    joined_keys = "+".join(keys)
    return _run_keyboard_only_action(
        pyautogui,
        lambda: pyautogui.hotkey(*keys),
        description=f"hotkey '{joined_keys}'",
    )


def _ensure_keyboard_automation_available() -> None:
    """Raise a clear error when Windows is on the secure lock-screen desktop."""
    if not is_windows_secure_input_desktop():
        return

    raise RuntimeError(
        "Windows is showing the secure lock screen, so synthetic keyboard input "
        "cannot reach the PIN box from this bot. Unlock the PC manually or via "
        "a remote desktop session first, then retry the command."
    )


def is_windows_secure_input_desktop() -> bool:
    """Return True when the active Windows input desktop is the secure Winlogon desktop."""
    desktop_name = get_windows_input_desktop_name()
    return bool(desktop_name) and desktop_name.lower() != "default"


def get_windows_input_desktop_name() -> Optional[str]:
    """Best-effort read of the active Windows input desktop name."""
    if platform.system() != "Windows":
        return None

    user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
    if user32 is None:
        return None

    hdesk = None
    try:
        hdesk = user32.OpenInputDesktop(0, False, 0x0001)
        if not hdesk:
            return None

        needed = ctypes.c_uint(0)
        user32.GetUserObjectInformationW(hdesk, _UOI_NAME, None, 0, ctypes.byref(needed))
        if needed.value <= 2:
            return None

        buffer = ctypes.create_unicode_buffer(needed.value)
        if not user32.GetUserObjectInformationW(
            hdesk,
            _UOI_NAME,
            buffer,
            ctypes.sizeof(buffer),
            ctypes.byref(needed),
        ):
            return None
        return buffer.value or None
    except Exception:
        logger.debug("Could not read the current Windows input desktop name", exc_info=True)
        return None
    finally:
        if hdesk:
            try:
                user32.CloseDesktop(hdesk)
            except Exception:
                logger.debug("Failed to close input desktop handle", exc_info=True)
