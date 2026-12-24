"""Click-through floating agent badge that follows the Windows cursor.

Styled with oatis-style v4.1 (Carbon). Does not draw over the hardware cursor —
instead displays a compact tag beside it showing which agent is controlling the
mouse. Marked with WDA_EXCLUDEFROMCAPTURE so VLM screenshots never see it, and
WS_EX_TRANSPARENT so all clicks and drags pass straight through.
"""

import ctypes
import logging

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

# oatis-style v4.1 Carbon tokens
SURFACE = QColor("#141416")
LINE_STRONG = QColor("#383842")
TEXT = QColor("#F0F0F3")
OCHRE = QColor("#E8AC4F")

_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOPMOST = 0x00000008
_WS_EX_NOACTIVATE = 0x08000000

_OFFSET_X = 18
_OFFSET_Y = 18
_TAG_H = 24
_PAD = 1  # border stroke margin


class AgentCursorOverlay(QWidget):
    """Compact Carbon badge floating next to the real OS cursor."""

    def __init__(self):
        super().__init__()
        self._label = "Atlas"
        self._excluded_from_capture = False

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

        self._resize_for_label()

        self._track = QTimer(self)
        self._track.timeout.connect(self._follow_pointer)
        self._track.setInterval(16)  # ~60 Hz while visible

    @property
    def excluded_from_capture(self) -> bool:
        return self._excluded_from_capture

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
            ok = bool(user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE))
            self._excluded_from_capture = ok
            logging.info(f"[AgentCursor] WDA_EXCLUDEFROMCAPTURE applied: {ok}")
        except Exception as exc:
            self._excluded_from_capture = False
            logging.warning(f"[AgentCursor] Failed to apply Win32 flags: {exc}")

    def _resize_for_label(self) -> None:
        metrics = QFontMetrics(self._font)
        tag_w = 8 + 5 + 6 + metrics.horizontalAdvance(self._label) + 10
        self.setFixedSize(tag_w + _PAD * 2, _TAG_H + _PAD * 2)

    def _follow_pointer(self) -> None:
        pos = QCursor.pos()
        x = pos.x() + _OFFSET_X
        y = pos.y() + _OFFSET_Y
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        if screen is not None:
            geom = screen.geometry()
            if x + self.width() > geom.right():
                x = pos.x() - self.width() - 10
            if y + self.height() > geom.bottom():
                y = pos.y() - self.height() - 10
        self.move(x, y)

    def show_for(self, agent_name: str) -> None:
        name = (agent_name or "Atlas").strip()
        if len(name) > 24:
            name = name[:23].rstrip() + "…"
        self._label = name
        self._resize_for_label()
        self._follow_pointer()
        if not self.isVisible():
            self.show()
            self._apply_win32_flags()
            self.raise_()
        if not self._track.isActive():
            self._track.start()
        self.update()

    def hide_cursor(self) -> None:
        self._track.stop()
        if self.isVisible():
            self.hide()

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        tag_rect = QRectF(_PAD, _PAD, self.width() - _PAD * 2, _TAG_H)
        painter.setBrush(SURFACE)
        painter.setPen(QPen(LINE_STRONG, 1.0))
        painter.drawRoundedRect(tag_rect, 6, 6)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(OCHRE)
        painter.drawEllipse(QRectF(_PAD + 8, _PAD + (_TAG_H - 5) / 2, 5, 5))

        painter.setFont(self._font)
        painter.setPen(TEXT)
        painter.drawText(
            QRectF(_PAD + 19, _PAD, self.width() - _PAD * 2 - 24, _TAG_H),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            self._label,
        )
