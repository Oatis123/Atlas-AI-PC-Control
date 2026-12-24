"""Tools for the screenshot-driven (VLM) window agent.

The window agent SEES a screenshot of the target window and acts on it by pixel
coordinates read straight from that image — no element tree, no element IDs. Works
for any window: native apps, Chromium/Electron apps (Spotify, Discord), games, canvas UIs.
"""

import base64
import logging
import time
from contextlib import contextmanager
from io import BytesIO

from PIL import Image, ImageChops, ImageGrab
from langchain_core.tools import tool

import pyautogui

from agent.tools.pc_control_tools import _get_window_by_name, _focus_window

_MAX_W = 1280

# Ожидание «устаканивания» экрана: два кадра с интервалом сравниваются по уменьшенным
# копиям (сравнение ~3 мс, дорогой только сам grab ~75 мс). Пока кадры отличаются —
# ждём дальше, но не дольше _SETTLE_TIMEOUT (видео/анимация никогда не замирают).
_SETTLE_INTERVAL = 0.5
_SETTLE_TIMEOUT = 4.0
_THUMB_REDUCE = 8          # во сколько раз уменьшаем кадр для сравнения
_PIXEL_DELTA = 16          # разница яркости (0..255), с которой пиксель считается изменённым
_CHANGED_FRACTION = 0.003  # доля изменённых пикселей, ниже которой экран считается тем же
                           # (мигающий курсор и шум не должны мешать)
# hwnd -> (scale, shown_w, shown_h) of the last capture_window for that window.
# Keyed by HWND, not by name: titles change (Spotify renames its window per track).
_CAPTURE_META: dict = {}


def _resolve_window(name: str):
    """Bring the window forward and return (hwnd, current screen rectangle)."""
    win = _get_window_by_name(name)
    _focus_window(win)
    r = win.rectangle()
    if r.width() <= 0 or r.height() <= 0:
        raise RuntimeError(f"Окно '{name}' свернуто или имеет нулевой размер.")
    return win.handle, r


_MODIFIER_ALIASES = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "win": "win",
    "windows": "win",
}

_DRAG_BUTTONS = ("left", "right", "middle")


def _parse_modifiers(modifiers: str) -> list[str]:
    if not modifiers:
        return []
    keys: list[str] = []
    for raw in modifiers.split("+"):
        token = raw.strip().lower()
        if not token:
            continue
        norm = _MODIFIER_ALIASES.get(token)
        if norm is None:
            raise ValueError(
                f"unsupported modifier '{raw.strip()}'. Allowed: ctrl, shift, alt, win."
            )
        if norm not in keys:
            keys.append(norm)
    return keys


@contextmanager
def _hold_modifiers(modifiers: str):
    keys = _parse_modifiers(modifiers)
    pressed: list[str] = []
    try:
        for key in keys:
            pyautogui.keyDown(key)
            pressed.append(key)
        if pressed:
            time.sleep(0.03)
        yield
    finally:
        for key in reversed(pressed):
            try:
                pyautogui.keyUp(key)
            except Exception:
                logging.warning(f"[Window Agent] Failed to release modifier '{key}'")


def _map_point(hwnd, r, name: str, x, y) -> tuple[int, int]:
    """Map an (x, y) read off the last screenshot to absolute screen coordinates.
    Refuses points outside that screenshot: such a click lands on whatever is
    beyond the window (e.g. the taskbar button, which minimizes the app)."""
    meta = _CAPTURE_META.get(hwnd)
    if meta is None:
        raise RuntimeError(f"Сначала сделай capture_window для окна '{name}'.")
    scale, w, h = meta
    x, y = float(x), float(y)
    if not (0 <= x < w and 0 <= y < h):
        raise RuntimeError(
            f"Точка ({x:.0f}, {y:.0f}) вне скриншота {w}x{h} px. "
            f"Бери координаты только внутри последней картинки из capture_window."
        )
    return r.left + int(x * scale), r.top + int(y * scale)


def _to_screen(name: str, x, y) -> tuple[int, int]:
    hwnd, r = _resolve_window(name)
    return _map_point(hwnd, r, name, x, y)


def _grab(r):
    return ImageGrab.grab(bbox=(r.left, r.top, r.right, r.bottom), all_screens=True)


def _thumb(img: Image.Image) -> Image.Image:
    return img.reduce(_THUMB_REDUCE).convert("L")


def _same_screen(a: Image.Image, b: Image.Image) -> bool:
    if a.size != b.size:  # окно изменило размер — точно не устоялось
        return False
    changed = sum(ImageChops.difference(a, b).histogram()[_PIXEL_DELTA:])
    return changed <= a.width * a.height * _CHANGED_FRACTION


def _grab_settled(r):
    """Кадр окна после того, как экран перестал меняться (два подряд одинаковых кадра
    с интервалом _SETTLE_INTERVAL). Возвращает (кадр, секунд ожидания, устоялся ли)."""
    t0 = time.monotonic()
    img = _grab(r)
    thumb = _thumb(img)
    while time.monotonic() - t0 < _SETTLE_TIMEOUT:
        time.sleep(_SETTLE_INTERVAL)
        nxt = _grab(r)
        nxt_thumb = _thumb(nxt)
        same = _same_screen(thumb, nxt_thumb)
        img, thumb = nxt, nxt_thumb
        if same:
            return img, time.monotonic() - t0, True
    return img, time.monotonic() - t0, False


@tool
def capture_window(name: str, settle: bool = True) -> dict:
    """
    Скриншотит указанное окно и возвращает картинку для анализа. Первый скриншот
    уже приложен к задаче; вызывай это после действий, чтобы увидеть результат.
    Сам дожидается, пока экран перестанет меняться (загрузка страницы, анимация),
    поэтому перед ним НЕ нужно звать waiting. Возвращает изображение и его размер
    в пикселях — координаты для click_window / move_window / drag_window / scroll_window бери прямо с этой картинки.

    Args:
        name (str): Часть заголовка окна (например 'Spotify Premium').
        settle (bool): Ждать, пока экран устоится (по умолчанию True, до ~4 с).
    """
    hwnd, r = _resolve_window(name)
    if settle:
        img, waited, stable = _grab_settled(r)
        settle_note = f", устоялся за {waited:.2f}с" if stable else f", НЕ устоялся за {waited:.1f}с (анимация/видео?)"
    else:
        img, settle_note = _grab(r), ""
    native_w, native_h = img.size

    scale = 1.0
    if native_w > _MAX_W:
        scale = native_w / _MAX_W
        img = img.resize((_MAX_W, int(native_h / scale)), Image.Resampling.BILINEAR)
    _CAPTURE_META[hwnd] = (scale, img.size[0], img.size[1])

    buf = BytesIO()
    img.save(buf, format="JPEG", quality=85)
    b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
    logging.info(
        f"[Window Agent] capture_window '{name}': {img.size[0]}x{img.size[1]} px (scale {scale:.2f}){settle_note}"
    )
    return {
        "screenshot_data": b64,
        "mime_type": "image/jpeg",
        "width": img.size[0],
        "height": img.size[1],
    }


@tool
def click_window(
    name: str,
    x: int,
    y: int,
    button: str = "left",
    modifiers: str = "",
) -> str:
    """Click at (x, y) read from the latest capture_window screenshot.

    Aim for the CENTER of the target element (button, link, input, list item).

    Args:
        name (str): Exact window title passed to you.
        x (int): X coordinate on the latest capture_window image.
        y (int): Y coordinate on the latest capture_window image.
        button (str): 'left' (default), 'double', 'triple' (select line/paragraph),
            'right' (context menu), or 'middle' (open in new tab / close tab).
        modifiers (str): Optional '+'-separated modifier keys held during the click,
            e.g. 'ctrl', 'shift', 'alt', 'ctrl+shift' (Ctrl+click multi-select, Shift+click range).
    """
    btn = (button or "left").strip().lower()
    if btn not in ("left", "double", "triple", "right", "middle"):
        return f"Ошибка: неизвестная кнопка '{button}'. Допустимо: left, double, triple, right, middle."
    try:
        _parse_modifiers(modifiers)
        sx, sy = _to_screen(name, x, y)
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
    return f"Клик ({btn}{mod_note}) по ({x}, {y}) выполнен."


@tool
def move_window(name: str, x: int, y: int, duration: float = 0.2) -> str:
    """Move (hover) the mouse cursor to (x, y) without clicking.

    Useful for tooltips, hover-only buttons, dropdown menus that open on mouseover,
    or moving the cursor away from an element.

    Args:
        name (str): Exact window title passed to you.
        x (int): X coordinate on the latest capture_window image.
        y (int): Y coordinate on the latest capture_window image.
        duration (float): Movement duration in seconds (0.0 to 2.0, default 0.2).
    """
    try:
        sx, sy = _to_screen(name, x, y)
    except Exception as e:
        return f"Ошибка: {e}"
    dur = max(0.0, min(float(duration), 2.0))
    pyautogui.moveTo(sx, sy, duration=dur)
    time.sleep(0.25)
    return f"Курсор наведён на ({x}, {y})."


@tool
def drag_window(
    name: str,
    from_x: int,
    from_y: int,
    to_x: int,
    to_y: int,
    button: str = "left",
    duration: float = 0.5,
    modifiers: str = "",
) -> str:
    """Press and drag from (from_x, from_y) to (to_x, to_y), then release.

    Covers drag-and-drop, moving sliders/scrollbars, selecting text ranges,
    resizing split panes, panning maps/canvases, and swipes (use duration ~0.2).

    Args:
        name (str): Exact window title passed to you.
        from_x (int): Start X coordinate on the latest capture_window image.
        from_y (int): Start Y coordinate on the latest capture_window image.
        to_x (int): End X coordinate on the latest capture_window image.
        to_y (int): End Y coordinate on the latest capture_window image.
        button (str): Mouse button to hold: 'left' (default), 'right', or 'middle'.
        duration (float): Drag duration in seconds (0.1 to 3.0, default 0.5).
        modifiers (str): Optional '+'-separated modifier keys held during drag,
            e.g. 'ctrl' (copy-drag) or 'shift' (constrained drag).
    """
    btn = (button or "left").strip().lower()
    if btn not in _DRAG_BUTTONS:
        return f"Ошибка: неизвестная кнопка '{button}'. Допустимо: left, right, middle."
    try:
        _parse_modifiers(modifiers)
        hwnd, r = _resolve_window(name)
        sx1, sy1 = _map_point(hwnd, r, name, from_x, from_y)
        sx2, sy2 = _map_point(hwnd, r, name, to_x, to_y)
    except Exception as e:
        return f"Ошибка: {e}"

    dur = max(0.1, min(float(duration), 3.0))
    with _hold_modifiers(modifiers):
        pyautogui.moveTo(sx1, sy1)
        time.sleep(0.05)
        pyautogui.mouseDown(x=sx1, y=sy1, button=btn)
        try:
            # Brief hold after press and before release helps Electron/HTML5 apps latch drag & drop.
            time.sleep(0.06)
            pyautogui.moveTo(sx2, sy2, duration=dur, tween=pyautogui.easeInOutQuad)
            time.sleep(0.06)
        finally:
            pyautogui.mouseUp(button=btn)
    time.sleep(0.3)
    mod_note = f" + {modifiers}" if modifiers else ""
    return f"Перетаскивание ({btn}{mod_note}) из ({from_x}, {from_y}) в ({to_x}, {to_y}) выполнено."


@tool
def scroll_window(
    name: str,
    x: int,
    y: int,
    direction: str = "down",
    amount: int = 5,
    modifiers: str = "",
) -> str:
    """Scroll the mouse wheel at (x, y) read from the latest capture_window screenshot.

    Args:
        name (str): Exact window title passed to you.
        x (int): X coordinate on the latest capture_window image (what to scroll over).
        y (int): Y coordinate on the latest capture_window image.
        direction (str): 'up' / 'down' / 'left' / 'right'.
        amount (int): Scroll strength (wheel notches), default 5.
        modifiers (str): Optional '+'-separated modifier keys, e.g. 'ctrl' for zoom in/out.
    """
    if direction not in ("up", "down", "left", "right"):
        return f"Ошибка: неизвестное направление '{direction}'."
    try:
        _parse_modifiers(modifiers)
        sx, sy = _to_screen(name, x, y)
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
