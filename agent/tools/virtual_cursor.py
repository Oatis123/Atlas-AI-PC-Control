"""Virtual second-cursor input engine for Windows.

Animates an independent on-screen agent cursor via `emit_agent_event` while keeping
the user's real hardware mouse free. At the exact moment of a click or scroll,
performs an atomic Win32 `save -> SetCursorPos -> SendInput -> restore` cycle in
just a few milliseconds so it works universally across browsers, Electron, UWP,
and native apps without hijacking the pointer.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import math
import os
import time

import pyautogui

from utils.agent_events import emit_agent_event

_USER32 = ctypes.windll.user32

# Win32 SendInput constants
_INPUT_MOUSE = 0
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x01000
_MOUSEEVENTF_VIRTUALDESK = 0x4000
_MOUSEEVENTF_ABSOLUTE = 0x8000

_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79

_WM_MOUSEMOVE = 0x0200
_VK_LBUTTON = 0x01
_VK_RBUTTON = 0x02
_VK_MBUTTON = 0x04

_BUTTON_FLAGS = {
    "left": (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP),
    "right": (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP),
    "middle": (_MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP),
}

_TRAVEL_MIN_S = 0.28
_TRAVEL_MAX_S = 0.52
_TRAVEL_SPEED_PX_S = 1500.0
_TRAVEL_ARRIVE_PAD_S = 0.03
_USER_BUTTON_WAIT_S = 1.5

_last_agent_pos: tuple[int, int] | None = None


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


def _is_enabled() -> bool:
    return os.getenv("VIRTUAL_CURSOR_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _get_cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    if _USER32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    pos = pyautogui.position()
    return int(pos.x), int(pos.y)


def _set_cursor_pos(x: int, y: int) -> None:
    _USER32.SetCursorPos(int(x), int(y))


def _to_virtual_desk_abs(sx: int, sy: int, vrect: tuple[int, int, int, int] | None = None) -> tuple[int, int]:
    """Map physical desktop coordinates (including negative multi-monitor coords)
    into Win32 SendInput 0..65535 VIRTUALDESK space."""
    if vrect is None:
        vx = int(_USER32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
        vy = int(_USER32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
        vw = int(_USER32.GetSystemMetrics(_SM_CXVIRTUALSCREEN))
        vh = int(_USER32.GetSystemMetrics(_SM_CYVIRTUALSCREEN))
    else:
        vx, vy, vw, vh = vrect
    abs_x = int(round((int(sx) - vx) * 65535.0 / max(1, vw - 1)))
    abs_y = int(round((int(sy) - vy) * 65535.0 / max(1, vh - 1)))
    return max(0, min(65535, abs_x)), max(0, min(65535, abs_y))


def _send_mouse_move_abs(sx: int, sy: int) -> None:
    """Move cursor using native Win32 SendInput so WinUI/DirectInk/canvas apps
    (like Windows 11 Paint) receive genuine pointer-move events during drags."""
    abs_x, abs_y = _to_virtual_desk_abs(sx, sy)
    inp = _INPUT(
        type=_INPUT_MOUSE,
        mi=_MOUSEINPUT(
            dx=abs_x,
            dy=abs_y,
            mouseData=0,
            dwFlags=_MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=None,
        ),
    )
    _USER32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_mouse_event(flags: int, mouse_data: int = 0) -> None:
    inp = _INPUT(
        type=_INPUT_MOUSE,
        mi=_MOUSEINPUT(
            dx=0,
            dy=0,
            mouseData=ctypes.c_uint32(mouse_data).value,
            dwFlags=flags,
            time=0,
            dwExtraInfo=None,
        ),
    )
    _USER32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _wait_for_user_mouse_release(timeout: float = _USER_BUTTON_WAIT_S) -> None:
    """Avoid breaking a user's active drag/selection if they are holding a button."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        held = any(
            (_USER32.GetAsyncKeyState(vk) & 0x8000) != 0
            for vk in (_VK_LBUTTON, _VK_RBUTTON, _VK_MBUTTON)
        )
        if not held:
            return
        time.sleep(0.02)


def _compute_travel_duration(sx: int, sy: int) -> float:
    global _last_agent_pos
    if _last_agent_pos is None:
        return 0.28
    dist = math.hypot(sx - _last_agent_pos[0], sy - _last_agent_pos[1])
    if dist < 8:
        return 0.0
    return max(_TRAVEL_MIN_S, min(_TRAVEL_MAX_S, dist / _TRAVEL_SPEED_PX_S))


def _animate_virtual_travel(sx: int, sy: int, duration: float | None = None) -> None:
    global _last_agent_pos
    dur = _compute_travel_duration(sx, sy) if duration is None else max(0.0, float(duration))
    emit_agent_event(
        {
            "type": "cursor_move",
            "x": int(sx),
            "y": int(sy),
            "duration_ms": int(round(dur * 1000)),
        }
    )
    _last_agent_pos = (int(sx), int(sy))
    if dur > 0:
        time.sleep(dur + _TRAVEL_ARRIVE_PAD_S)


def _post_wm_mousemove(hwnd: int, sx: int, sy: int) -> bool:
    """Send a background WM_MOUSEMOVE to a specific HWND without touching OS cursor."""
    pt = wintypes.POINT(int(sx), int(sy))
    if not _USER32.ScreenToClient(int(hwnd), ctypes.byref(pt)):
        return False
    lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
    return bool(_USER32.PostMessageW(int(hwnd), _WM_MOUSEMOVE, 0, lparam))


def virtual_click(sx: int, sy: int, button: str = "left") -> None:
    """Glide the second cursor to (sx, sy), then perform an atomic click-and-restore."""
    btn = (button or "left").strip().lower()
    if not _is_enabled():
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
        return

    _animate_virtual_travel(sx, sy)
    emit_agent_event({"type": "cursor_click", "x": int(sx), "y": int(sy), "button": btn})

    _wait_for_user_mouse_release()
    saved_x, saved_y = _get_cursor_pos()

    if btn == "double":
        down, up = _BUTTON_FLAGS["left"]
        clicks = 2
    elif btn == "triple":
        down, up = _BUTTON_FLAGS["left"]
        clicks = 3
    else:
        down, up = _BUTTON_FLAGS.get(btn, _BUTTON_FLAGS["left"])
        clicks = 1

    try:
        _send_mouse_move_abs(sx, sy)
        _set_cursor_pos(sx, sy)
        time.sleep(0.006)
        for i in range(clicks):
            _send_mouse_event(down)
            time.sleep(0.006)
            _send_mouse_event(up)
            if i + 1 < clicks:
                time.sleep(0.03)
    finally:
        # Restore the user's real pointer immediately after the click finishes.
        try:
            _set_cursor_pos(saved_x, saved_y)
        except Exception as exc:
            logging.debug(f"[VirtualCursor] Failed to restore pointer: {exc}")


def virtual_move(
    sx: int,
    sy: int,
    duration: float = 0.2,
    hwnd: int | None = None,
) -> None:
    """Move the second cursor to (sx, sy) for hover actions.

    When `hwnd` is given, posts WM_MOUSEMOVE directly to the window so the user's
    real mouse is never moved. Without `hwnd` (desktop-wide hover), falls back to
    moving the OS pointer briefly only if needed.
    """
    dur = max(0.0, min(float(duration), 2.0))
    if not _is_enabled():
        pyautogui.moveTo(sx, sy, duration=dur)
        return

    _animate_virtual_travel(sx, sy, duration=dur)
    if hwnd:
        _post_wm_mousemove(hwnd, sx, sy)
    else:
        _wait_for_user_mouse_release()
        _set_cursor_pos(sx, sy)


def virtual_scroll(sx: int, sy: int, direction: str, amount: int = 5) -> None:
    """Glide the second cursor to (sx, sy), then perform an atomic scroll-and-restore."""
    ticks = max(1, int(amount)) * 120
    if not _is_enabled():
        pyautogui.moveTo(sx, sy)
        if direction == "up":
            pyautogui.scroll(ticks)
        elif direction == "down":
            pyautogui.scroll(-ticks)
        elif direction == "left":
            pyautogui.hscroll(-ticks)
        else:
            pyautogui.hscroll(ticks)
        return

    _animate_virtual_travel(sx, sy)
    emit_agent_event(
        {
            "type": "cursor_click",
            "x": int(sx),
            "y": int(sy),
            "button": "scroll",
            "direction": direction,
        }
    )

    _wait_for_user_mouse_release()
    saved_x, saved_y = _get_cursor_pos()

    if direction == "up":
        flag, delta = _MOUSEEVENTF_WHEEL, ticks
    elif direction == "down":
        flag, delta = _MOUSEEVENTF_WHEEL, -ticks
    elif direction == "left":
        flag, delta = _MOUSEEVENTF_HWHEEL, -ticks
    else:
        flag, delta = _MOUSEEVENTF_HWHEEL, ticks

    try:
        _send_mouse_move_abs(sx, sy)
        _set_cursor_pos(sx, sy)
        time.sleep(0.006)
        _send_mouse_event(flag, delta)
        time.sleep(0.004)
    finally:
        try:
            _set_cursor_pos(saved_x, saved_y)
        except Exception as exc:
            logging.debug(f"[VirtualCursor] Failed to restore pointer after scroll: {exc}")


def virtual_drag(
    sx1: int,
    sy1: int,
    sx2: int,
    sy2: int,
    button: str = "left",
    duration: float = 0.5,
    settle_down_s: float = 0.06,
    settle_up_s: float = 0.06,
) -> None:
    """Glide the second cursor to the start point, drag smoothly, then restore user pointer."""
    btn = (button or "left").strip().lower()
    dur = max(0.1, min(float(duration), 3.0))
    if not _is_enabled():
        pyautogui.moveTo(sx1, sy1)
        time.sleep(0.05)
        pyautogui.mouseDown(x=sx1, y=sy1, button=btn)
        try:
            time.sleep(settle_down_s)
            pyautogui.moveTo(sx2, sy2, duration=dur, tween=pyautogui.easeInOutQuad)
            time.sleep(settle_up_s)
        finally:
            pyautogui.mouseUp(button=btn)
        return

    _animate_virtual_travel(sx1, sy1)
    emit_agent_event(
        {
            "type": "cursor_drag",
            "from_x": int(sx1),
            "from_y": int(sy1),
            "to_x": int(sx2),
            "to_y": int(sy2),
            "duration_ms": int(round(dur * 1000)),
            "button": btn,
        }
    )

    _wait_for_user_mouse_release()
    saved_x, saved_y = _get_cursor_pos()
    down, up = _BUTTON_FLAGS.get(btn, _BUTTON_FLAGS["left"])

    global _last_agent_pos
    try:
        _send_mouse_move_abs(sx1, sy1)
        _set_cursor_pos(sx1, sy1)
        time.sleep(0.02)
        _send_mouse_event(down)
        try:
            time.sleep(settle_down_s)
            steps = max(12, int(dur * 60))
            step_sleep = dur / steps
            for step in range(1, steps + 1):
                t = step / steps
                # Ease-in-out quadratic curve matching pyautogui.easeInOutQuad
                eased = 2 * t * t if t < 0.5 else 1 - ((-2 * t + 2) ** 2) / 2
                cx = int(round(sx1 + (sx2 - sx1) * eased))
                cy = int(round(sy1 + (sy2 - sy1) * eased))
                _send_mouse_move_abs(cx, cy)
                time.sleep(step_sleep)
            # Ensure exact landing on the target pixel before button release
            _send_mouse_move_abs(sx2, sy2)
            time.sleep(settle_up_s)
        finally:
            _send_mouse_event(up)
        _last_agent_pos = (int(sx2), int(sy2))
    finally:
        try:
            _set_cursor_pos(saved_x, saved_y)
        except Exception as exc:
            logging.debug(f"[VirtualCursor] Failed to restore pointer after drag: {exc}")
