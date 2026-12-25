"""Click-through Atlas voice overlay styled with oatis-style v4.1 (Chassis & Display, Carbon)."""

import queue
import sys
import ctypes
from pathlib import Path

from PySide6.QtCore import QByteArray, QEasingCurve, QPointF, QRectF, QSize, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPainter, QTextLayout, QTextOption
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from gui.agent_cursor import AgentCursorOverlay, pin_window_topmost

FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"

# oatis-style v4.1 Carbon tokens (matte anodized aluminum, zero tinted-border pills)
BG = "#0B0B0C"
SURFACE = "#141416"
RAISED = "#1D1D21"
LINE = "#26262C"
LINE_STRONG = "#383842"
CONTROL_LINE = "#565662"
TEXT = "#F0F0F3"
PROSE = "#D4D4DC"
MUTED = "#B0B0BC"
DIM = "#777785"
GLACIER = "#86B3E6"
OCHRE = "#E8AC4F"
OK = "#5CC492"

STATUS = {
    "idle": (
        "Idle",
        MUTED,
        '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    ),
    "listening": (
        "Listening",
        GLACIER,
        '<path d="M12 19v3M19 10v2a7 7 0 0 1-14 0v-2"/>'
        '<rect x="9" y="2" width="6" height="13" rx="3"/>',
    ),
    "working": (
        "Working",
        OCHRE,
        '<path d="M12 3a9 9 0 1 1-9 9"/>',
    ),
    "answering": (
        "Atlas",
        GLACIER,
        '<path d="M21 16a2 2 0 0 1-2 2H8l-5 4V5a2 2 0 0 1 2-2h14'
        'a2 2 0 0 1 2 2zM8 8h8M8 13h5"/>',
    ),
}

_MAX_VISIBLE_AGENTS = 4


def _font(families, size, *, weight=QFont.Weight.Normal):
    font = QFont()
    font.setFamilies(families)
    font.setPixelSize(size)
    font.setWeight(weight)
    return font


class _StatusDot(QWidget):
    """7px matte status dot (oatis-style v4.1 — replaces static left stripes)."""

    def __init__(self, color: str, parent=None):
        super().__init__(parent)
        self._color = QColor(color)
        self.setFixedSize(7, 7)

    def set_color(self, color: str):
        c = QColor(color)
        if c != self._color:
            self._color = c
            self.update()

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._color)
        painter.drawEllipse(QRectF(0, 0, 7, 7))


class _StatusBadge(QFrame):
    """Compact 6px-radius matte status indicator."""

    def __init__(self, parent, phase, animate):
        super().__init__(parent)
        self.setObjectName("statusBadge")
        self._phase = None
        self._animate = animate
        self._svg = QSvgRenderer(self)

        self.label = QLabel()
        self.label.setFont(_font(["Golos Text", "Segoe UI"], 13, weight=QFont.Weight.DemiBold))
        self.label.setTextFormat(Qt.TextFormat.PlainText)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(30, 5, 11, 5)
        layout.addWidget(self.label)
        self.setMinimumHeight(28)

        self._spin = QVariantAnimation(self)
        self._spin.setStartValue(0.0)
        self._spin.setEndValue(360.0)
        self._spin.setDuration(1000)
        self._spin.setLoopCount(-1)
        self._spin.valueChanged.connect(self.update)
        self.set_phase(phase)

    def set_phase(self, phase):
        if phase == self._phase:
            return
        self._phase = phase
        label, color, icon = STATUS[phase]
        self.setStyleSheet(
            f"QFrame#statusBadge {{ background: {RAISED}; border: 1px solid {LINE_STRONG};"
            " border-radius: 6px; }"
            f" QLabel {{ color: {TEXT}; background: transparent; }}"
        )
        self.label.setText(label)
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none"'
            f' stroke="{color}" stroke-width="1.6" stroke-linecap="square"'
            f' stroke-linejoin="miter">{icon}</svg>'
        )
        self._svg.load(QByteArray(svg.encode("utf-8")))
        self._spin.stop()
        if phase == "working" and self._animate and self.isVisible():
            self._spin.start()
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self._phase == "working" and self._animate:
            self._spin.start()

    def hideEvent(self, event):
        self._spin.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(17, self.height() / 2)
        if self._phase == "working" and self._animate:
            painter.rotate(self._spin.currentValue())
        self._svg.render(painter, QRectF(-7, -7, 14, 14))


class _AgentChip(QFrame):
    """Matte 6px-radius chip displaying an active or completed agent name."""

    def __init__(self, name: str, active: bool, parent=None):
        super().__init__(parent)
        self.setObjectName("agentChip")
        dot_color = OCHRE if active else OK
        text_color = TEXT if active else MUTED
        border_color = CONTROL_LINE if active else LINE

        self.setStyleSheet(
            f"QFrame#agentChip {{ background: {RAISED}; border: 1px solid {border_color};"
            " border-radius: 6px; }"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 3, 9, 3)
        layout.setSpacing(6)

        dot = _StatusDot(dot_color, self)
        label = QLabel(name, self)
        label.setFont(_font(["Golos Text", "Segoe UI"], 12, weight=QFont.Weight.Medium if active else QFont.Weight.Normal))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setStyleSheet(f"color: {text_color}; background: transparent; border: 0;")
        layout.addWidget(dot)
        layout.addWidget(label)


class _AgentTrail(QWidget):
    """Compact horizontal chain of agents invoked during the current turn."""

    _HEIGHT = 26

    def __init__(self, parent=None):
        super().__init__(parent)
        self._signature = None
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self.setFixedHeight(self._HEIGHT)

    def sizeHint(self):
        return QSize(super().sizeHint().width(), self._HEIGHT)

    def minimumSizeHint(self):
        return self.sizeHint()

    def _clear(self):
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def set_agents(self, agents: list[str], active_agent: str):
        visible = agents[-_MAX_VISIBLE_AGENTS:]
        sig = (tuple(visible), active_agent)
        if sig == self._signature:
            return
        self._signature = sig
        self._clear()

        for idx, name in enumerate(visible):
            if idx > 0:
                arrow = QLabel("→", self)
                arrow.setFont(_font(["Golos Text", "Segoe UI"], 12))
                arrow.setStyleSheet(f"color: {DIM}; background: transparent;")
                self._layout.addWidget(arrow)
            self._layout.addWidget(_AgentChip(name, active=(name == active_agent), parent=self))
        self._layout.addStretch()


class _Caption(QWidget):
    """Wrap plain text to the available area, including long paths and URLs."""

    def __init__(self, font):
        super().__init__()
        self.setFont(font)
        self._content = None
        self._layouts = []
        self._lines = []

    def set_caption(self, text, color, width, height):
        if self._content == (text, color, width, height):
            return
        self._content = text, color, width, height
        self.setAccessibleName(text)
        self._color = QColor(color)
        self._lines.clear()
        self._layouts.clear()
        self._overflow = False
        metrics = self.fontMetrics()
        self._line_height = max(metrics.height(), round(self.font().pixelSize() * 1.48))
        limit = max(1, height // self._line_height)
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)

        for paragraph in text.split("\n"):
            layout = QTextLayout(paragraph or " ", self.font(), self)
            layout.setTextOption(options)
            layout.setCacheEnabled(True)
            self._layouts.append(layout)
            layout.beginLayout()
            while True:
                line = layout.createLine()
                if not line.isValid():
                    break
                if len(self._lines) == limit:
                    self._overflow = True
                    break
                line.setLineWidth(width)
                self._lines.append(line)
            layout.endLayout()
            if self._overflow:
                break
        self._height = len(self._lines) * self._line_height + (4 if self._lines else 0)
        self.setFixedHeight(self._height)
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        return QSize(super().sizeHint().width(), getattr(self, "_height", 0))

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(self._color)
        lines = self._lines[:-1] if self._overflow else self._lines
        for index, line in enumerate(lines):
            line.draw(painter, QPointF(0, index * self._line_height))
        if self._overflow:
            baseline = len(lines) * self._line_height + self.fontMetrics().ascent()
            painter.drawText(0, baseline, "…")


class _Card(QFrame):
    """Floating 10px-radius Carbon overlay panel."""

    def __init__(self, parent, animate):
        super().__init__(parent)
        self.setObjectName("voiceCard")
        self.setStyleSheet(
            f"QFrame#voiceCard {{ background: {SURFACE}; border: 1px solid {LINE_STRONG};"
            " border-radius: 10px; }"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(10)

        self.brand = QLabel("atlas")
        self.brand.setFont(_font(["Silkscreen", "Consolas"], 14))
        self.brand.setStyleSheet(f"color: {TEXT}; background: transparent;")
        self.status = _StatusBadge(self, "listening", animate)
        header = QHBoxLayout()
        header.addWidget(self.brand)
        header.addStretch()
        header.addWidget(self.status)
        layout.addLayout(header)

        self.agent_trail = _AgentTrail(self)
        self.agent_line = QFrame()
        self.agent_line.setFixedHeight(1)
        self.agent_line.setStyleSheet(f"background: {LINE};")
        layout.addWidget(self.agent_trail)
        layout.addWidget(self.agent_line)

        self.speech = _Caption(_font(["Golos Text", "Segoe UI"], 15, weight=QFont.Weight.Medium))
        self.answer = _Caption(_font(["Golos Text", "Segoe UI"], 17, weight=QFont.Weight.Normal))
        self.separator = QFrame()
        self.separator.setFixedHeight(1)
        self.separator.setStyleSheet(f"background: {LINE};")
        layout.addWidget(self.speech)
        layout.addWidget(self.separator)
        layout.addWidget(self.answer)

    def render(self, phase, speech, answer, agents, active_agent, width, height):
        self.setFixedWidth(width)
        self.status.set_phase(phase)
        listening = phase == "listening"
        answering = phase == "answering"
        working = phase == "working"

        show_agents = (working or answering) and bool(agents)
        if show_agents:
            self.agent_trail.set_agents(agents, active_agent if working else "")
        self.agent_trail.setVisible(show_agents)
        self.agent_line.setVisible(show_agents and bool(speech or (answering and answer)))

        if listening and not speech:
            speech = "Speak…"
            speech_color = MUTED
        else:
            speech_color = TEXT if listening else MUTED

        body_width = width - 40
        reserved = 128 if show_agents else 96
        body_height = max(48, height - reserved)
        if speech:
            speech_height = body_height // 4 if answering and answer else body_height
            self.speech.set_caption(speech, speech_color, body_width, speech_height)
            body_height -= self.speech.height()
        if answering and answer:
            self.answer.set_caption(answer, PROSE, body_width, body_height)

        self.speech.setVisible(bool(speech))
        self.answer.setVisible(answering and bool(answer))
        self.separator.setVisible(answering and bool(speech and answer))

        # Compute card height explicitly (including QFrame border + layout margins)
        # so the panel always expands upward with exact 16px bottom padding.
        layout = self.layout()
        layout.invalidate()
        margins = layout.contentsMargins()
        frame = self.contentsMargins()
        spacing = layout.spacing()
        header_h = max(self.brand.sizeHint().height(), self.status.minimumHeight(), self.status.sizeHint().height())
        row_heights = [header_h]
        if show_agents:
            row_heights.append(self.agent_trail._HEIGHT)
            if not self.agent_line.isHidden():
                row_heights.append(1)
        if not self.speech.isHidden():
            row_heights.append(self.speech._height)
        if not self.separator.isHidden():
            row_heights.append(1)
        if not self.answer.isHidden():
            row_heights.append(self.answer._height)
        exact_h = (
            frame.top()
            + frame.bottom()
            + margins.top()
            + margins.bottom()
            + sum(row_heights)
            + max(0, len(row_heights) - 1) * spacing
        )
        max_h = max(120, height)
        self.setFixedHeight(min(max_h, exact_h))
        layout.activate()


class _OverlayWindow(QWidget):
    def __init__(self, gui_queue, stop_event_callback, stop_event):
        super().__init__()
        self.gui_queue = gui_queue
        self.stop_event_callback = stop_event_callback
        self.stop_event = stop_event
        self._phase = "idle"
        self._speech_text = ""
        self._agent_text = ""
        self._agents: list[str] = []
        self._active_agent = "Atlas"

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)

        for name in (
            "GolosText-Regular.ttf",
            "GolosText-Medium.ttf",
            "GolosText-SemiBold.ttf",
            "GolosText-Bold.ttf",
            "Silkscreen-Regular.ttf",
        ):
            font_path = FONTS_DIR / name
            if font_path.is_file():
                QFontDatabase.addApplicationFont(str(font_path))

        animate = bool(self.style().styleHint(QStyle.StyleHint.SH_Widget_Animate))
        self._idle = _StatusBadge(self, "idle", animate)
        self.card = _Card(self, animate)
        self.card.hide()
        self._agent_cursor = AgentCursorOverlay()
        self._fade = None
        if animate:
            opacity = QGraphicsOpacityEffect(self.card)
            opacity.setOpacity(1.0)
            self.card.setGraphicsEffect(opacity)
            self._fade = QVariantAnimation(self)
            self._fade.setStartValue(0.0)
            self._fade.setEndValue(1.0)
            self._fade.setDuration(180)
            self._fade.setEasingCurve(QEasingCurve(QEasingCurve.Type.OutCubic))
            self._fade.valueChanged.connect(opacity.setOpacity)

        self._screen = QApplication.primaryScreen()
        self._apply_screen_geometry(self._screen.availableGeometry())
        self._screen.availableGeometryChanged.connect(self._apply_screen_geometry)
        self._screen.geometryChanged.connect(lambda _: self._apply_screen_geometry(self._screen.availableGeometry()))
        self._refresh()

        self._poll = QTimer(self)
        self._poll.timeout.connect(self._drain)
        self._poll.start(16)

        self._watch = QTimer(self)
        self._watch.timeout.connect(self._check_stop)
        self._watch.start(250)

    def _apply_screen_geometry(self, geom):
        # Never match the full monitor rect or cover the bottom auto-hide taskbar
        # trigger strip (1-2 px): Windows treats fullscreen topmost windows as
        # fullscreen apps and suppresses auto-hide taskbar reveal.
        full = self._screen.geometry() if self._screen is not None else geom
        bottom_margin = 4 if geom.bottom() >= full.bottom() - 2 else 0
        safe = geom.adjusted(0, 0, 0, -bottom_margin) if bottom_margin else geom
        self.setGeometry(safe)

    def _apply_win32_clickthrough(self):
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            ex = user32.GetWindowLongW(hwnd, -20)
            user32.SetWindowLongW(
                hwnd,
                -20,
                ex | 0x00080000 | 0x00000020 | 0x00000008 | 0x08000000,
            )
            pin_window_topmost(hwnd, frame_changed=True)
            # Exclude Atlas overlay card from VLM screenshots (WDA_EXCLUDEFROMCAPTURE)
            user32.SetWindowDisplayAffinity(hwnd, 0x00000011)
        except Exception:
            pass

    def showEvent(self, event):
        super().showEvent(event)
        self._apply_win32_clickthrough()

    def resizeEvent(self, _):
        self._refresh()

    def _refresh(self):
        bottom = self.height() - 20
        if self._phase == "idle":
            self._idle.adjustSize()
            self._idle.move((self.width() - self._idle.width()) // 2, bottom - self._idle.height())
        else:
            width = min(640, self.width() - 48)
            self.card.render(
                self._phase,
                self._speech_text,
                self._agent_text,
                self._agents,
                self._active_agent,
                width,
                bottom - 24,
            )
            self.card.move((self.width() - width) // 2, max(24, bottom - self.card.height()))

    def _drain(self):
        while True:
            try:
                msg = self.gui_queue.get_nowait()
            except queue.Empty:
                return
            self._handle(msg)

    def _handle(self, msg):
        kind = msg.get("type")
        if kind == "phase":
            name = msg.get("name", "idle")
            if msg.get("reset", name == "idle"):
                self._speech_text = ""
                self._agent_text = ""
                self._agents = []
                self._active_agent = "Atlas"
            elif name == "working" and not self._agents:
                self._agents = ["Atlas"]
                self._active_agent = "Atlas"
            self._apply_phase(name)
        elif kind == "active_agent":
            agent_name = str(msg.get("agent") or "Atlas").strip() or "Atlas"
            role = msg.get("role", "")
            if msg.get("reset"):
                self._agents = [agent_name]
            elif agent_name not in self._agents:
                self._agents.append(agent_name)
            self._active_agent = agent_name
            if role in ("window", "desktop"):
                self._agent_cursor.show_for(agent_name, msg.get("x"), msg.get("y"))
            else:
                self._agent_cursor.hide_cursor()
            if self._phase == "working":
                self._refresh()
        elif kind == "cursor_move":
            self._agent_cursor.move_to(
                float(msg.get("x", 0)),
                float(msg.get("y", 0)),
                int(msg.get("duration_ms", 180)),
            )
        elif kind == "cursor_click":
            self._agent_cursor.trigger_click(
                float(msg.get("x", 0)),
                float(msg.get("y", 0)),
                str(msg.get("button", "left")),
                str(msg.get("direction", "")),
            )
        elif kind == "cursor_drag":
            self._agent_cursor.start_drag(
                float(msg.get("from_x", 0)),
                float(msg.get("from_y", 0)),
                float(msg.get("to_x", 0)),
                float(msg.get("to_y", 0)),
                int(msg.get("duration_ms", 500)),
            )
        elif kind == "user_speech":
            self._speech_text = msg.get("text", "")
            self._apply_phase("listening" if self._phase == "idle" else self._phase)
        elif kind == "agent_response_chunk":
            self._agent_text = msg.get("text", "")
            self._apply_phase("answering")
        elif kind == "status":
            text = msg.get("text", "")
            if "Idle" in text or "Waiting" in text or "Starting" in text:
                self._apply_phase("idle")
            elif any(word in text for word in ("Listening", "Speak")):
                self._apply_phase("listening")
            elif any(word in text for word in ("Thinking", "Working", "Speaking")):
                self._apply_phase("working")

    def _apply_phase(self, name):
        if name not in STATUS:
            return
        was_idle = self._phase == "idle"
        self._phase = name
        self._refresh()
        if name == "idle":
            self._agent_cursor.hide_cursor()
            if self._fade is not None:
                self._fade.stop()
            self.card.hide()
            self._idle.show()
        else:
            self._idle.hide()
            if was_idle and self._fade is not None:
                self.card.graphicsEffect().setOpacity(0.0)
                self._fade.start()
            self.card.show()

    def _check_stop(self):
        if self.stop_event is not None and self.stop_event.is_set():
            QApplication.quit()
            return
        if self.isVisible():
            try:
                pin_window_topmost(int(self.winId()))
            except Exception:
                pass
        if self._agent_cursor.isVisible():
            self._agent_cursor._ensure_topmost()

    def closeEvent(self, event):
        self._agent_cursor.hide_cursor(immediate=True)
        try:
            self.stop_event_callback()
        except Exception:
            pass
        super().closeEvent(event)


class SubtitleOverlay:
    """Launch the Qt overlay from the main thread."""

    def __init__(self, gui_queue, stop_event_callback, stop_event=None):
        self.gui_queue = gui_queue
        self.stop_event_callback = stop_event_callback
        self.stop_event = stop_event
        self._win = None

    def mainloop(self):
        app = QApplication.instance() or QApplication(sys.argv)
        self._win = _OverlayWindow(self.gui_queue, self.stop_event_callback, self.stop_event)
        self._win.show()
        self._win.raise_()
        app.exec()
