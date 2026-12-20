"""Numbered labels on a screenshot, so a model can click "7" instead of guessing pixels.

Smaller and local vision models read text on screen well but are poor at
giving exact pixel positions. This draws a numbered box on each thing that
can be clicked (from Windows UI Automation for the window in front, plus the
words OCR finds), sends that picture to the model, and keeps the list so
``click_label`` can click the centre of box N.

Nothing here clicks by itself; the AI's click tools do, exactly as
``click_on_screen`` already does.
"""

from __future__ import annotations

import logging
import platform
import time
from dataclasses import dataclass
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

MAX_LABELS = 80
LABELS_TTL_SECS = 120
UIA_DEPTH = 12
UIA_BUDGET_SECS = 3.0  # labels older than this may point at a screen that has changed
_CLICKABLE_TYPES = {
    "Button", "Edit", "MenuItem", "Hyperlink", "CheckBox", "RadioButton", "ComboBox",
    "ListItem", "TabItem", "TreeItem", "SplitButton", "Document",
}


@dataclass(frozen=True)
class Target:
    number: int
    kind: str
    name: str
    left: int
    top: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return self.left + self.width // 2, self.top + self.height // 2


_last: dict[int, tuple[float, list[Target]]] = {}


def _uia_targets(screen_w: int, screen_h: int) -> list[tuple[str, str, tuple[int, int, int, int]]]:
    """Clickable controls of the window in front (Windows only, best effort)."""
    if platform.system() != "Windows":
        return []
    try:
        from pywinauto import Desktop

        window = Desktop(backend="uia").get_active()
        try:
            # A depth limit keeps big windows (a browser page) from taking seconds.
            elements = window.descendants(depth=UIA_DEPTH)
        except TypeError:  # older pywinauto without depth
            elements = window.descendants()
        found = []
        started = time.time()
        for element in elements:
            if time.time() - started > UIA_BUDGET_SECS:
                break
            info = element.element_info
            kind = getattr(info, "control_type", "") or ""
            if kind not in _CLICKABLE_TYPES:
                continue
            rect = info.rectangle
            left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
            if right - left < 6 or bottom - top < 6 or right <= 0 or bottom <= 0 or left >= screen_w or top >= screen_h:
                continue
            if not element.is_visible():
                continue
            found.append((kind, (info.name or "").strip()[:60], (left, top, right - left, bottom - top)))
            if len(found) >= MAX_LABELS:
                break
        return found
    except Exception as exc:
        logger.debug("UI Automation labels unavailable: %s", exc)
        return []


def _ocr_targets(image: Image.Image) -> list[tuple[str, str, tuple[int, int, int, int]]]:
    """Words OCR can read, as a fallback for apps UI Automation can't see."""
    try:
        import pytesseract

        from pocket_desk_agent.automation_utils import _configure_tesseract

        _configure_tesseract(pytesseract)
        data = pytesseract.image_to_data(image.convert("L"), output_type=pytesseract.Output.DICT, config="--oem 3 --psm 11")
    except Exception as exc:
        logger.debug("OCR labels unavailable: %s", exc)
        return []
    found = []
    for i, raw in enumerate(data.get("text", [])):
        text = str(raw).strip()
        try:
            confidence = float(data["conf"][i])
        except (ValueError, TypeError, KeyError, IndexError):
            confidence = -1
        if len(text) < 2 or confidence < 60:
            continue
        box = (int(data["left"][i]), int(data["top"][i]), int(data["width"][i]), int(data["height"][i]))
        found.append(("Text", text[:60], box))
    return found


def _overlaps(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    cx, cy = bx + bw // 2, by + bh // 2
    return ax <= cx <= ax + aw and ay <= cy <= ay + ah


def build_targets(
    uia: list[tuple[str, str, tuple[int, int, int, int]]],
    ocr: list[tuple[str, str, tuple[int, int, int, int]]],
) -> list[Target]:
    """Controls first, then OCR words that don't fall inside a control, numbered from 1."""
    boxes: list[tuple[str, str, tuple[int, int, int, int]]] = list(uia)
    for word in ocr:
        if not any(_overlaps(existing[2], word[2]) for existing in boxes):
            boxes.append(word)
    boxes.sort(key=lambda item: (item[2][1] // 20, item[2][0]))  # reading order, row by row
    return [
        Target(number=i, kind=kind, name=name, left=box[0], top=box[1], width=box[2], height=box[3])
        for i, (kind, name, box) in enumerate(boxes[:MAX_LABELS], start=1)
    ]


def draw(image: Image.Image, targets: list[Target]) -> Image.Image:
    labeled = image.convert("RGB")
    canvas = ImageDraw.Draw(labeled)
    try:
        font = ImageFont.load_default(size=14)
    except TypeError:  # older Pillow
        font = ImageFont.load_default()
    for target in targets:
        right, bottom = target.left + target.width, target.top + target.height
        canvas.rectangle([target.left, target.top, right, bottom], outline=(255, 0, 140), width=2)
        tag = str(target.number)
        tag_w = 8 * len(tag) + 6
        canvas.rectangle([target.left, max(0, target.top - 16), target.left + tag_w, max(16, target.top)], fill=(255, 0, 140))
        canvas.text((target.left + 3, max(0, target.top - 16)), tag, fill=(255, 255, 255), font=font)
    return labeled


def describe(targets: list[Target]) -> str:
    lines = []
    for t in targets:
        name = f" '{t.name}'" if t.name else ""
        lines.append(f"{t.number}: {t.kind}{name}")
    return "\n".join(lines)


def capture(user_id: int) -> tuple[Image.Image, list[Target]]:
    """Take a screenshot, label it, and remember the labels for this user."""
    import pyautogui

    image = pyautogui.screenshot()
    targets = build_targets(_uia_targets(image.width, image.height), _ocr_targets(image))
    _last[user_id] = (time.time(), targets)
    return draw(image, targets), targets


def remember(user_id: int, targets: list[Target]) -> None:
    _last[user_id] = (time.time(), targets)


def target_for(user_id: int, number: int) -> tuple[Optional[Target], str]:
    """Box ``number`` from this user's latest labeled screenshot, if still fresh."""
    entry = _last.get(user_id)
    if entry is None:
        return None, "Take a labeled screenshot first (capture_labeled_screenshot)."
    taken, targets = entry
    if time.time() - taken > LABELS_TTL_SECS:
        return None, "The labels are more than 2 minutes old. Take a new labeled screenshot first."
    for target in targets:
        if target.number == number:
            return target, ""
    return None, f"There's no label {number}. The last screenshot had labels 1 to {len(targets)}."
