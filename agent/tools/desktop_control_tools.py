"""Tools for the fullscreen (desktop-wide) VLM agent.

Unlike vision_control_tools.py (which crops and bounds actions to one HWND),
these tools capture and interact with the entire desktop: desktop icons,
taskbar, system tray, notifications, native dialogs, and cross-window drag & drop.
"""

import base64
import ctypes
import logging
import os
import time
from io import BytesIO

import pyautogui
import pyperclip
from dotenv import load_dotenv
from langchain_core.tools import tool
from PIL import Image, ImageGrab

from agent.tools.vision_control_tools import (
    _DRAG_BUTTONS,
    _hold_modifiers,
    _parse_modifiers,
    _same_screen,
    _thumb,
)

load_dotenv()

_MAX_W = int(os.getenv("DESKTOP_MAX_W", "1920"))
_ALL_SCREENS = os.getenv("DESKTOP_ALL_SCREENS", "false").strip().lower() in ("1", "true", "yes", "on")

_SETTLE_INTERVAL = 0.5
_SETTLE_TIMEOUT = 4.0

# (origin_x, origin_y, scale, shown_w, shown_h) of the last capture_screen.
_SCREEN_META: tuple[int, int, float, int, int] | None = None


def _get_capture_origin() -> tuple[int, int]:
    """Return top-left virtual-screen coordinates of the grabbed image."""
    if not _ALL_SCREENS:
        return 0, 0
    # SM_XVIRTUALSCREEN = 76, SM_YVIRTUALSCREEN = 77
    user32 = ctypes.windll.user32
    return int(user32.GetSystemMetrics(76)), int(user32.GetSystemMetrics(77))


def _grab_screen() -> Image.Image:
    return ImageGrab.grab(all_screens=_ALL_SCREENS)


def _grab_screen_settled() -> tuple[Image.Image, float, bool]:
    t0 = time.monotonic()
    img = _grab_screen()
    thumb = _thumb(img)
    while time.monotonic() - t0 < _SETTLE_TIMEOUT:
        time.sleep(_SETTLE_INTERVAL)
        nxt = _grab_screen()
        nxt_thumb = _thumb(nxt)
        same = _same_screen(thumb, nxt_thumb)
        img, thumb = nxt, nxt_thumb
        if same:
            return img, time.monotonic() - t0, True
    return img, time.monotonic() - t0, False


def _to_desktop_xy(x, y) -> tuple[int, int]:
    if _SCREEN_META is None:
        raise RuntimeError("Call capture_screen first before using screen coordinates.")
    origin_x, origin_y, scale, w, h = _SCREEN_META
    fx, fy = float(x), float(y)
    if not (0 <= fx < w and 0 <= fy < h):
        raise RuntimeError(
            f"Point ({fx:.0f}, {fy:.0f}) is outside screenshot {w}x{h} px. "
            f"Use coordinates strictly within the latest capture_screen image."
        )
    return origin_x + int(fx * scale), origin_y + int(fy * scale)


@tool
def capture_screen(settle: bool = True) -> dict:
    """Capture a screenshot of the entire desktop (or all monitors if enabled).

    Waits briefly until the screen stops changing (settle=True) so you do not need
    to call waiting beforehand. Preserves aspect ratio (supports 16:9 and ultrawide)
    scaled down to DESKTOP_MAX_W. Read coordinates for *_screen tools directly from
    this image.

    Args:
        settle (bool): Wait until screen settles (default True, up to ~4 s).
    """
    global _SCREEN_META
    origin_x, origin_y = _get_capture_origin()
    if settle:
        img, waited, stable = _grab_screen_settled()
        settle_note = f", settled in {waited:.2f}s" if stable else f", NOT settled after {waited:.1f}s"
    else:
        img, settle_note = _grab_screen(), ""

    native_w, native_h = img.size
    scale = 1.0
    if _MAX_W > 0 and native_w > _MAX_W:
        scale = native_w / _MAX_W
        img = img.resize((_MAX_W, int(native_h / scale)), Image.Resampling.BILINEAR)

    _SCREEN_META = (origin_x, origin_y, scale, img.size[0], img.size[1])

    buf = BytesIO()
    img.save(buf, format="JPEG", quality=85)
    b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
    logging.info(
        f"[Desktop Agent] capture_screen: {img.size[0]}x{img.size[1]} px "
        f"(native {native_w}x{native_h}, scale {scale:.2f}, origin ({origin_x},{origin_y})){settle_note}"
    )
    return {
        "screenshot_data": b64,
        "mime_type": "image/jpeg",
        "width": img.size[0],
        "height": img.size[1],
    }


@tool
def click_screen(
    x: int,
    y: int,
    button: str = "left",
    modifiers: str = "",
) -> str:
    """Click at (x, y) read from the latest capture_screen image.

    Args:
        x (int): X coordinate on the latest capture_screen image.
        y (int): Y coordinate on the latest capture_screen image.
        button (str): 'left' (default), 'double', 'triple', 'right', or 'middle'.
        modifiers (str): Optional '+'-separated modifiers ('ctrl', 'shift', 'alt', 'win').
    """
    btn = (button or "left").strip().lower()
    if btn not in ("left", "double", "triple", "right", "middle"):
        return f"Ошибка: неизвестная кнопка '{button}'. Допустимо: left, double, triple, right, middle."
    try:
        _parse_modifiers(modifiers)
        sx, sy = _to_desktop_xy(x, y)
    except Exception as e:
        return f"Ошибка: {e}"
    with _hold_modifiers(modifiers):
        if btn == "double":
            pyautogui.doubleClick(sx, sy)
        elif btn == "triple":
            pyautogui.tripleClick(sx, sy)
        elif btn == "right":
            pyautogui.rightClick(sx, sy)
        elif btn == "middle":
            pyautogui.middleClick(sx, sy)
        else:
            pyautogui.click(sx, sy)
    time.sleep(0.3)
    mod_note = f" + {modifiers}" if modifiers else ""
    return f"Клик по экрану ({btn}{mod_note}) в ({x}, {y}) выполнен."


@tool
def move_screen(x: int, y: int, duration: float = 0.2) -> str:
    """Move (hover) the mouse cursor to (x, y) on the latest capture_screen image.

    Args:
        x (int): X coordinate on the latest capture_screen image.
        y (int): Y coordinate on the latest capture_screen image.
        duration (float): Movement duration in seconds (0.0 to 2.0, default 0.2).
    """
    try:
        sx, sy = _to_desktop_xy(x, y)
    except Exception as e:
        return f"Ошибка: {e}"
    dur = max(0.0, min(float(duration), 2.0))
    pyautogui.moveTo(sx, sy, duration=dur)
    time.sleep(0.25)
    return f"Курсор наведён на ({x}, {y})."


@tool
def drag_screen(
    from_x: int,
    from_y: int,
    to_x: int,
    to_y: int,
    button: str = "left",
    duration: float = 0.6,
    modifiers: str = "",
) -> str:
    """Drag across the desktop from (from_x, from_y) to (to_x, to_y).

    Use for cross-window drag-and-drop (e.g. Desktop file -> browser upload zone,
    Explorer -> Discord/Telegram), moving/resizing windows, sliders, and selection.

    Args:
        from_x (int): Start X on the latest capture_screen image.
        from_y (int): Start Y on the latest capture_screen image.
        to_x (int): End X on the latest capture_screen image.
        to_y (int): End Y on the latest capture_screen image.
        button (str): 'left' (default), 'right', or 'middle'.
        duration (float): Drag duration in seconds (0.1 to 3.0, default 0.6).
        modifiers (str): Optional '+'-separated modifiers ('ctrl', 'shift', 'alt', 'win').
    """
    btn = (button or "left").strip().lower()
    if btn not in _DRAG_BUTTONS:
        return f"Ошибка: неизвестная кнопка '{button}'. Допустимо: left, right, middle."
    try:
        _parse_modifiers(modifiers)
        sx1, sy1 = _to_desktop_xy(from_x, from_y)
        sx2, sy2 = _to_desktop_xy(to_x, to_y)
    except Exception as e:
        return f"Ошибка: {e}"

    dur = max(0.1, min(float(duration), 3.0))
    with _hold_modifiers(modifiers):
        pyautogui.moveTo(sx1, sy1)
        time.sleep(0.05)
        pyautogui.mouseDown(x=sx1, y=sy1, button=btn)
        try:
            time.sleep(0.08)
            pyautogui.moveTo(sx2, sy2, duration=dur, tween=pyautogui.easeInOutQuad)
            time.sleep(0.12)
        finally:
            pyautogui.mouseUp(button=btn)
    time.sleep(0.35)
    mod_note = f" + {modifiers}" if modifiers else ""
    return f"Перетаскивание по экрану ({btn}{mod_note}) из ({from_x}, {from_y}) в ({to_x}, {to_y}) выполнено."


@tool
def scroll_screen(
    x: int,
    y: int,
    direction: str = "down",
    amount: int = 5,
    modifiers: str = "",
) -> str:
    """Scroll the mouse wheel at (x, y) on the latest capture_screen image.

    Args:
        x (int): X coordinate on the latest capture_screen image.
        y (int): Y coordinate on the latest capture_screen image.
        direction (str): 'up' / 'down' / 'left' / 'right'.
        amount (int): Wheel notches (default 5).
        modifiers (str): Optional '+'-separated modifiers (e.g. 'ctrl' for zoom).
    """
    if direction not in ("up", "down", "left", "right"):
        return f"Ошибка: неизвестное направление '{direction}'."
    try:
        _parse_modifiers(modifiers)
        sx, sy = _to_desktop_xy(x, y)
    except Exception as e:
        return f"Ошибка: {e}"
    pyautogui.moveTo(sx, sy)
    ticks = max(1, int(amount)) * 120
    with _hold_modifiers(modifiers):
        if direction == "up":
            pyautogui.scroll(ticks)
        elif direction == "down":
            pyautogui.scroll(-ticks)
        elif direction == "left":
            pyautogui.hscroll(-ticks)
        else:
            pyautogui.hscroll(ticks)
    time.sleep(0.3)
    mod_note = f" + {modifiers}" if modifiers else ""
    return f"Прокрутка {direction}{mod_note} в точке ({x}, {y}) выполнена."


@tool
def press_keys(keys: str) -> str:
    """Send a global hotkey, single key, or paste text into the currently focused window.

    Examples: 'win+right' (snap window right), 'win+left', 'win+d' (show desktop),
    'alt+tab', 'enter', 'esc', 'ctrl+v', or any text string (pasted via clipboard
    to stay layout-independent).

    Args:
        keys (str): Key name, '+'-separated hotkey, or text to type/paste.
    """
    if not keys:
        return "Ошибка: пустая строка клавиш."
    raw = keys.strip()
    lower = raw.lower()
    parts = [p.strip() for p in lower.split("+")]
    try:
        if len(parts) > 1 and all(p in pyautogui.KEYBOARD_KEYS for p in parts):
            pyautogui.hotkey(*parts)
        elif lower in pyautogui.KEYBOARD_KEYS:
            pyautogui.press(lower)
        else:
            pyperclip.copy(keys)
            pyautogui.hotkey("ctrl", "v")
    except Exception as e:
        return f"Ошибка: {e}"
    time.sleep(0.3)
    return f"Нажатие/ввод '{keys}' выполнено."
