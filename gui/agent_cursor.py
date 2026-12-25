"""Independent second cursor overlay for Atlas agents — oatis-style v4.1 (Carbon).

Visual language ("Chassis & Display" + sleek SkyDive-inspired dart pointer):
- Sculpted Carbon dart silhouette (`#141416` fill) with a crisp `1.6px` `#F0F0F3`
  outer contour so it stays unmistakable on both dark Carbon and light surfaces.
- Compact Carbon badge (`#141416`, `1px` `#383842`, `6px` radius, `Golos Text`)
  trailing smoothly with subtle critically-damped lag.
- Silky 120 Hz motion with subpixel rendering (eliminates 1px stepping during
  deceleration), smooth S-curve easing (`InOutCubic`), organic quadratic Bezier
  flight arcs, gentle velocity banking, crisp square pixel trail marks, tactile
  press compression, precision reticle pulse, scroll chevron feedback, and soft
  fade-in / fade-out.

Marked with WDA_EXCLUDEFROMCAPTURE so VLM screenshots never see it, and
WS_EX_TRANSPARENT so all user clicks and drags pass straight through.
"""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
import logging
import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QWidget

# oatis-style v4.1 Carbon tokens
BG = QColor("#0B0B0C")
SURFACE = QColor("#141416")
LINE_STRONG = QColor("#383842")
TEXT = QColor("#F0F0F3")
GLACIER = QColor("#86B3E6")
CORAL = QColor("#F77A5E")
OCHRE = QColor("#E8AC4F")

_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOPMOST = 0x00000008
_WS_EX_NOACTIVATE = 0x08000000

_HWND_TOPMOST = ctypes.c_void_p(-1)
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020

_USER32 = ctypes.windll.user32
_SET_WINDOW_POS = _USER32.SetWindowPos
_SET_WINDOW_POS.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
_SET_WINDOW_POS.restype = wintypes.BOOL


def pin_window_topmost(hwnd: int, *, frame_changed: bool = False) -> bool:
    """Keep a Win32 window strictly in the topmost z-order band without stealing focus."""
    if not hwnd:
        return False
    flags = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE
    if frame_changed:
        flags |= _SWP_FRAMECHANGED
    try:
        return bool(_SET_WINDOW_POS(wintypes.HWND(hwnd), _HWND_TOPMOST, 0, 0, 0, 0, flags))
    except Exception:
        return False

# Local coordinates of the cursor tip inside this widget (room for click ring + trail)
_HOT_X = 44
_HOT_Y = 44

# Badge placement relative to the dart tip
_TAG_DX = 16
_TAG_DY = 17
_TAG_H = 24
_PAD = 6

# Motion timings
_TICK_MS = 8                # ~120 Hz smooth animation loop
_FADE_IN_S = 0.16
_FADE_OUT_S = 0.14
_CLICK_RING_S = 0.34
_PRESS_ANIM_S = 0.19
_SCROLL_ANIM_S = 0.30
_TRAIL_TTL_S = 0.16
_TRAIL_MAX = 6

_CLICK_RING_MIN_R = 4.0
_CLICK_RING_MAX_R = 18.5


def _build_dart_path() -> QPainterPath:
    """Sleek SkyDive-inspired geometric dart pointer with crisp tip at (0, 0).

    Clean swept wings and a subtle concave tail notch — no bulky stem and no
    clutter inside the Carbon fill.
    """
    path = QPainterPath()
    path.moveTo(0.0, 0.0)
    # Left swept wing
    path.cubicTo(1.2, 5.8, 2.5, 11.8, 4.1, 17.6)
    # Soft corner into concave base notch
    path.quadTo(4.4, 18.8, 5.4, 17.9)
    path.quadTo(7.4, 15.0, 9.2, 13.0)
    # Notch into right swept wing
    path.quadTo(12.2, 12.2, 16.4, 11.4)
    path.quadTo(17.7, 11.1, 16.7, 10.2)
    # Right edge back to crisp precision tip
    path.cubicTo(11.6, 6.7, 5.8, 3.2, 0.0, 0.0)
    path.closeSubpath()
    return path


_DART_PATH = _build_dart_path()


def _ease_out_cubic(t: float) -> float:
    return 1.0 - (1.0 - t) ** 3


def _ease_in_out_cubic(t: float) -> float:
    return 4 * t * t * t if t < 0.5 else 1.0 - ((-2 * t + 2) ** 3) / 2.0


def _ease_glide(t: float) -> float:
    """Silky S-curve: gentle acceleration into a long, smooth deceleration."""
    # Blend InOutCubic with OutCubic so start feels responsive yet completely jerk-free
    return 0.72 * _ease_in_out_cubic(t) + 0.28 * _ease_out_cubic(t)


def _lerp_color(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(
        int(round(a.red() + (b.red() - a.red()) * t)),
        int(round(a.green() + (b.green() - a.green()) * t)),
        int(round(a.blue() + (b.blue() - a.blue()) * t)),
        int(round(a.alpha() + (b.alpha() - a.alpha()) * t)),
    )


def phys_to_logical(px: float, py: float, screens=None) -> tuple[float, float]:
    """Convert physical Windows desktop pixels into Qt logical coordinates."""
    if screens is None:
        screens = QApplication.screens()
    if not screens:
        return float(px), float(py)

    for screen in screens:
        g = screen.geometry()
        dpr = float(screen.devicePixelRatio() or 1.0)
        phys_left = float(g.x())
        phys_top = float(g.y())
        phys_right = phys_left + g.width() * dpr
        phys_bottom = phys_top + g.height() * dpr
        if phys_left <= px < phys_right and phys_top <= py < phys_bottom:
            return phys_left + (px - phys_left) / dpr, phys_top + (py - phys_top) / dpr

    primary = QApplication.primaryScreen() or screens[0]
    dpr = float(primary.devicePixelRatio() or 1.0)
    g = primary.geometry()
    return float(g.x()) + (px - g.x()) / dpr, float(g.y()) + (py - g.y()) / dpr


class AgentCursorOverlay(QWidget):
    """Independent Carbon second cursor driven by agent events at 120 Hz."""

    def __init__(self):
        super().__init__()
        self._label = "Atlas"
        self._excluded_from_capture = False

        # Logical coordinates of the dart hotspot (float for subpixel rendering)
        self._has_pos = False
        self._cur_x = 0.0
        self._cur_y = 0.0
        self._win_x = 0
        self._win_y = 0
        self._start_x = 0.0
        self._start_y = 0.0
        self._ctrl_x = 0.0
        self._ctrl_y = 0.0
        self._target_x = 0.0
        self._target_y = 0.0

        # Movement state
        self._move_t0 = 0.0
        self._move_dur = 0.0
        self._move_ease = "glide"
        self._dragging = False
        self._last_tick_t = time.monotonic()

        # Smooth physical motion feel: velocity banking + badge inertia + pixel trail
        self._tilt_deg = 0.0
        self._badge_ox = 0.0
        self._badge_oy = 0.0
        self._trail: deque[tuple[float, float, float]] = deque(maxlen=_TRAIL_MAX)
        self._last_trail_x = 0.0
        self._last_trail_y = 0.0

        # Click press, precision reticle pulse, and scroll feedback
        self._pulse_t0 = 0.0
        self._pulse_color = GLACIER
        self._pulse_active = False
        self._press_t0 = 0.0
        self._press_active = False
        self._scroll_t0 = 0.0
        self._scroll_dir = ""
        self._scroll_active = False

        # Visibility fade state
        self._alpha = 0.0
        self._fade_mode = ""  # "in" | "out" | ""
        self._fade_t0 = 0.0
        self._fade_start_alpha = 0.0

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self._font = QFont()
        self._font.setFamilies(["Golos Text", "Segoe UI"])
        self._font.setPixelSize(11)
        self._font.setWeight(QFont.Weight.Medium)

        self._tag_w = 64
        self._resize_for_label()

        self._anim = QTimer(self)
        self._anim.timeout.connect(self._tick)
        self._anim.setInterval(_TICK_MS)

        self._topmost_timer = QTimer(self)
        self._topmost_timer.timeout.connect(self._ensure_topmost)
        self._topmost_timer.setInterval(200)

    @property
    def excluded_from_capture(self) -> bool:
        return self._excluded_from_capture

    def _ensure_topmost(self) -> None:
        if not self.isVisible():
            self._topmost_timer.stop()
            return
        try:
            pin_window_topmost(int(self.winId()))
        except Exception:
            pass

    def _apply_win32_flags(self) -> None:
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            ex_style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            user32.SetWindowLongW(
                hwnd,
                _GWL_EXSTYLE,
                ex_style | _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOPMOST | _WS_EX_NOACTIVATE,
            )
            pin_window_topmost(hwnd, frame_changed=True)
            ok = bool(user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE))
            self._excluded_from_capture = ok
            logging.info(f"[AgentCursor] WDA_EXCLUDEFROMCAPTURE applied: {ok}")
        except Exception as exc:
            self._excluded_from_capture = False
            logging.warning(f"[AgentCursor] Failed to apply Win32 flags: {exc}")

    def _resize_for_label(self) -> None:
        metrics = QFontMetrics(self._font)
        self._tag_w = 8 + 5 + 6 + metrics.horizontalAdvance(self._label) + 10
        total_w = _HOT_X + _TAG_DX + self._tag_w + _PAD * 2 + 12
        total_h = max(_HOT_Y + _TAG_DY + _TAG_H, _HOT_Y + 34) + _PAD * 2 + 10
        self.setFixedSize(int(total_w), int(total_h))

    def _ensure_initial_pos(self) -> None:
        if self._has_pos:
            return
        screen = QApplication.primaryScreen()
        if screen is not None:
            g = screen.availableGeometry()
            self._cur_x = float(g.x() + g.width() * 0.5)
            self._cur_y = float(g.y() + g.height() * 0.5)
        else:
            self._cur_x, self._cur_y = 640.0, 360.0
        self._target_x, self._target_y = self._cur_x, self._cur_y
        self._last_trail_x, self._last_trail_y = self._cur_x, self._cur_y
        self._has_pos = True

    def _place_widget(self) -> None:
        wx = int(round(self._cur_x - _HOT_X))
        wy = int(round(self._cur_y - _HOT_Y))
        if wx != self._win_x or wy != self._win_y:
            self._win_x, self._win_y = wx, wy
            self.move(wx, wy)

    def _begin_fade_in(self) -> None:
        now = time.monotonic()
        if not self.isVisible():
            self._ensure_initial_pos()
            self._win_x = int(round(self._cur_x - _HOT_X))
            self._win_y = int(round(self._cur_y - _HOT_Y))
            self.move(self._win_x, self._win_y)
            self._alpha = 0.0
            self.show()
            self._apply_win32_flags()
            self.raise_()
        if not self._topmost_timer.isActive():
            self._topmost_timer.start()
        self._ensure_topmost()
        if self._fade_mode != "in" and self._alpha < 0.99:
            self._fade_mode = "in"
            self._fade_t0 = now
            self._fade_start_alpha = self._alpha
            self._ensure_timer()

    def _ensure_timer(self) -> None:
        self._last_tick_t = time.monotonic()
        if not self._anim.isActive():
            self._anim.start()

    def _set_bezier_arc(self, x0: float, y0: float, x1: float, y1: float, straight: bool = False) -> None:
        mx = (x0 + x1) * 0.5
        my = (y0 + y1) * 0.5
        dx = x1 - x0
        dy = y1 - y0
        dist = math.hypot(dx, dy)
        if straight or dist < 56.0:
            self._ctrl_x, self._ctrl_y = mx, my
            return
        # Gentle organic arc perpendicular to the path, capped so it never overshoots.
        bend = min(32.0, dist * 0.07)
        nx, ny = -dy / dist, dx / dist
        if ny > 0:
            nx, ny = -nx, -ny
        self._ctrl_x = mx + nx * bend
        self._ctrl_y = my + ny * bend

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.001, min(0.04, now - self._last_tick_t))
        self._last_tick_t = now

        prev_x, prev_y = self._cur_x, self._cur_y
        still_moving = False

        if self._move_dur > 0:
            t = (now - self._move_t0) / self._move_dur
            if t >= 1.0:
                self._cur_x = self._target_x
                self._cur_y = self._target_y
                self._move_dur = 0.0
                self._dragging = False
            else:
                e = _ease_in_out_cubic(t) if self._move_ease == "in_out_cubic" else _ease_glide(t)
                inv = 1.0 - e
                self._cur_x = inv * inv * self._start_x + 2 * inv * e * self._ctrl_x + e * e * self._target_x
                self._cur_y = inv * inv * self._start_y + 2 * inv * e * self._ctrl_y + e * e * self._target_y
                still_moving = True
            self._place_widget()

        vx = (self._cur_x - prev_x) / dt
        vy = (self._cur_y - prev_y) / dt
        speed = math.hypot(vx, vy)

        # Record discrete pixel trail crumbs while gliding swiftly
        if still_moving and speed > 180.0:
            if math.hypot(self._cur_x - self._last_trail_x, self._cur_y - self._last_trail_y) >= 11.0:
                self._trail.append((self._cur_x, self._cur_y, now))
                self._last_trail_x, self._last_trail_y = self._cur_x, self._cur_y

        while self._trail and (now - self._trail[0][2]) > _TRAIL_TTL_S:
            self._trail.popleft()

        # Subtle critically-damped velocity banking (±6 deg) and badge lag (±4.5 px)
        target_tilt = max(-6.0, min(6.0, vx / 440.0)) if still_moving else 0.0
        target_bx = max(-4.5, min(4.5, -vx / 540.0)) if still_moving else 0.0
        target_by = max(-3.5, min(3.5, -vy / 540.0)) if still_moving else 0.0
        damp = 1.0 - math.exp(-dt * 18.0)
        self._tilt_deg += (target_tilt - self._tilt_deg) * damp
        self._badge_ox += (target_bx - self._badge_ox) * damp
        self._badge_oy += (target_by - self._badge_oy) * damp

        still_settling = (
            abs(self._tilt_deg) > 0.06
            or abs(self._badge_ox) > 0.06
            or abs(self._badge_oy) > 0.06
            or bool(self._trail)
        )

        still_pulsing = False
        if self._pulse_active:
            if (now - self._pulse_t0) >= _CLICK_RING_S:
                self._pulse_active = False
            else:
                still_pulsing = True

        still_pressing = False
        if self._press_active:
            if (now - self._press_t0) >= _PRESS_ANIM_S:
                self._press_active = False
            else:
                still_pressing = True

        still_scrolling = False
        if self._scroll_active:
            if (now - self._scroll_t0) >= _SCROLL_ANIM_S:
                self._scroll_active = False
            else:
                still_scrolling = True

        still_fading = False
        if self._fade_mode == "in":
            ft = min(1.0, (now - self._fade_t0) / _FADE_IN_S)
            self._alpha = self._fade_start_alpha + (1.0 - self._fade_start_alpha) * _ease_out_cubic(ft)
            if ft >= 1.0:
                self._alpha = 1.0
                self._fade_mode = ""
            else:
                still_fading = True
        elif self._fade_mode == "out":
            ft = min(1.0, (now - self._fade_t0) / _FADE_OUT_S)
            self._alpha = self._fade_start_alpha * (1.0 - _ease_out_cubic(ft))
            if ft >= 1.0:
                self._alpha = 0.0
                self._fade_mode = ""
                self._anim.stop()
                self._topmost_timer.stop()
                self._has_pos = False
                self._trail.clear()
                if self.isVisible():
                    self.hide()
                return
            still_fading = True

        self.update()

        if not (still_moving or still_settling or still_pulsing or still_pressing or still_scrolling or still_fading):
            self._tilt_deg = 0.0
            self._badge_ox = 0.0
            self._badge_oy = 0.0
            self._anim.stop()

    def show_for(self, agent_name: str, phys_x: float | None = None, phys_y: float | None = None) -> None:
        name = (agent_name or "Atlas").strip()
        if len(name) > 24:
            name = name[:23].rstrip() + "…"
        self._label = name
        self._resize_for_label()
        if phys_x is not None and phys_y is not None:
            lx, ly = phys_to_logical(phys_x, phys_y)
            self._cur_x = self._target_x = lx
            self._cur_y = self._target_y = ly
            self._last_trail_x, self._last_trail_y = lx, ly
            self._move_dur = 0.0
            self._has_pos = True
        else:
            self._ensure_initial_pos()
        self._place_widget()
        self._begin_fade_in()
        self.update()

    def move_to(self, phys_x: float, phys_y: float, duration_ms: int = 320) -> None:
        lx, ly = phys_to_logical(phys_x, phys_y)
        self._begin_fade_in()
        if not self._has_pos or duration_ms <= 0:
            self._cur_x = self._target_x = lx
            self._cur_y = self._target_y = ly
            self._last_trail_x, self._last_trail_y = lx, ly
            self._move_dur = 0.0
            self._dragging = False
            self._has_pos = True
            self._place_widget()
            self.update()
            return

        self._start_x = self._cur_x
        self._start_y = self._cur_y
        self._target_x = lx
        self._target_y = ly
        self._set_bezier_arc(self._start_x, self._start_y, lx, ly, straight=False)
        self._move_t0 = time.monotonic()
        self._move_dur = max(0.08, duration_ms / 1000.0)
        self._move_ease = "glide"
        self._dragging = False
        self._ensure_timer()

    def trigger_click(
        self,
        phys_x: float,
        phys_y: float,
        button: str = "left",
        direction: str = "",
    ) -> None:
        lx, ly = phys_to_logical(phys_x, phys_y)
        self._begin_fade_in()
        # Only snap if already close or idle; otherwise glide smoothly over the tiny remainder
        rem = math.hypot(lx - self._cur_x, ly - self._cur_y)
        if not self._has_pos or rem <= 4.0:
            self._cur_x = self._target_x = lx
            self._cur_y = self._target_y = ly
            self._move_dur = 0.0
            self._has_pos = True
            self._place_widget()
        elif self._move_dur <= 0:
            self._start_x, self._start_y = self._cur_x, self._cur_y
            self._target_x, self._target_y = lx, ly
            self._set_bezier_arc(self._cur_x, self._cur_y, lx, ly, straight=True)
            self._move_t0 = time.monotonic()
            self._move_dur = min(0.12, max(0.04, rem / 1600.0))
            self._move_ease = "glide"

        now = time.monotonic()
        btn = (button or "left").strip().lower()
        if btn == "scroll":
            self._scroll_dir = (direction or "down").strip().lower()
            self._scroll_t0 = now
            self._scroll_active = True
            self._pulse_color = GLACIER
        else:
            if btn in ("double", "triple"):
                self._pulse_color = CORAL
            elif btn in ("right", "middle"):
                self._pulse_color = OCHRE
            else:
                self._pulse_color = GLACIER
            self._press_t0 = now
            self._press_active = True

        self._pulse_t0 = now
        self._pulse_active = True
        self.update()
        self._ensure_timer()

    def start_drag(
        self,
        from_x: float,
        from_y: float,
        to_x: float,
        to_y: float,
        duration_ms: int = 500,
    ) -> None:
        lx1, ly1 = phys_to_logical(from_x, from_y)
        lx2, ly2 = phys_to_logical(to_x, to_y)
        self._begin_fade_in()
        self._cur_x = self._start_x = lx1
        self._cur_y = self._start_y = ly1
        self._target_x = lx2
        self._target_y = ly2
        self._last_trail_x, self._last_trail_y = lx1, ly1
        self._set_bezier_arc(lx1, ly1, lx2, ly2, straight=True)
        self._has_pos = True
        self._place_widget()

        now = time.monotonic()
        self._move_t0 = now
        self._move_dur = max(0.08, duration_ms / 1000.0)
        self._move_ease = "in_out_cubic"
        self._dragging = True

        self._pulse_color = OCHRE
        self._pulse_t0 = now
        self._pulse_active = True
        self._press_t0 = now
        self._press_active = True
        self.update()
        self._ensure_timer()

    def hide_cursor(self, immediate: bool = False) -> None:
        self._move_dur = 0.0
        self._dragging = False
        if immediate or not self.isVisible():
            self._anim.stop()
            self._topmost_timer.stop()
            self._pulse_active = False
            self._press_active = False
            self._scroll_active = False
            self._fade_mode = ""
            self._alpha = 0.0
            self._has_pos = False
            self._trail.clear()
            if self.isVisible():
                self.hide()
            return
        self._fade_mode = "out"
        self._fade_t0 = time.monotonic()
        self._fade_start_alpha = self._alpha if self._alpha > 0 else 1.0
        self._ensure_timer()

    def paintEvent(self, _):
        now = time.monotonic()
        alpha = self._alpha if (self._fade_mode or self._alpha > 0.0) else 1.0
        if alpha <= 0.005:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(alpha)

        # Subpixel offset so slow deceleration glides with zero 1px stepping
        sub_x = (self._cur_x - _HOT_X) - self._win_x if self._has_pos else 0.0
        sub_y = (self._cur_y - _HOT_Y) - self._win_y if self._has_pos else 0.0
        hx = _HOT_X + sub_x
        hy = _HOT_Y + sub_y

        # 1. Crisp pixel-square micro-trail behind moving hotspot
        if self._trail:
            painter.setPen(Qt.PenStyle.NoPen)
            for tx, ty, ts in self._trail:
                age = (now - ts) / _TRAIL_TTL_S
                if age >= 1.0:
                    continue
                lx = hx + (tx - self._cur_x)
                ly = hy + (ty - self._cur_y)
                if 2 <= lx < self.width() - 2 and 2 <= ly < self.height() - 2:
                    c = QColor(GLACIER)
                    c.setAlphaF(max(0.0, (1.0 - age) * 0.55))
                    sz = 3.0 - 1.2 * age
                    painter.setBrush(c)
                    painter.drawRect(QRectF(lx - sz * 0.5, ly - sz * 0.5, sz, sz))

        # 2. Precision click ring + 4 orthogonal reticle ticks
        if self._pulse_active:
            p = min(1.0, max(0.0, (now - self._pulse_t0) / _CLICK_RING_S))
            eased = _ease_out_cubic(p)
            radius = _CLICK_RING_MIN_R + (_CLICK_RING_MAX_R - _CLICK_RING_MIN_R) * eased
            fade = max(0.0, 1.0 - p)

            ring_color = QColor(self._pulse_color)
            ring_color.setAlphaF(fade * 0.92)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ring_color, 1.5))
            painter.drawEllipse(QPointF(hx, hy), radius, radius)

            tick_in = radius + 2.0
            tick_out = radius + 5.5
            tick_color = QColor(self._pulse_color)
            tick_color.setAlphaF(fade * 0.85)
            painter.setPen(QPen(tick_color, 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.SquareCap))
            painter.drawLine(QPointF(hx, hy - tick_in), QPointF(hx, hy - tick_out))
            painter.drawLine(QPointF(hx, hy + tick_in), QPointF(hx, hy + tick_out))
            painter.drawLine(QPointF(hx - tick_in, hy), QPointF(hx - tick_out, hy))
            painter.drawLine(QPointF(hx + tick_in, hy), QPointF(hx + tick_out, hy))

        # 3. Scroll chevron indicator
        if self._scroll_active:
            sp = min(1.0, max(0.0, (now - self._scroll_t0) / _SCROLL_ANIM_S))
            se = _ease_out_cubic(sp)
            sc = QColor(GLACIER)
            sc.setAlphaF(max(0.0, (1.0 - sp) * 0.95))
            pen = QPen(sc, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.SquareCap, Qt.PenJoinStyle.MiterJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            shift = 6.0 + 9.0 * se
            if self._scroll_dir == "up":
                y0 = hy - shift
                painter.drawLine(QPointF(hx - 4.0, y0 + 3.0), QPointF(hx, y0))
                painter.drawLine(QPointF(hx, y0), QPointF(hx + 4.0, y0 + 3.0))
            elif self._scroll_dir == "down":
                y0 = hy + shift
                painter.drawLine(QPointF(hx - 4.0, y0 - 3.0), QPointF(hx, y0))
                painter.drawLine(QPointF(hx, y0), QPointF(hx + 4.0, y0 - 3.0))
            elif self._scroll_dir == "left":
                x0 = hx - shift
                painter.drawLine(QPointF(x0 + 3.0, hy - 4.0), QPointF(x0, hy))
                painter.drawLine(QPointF(x0, hy), QPointF(x0 + 3.0, hy + 4.0))
            elif self._scroll_dir == "right":
                x0 = hx + shift
                painter.drawLine(QPointF(x0 - 3.0, hy - 4.0), QPointF(x0, hy))
                painter.drawLine(QPointF(x0, hy), QPointF(x0 - 3.0, hy + 4.0))

        # Compute tactile press compression & badge LED color
        press_scale = 1.0
        press_flash = 0.0
        if self._press_active:
            pp = min(1.0, max(0.0, (now - self._press_t0) / _PRESS_ANIM_S))
            if pp < 0.32:
                k = _ease_out_cubic(pp / 0.32)
                press_scale = 1.0 - 0.12 * k
                press_flash = k
            else:
                k = _ease_out_cubic((pp - 0.32) / 0.68)
                press_scale = 0.88 + 0.12 * k
                press_flash = 1.0 - k

        entry_scale = 0.88 + 0.12 * alpha if self._fade_mode == "in" else 1.0

        base_dot = GLACIER if (self._move_dur > 0 or self._dragging) else OCHRE
        badge_dot_color = _lerp_color(base_dot, CORAL, press_flash)

        # 4. Compact Carbon agent badge with subtle inertial lag
        bx = hx + _TAG_DX + self._badge_ox
        by = hy + _TAG_DY + self._badge_oy
        tag_rect = QRectF(bx, by, self._tag_w, _TAG_H)
        painter.setBrush(SURFACE)
        border_col = GLACIER if self._dragging else LINE_STRONG
        painter.setPen(QPen(border_col, 1.0))
        painter.drawRoundedRect(tag_rect, 6, 6)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(badge_dot_color)
        painter.drawEllipse(QRectF(bx + 8, by + (_TAG_H - 5) / 2, 5, 5))

        painter.setFont(self._font)
        painter.setPen(TEXT)
        painter.drawText(
            QRectF(bx + 19, by, self._tag_w - 24, _TAG_H),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            self._label,
        )

        # 5. Clean matte Carbon SkyDive-style dart (#141416 fill + 1.6px #F0F0F3 outline)
        painter.save()
        painter.translate(hx, hy)
        if abs(self._tilt_deg) > 0.04:
            painter.rotate(self._tilt_deg)
        total_scale = press_scale * entry_scale
        if abs(total_scale - 1.0) > 0.002:
            painter.scale(total_scale, total_scale)

        outline = QPen(TEXT, 1.6)
        outline.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(outline)
        painter.setBrush(SURFACE)
        painter.drawPath(_DART_PATH)
        painter.restore()
