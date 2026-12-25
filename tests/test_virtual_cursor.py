"""Unit tests for the independent virtual second cursor."""

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from agent.tools import virtual_cursor as vc
from gui.agent_cursor import AgentCursorOverlay, phys_to_logical
from utils.agent_events import set_event_listener


class _FakeRect:
    def __init__(self, x, y, w, h):
        self._x, self._y, self._w, self._h = x, y, w, h

    def x(self):
        return self._x

    def y(self):
        return self._y

    def width(self):
        return self._w

    def height(self):
        return self._h


class _FakeScreen:
    def __init__(self, x, y, w, h, dpr):
        self._rect = _FakeRect(x, y, w, h)
        self._dpr = dpr

    def geometry(self):
        return self._rect

    def devicePixelRatio(self):
        return self._dpr


class VirtualCursorTests(unittest.TestCase):
    def tearDown(self):
        set_event_listener(None)

    def test_phys_to_logical_scales_single_and_multi_monitor(self):
        screens = [
            _FakeScreen(0, 0, 1920, 1080, 1.5),       # physical 0..2880 x 0..1620
            _FakeScreen(2880, 0, 1920, 1080, 1.0),    # physical 2880..4800 x 0..1080
        ]
        lx1, ly1 = phys_to_logical(1500, 900, screens=screens)
        self.assertAlmostEqual(lx1, 1000.0)
        self.assertAlmostEqual(ly1, 600.0)

        lx2, ly2 = phys_to_logical(3000, 500, screens=screens)
        self.assertAlmostEqual(lx2, 3000.0)
        self.assertAlmostEqual(ly2, 500.0)

    def test_virtual_click_emits_events_and_restores_user_cursor(self):
        events = []
        set_event_listener(events.append)
        calls = []

        with (
            patch.object(vc, "_last_agent_pos", None),
            patch.object(vc, "_wait_for_user_mouse_release"),
            patch.object(vc, "_get_cursor_pos", return_value=(111, 222)),
            patch.object(vc, "_send_mouse_move_abs", side_effect=lambda x, y: calls.append(("move_abs", x, y))),
            patch.object(vc, "_set_cursor_pos", side_effect=lambda x, y: calls.append(("pos", x, y))),
            patch.object(vc, "_send_mouse_event", side_effect=lambda f, d=0: calls.append(("ev", f, d))),
            patch("agent.tools.virtual_cursor.time.sleep"),
        ):
            vc.virtual_click(800, 450, button="left")

        self.assertEqual([e["type"] for e in events], ["cursor_move", "cursor_click"])
        self.assertEqual((events[0]["x"], events[0]["y"]), (800, 450))
        self.assertEqual(events[1]["button"], "left")
        # Move via SendInput -> set pos -> down -> up -> restore user pointer via SetCursorPos
        self.assertEqual(calls[0], ("move_abs", 800, 450))
        self.assertEqual(calls[1], ("pos", 800, 450))
        self.assertEqual(calls[2], ("ev", vc._MOUSEEVENTF_LEFTDOWN, 0))
        self.assertEqual(calls[3], ("ev", vc._MOUSEEVENTF_LEFTUP, 0))
        self.assertEqual(calls[-1], ("pos", 111, 222))

    def test_virtual_scroll_restores_user_cursor(self):
        events = []
        set_event_listener(events.append)
        calls = []

        with (
            patch.object(vc, "_last_agent_pos", (800, 450)),
            patch.object(vc, "_wait_for_user_mouse_release"),
            patch.object(vc, "_get_cursor_pos", return_value=(50, 60)),
            patch.object(vc, "_send_mouse_move_abs", side_effect=lambda x, y: calls.append(("move_abs", x, y))),
            patch.object(vc, "_set_cursor_pos", side_effect=lambda x, y: calls.append(("pos", x, y))),
            patch.object(vc, "_send_mouse_event", side_effect=lambda f, d=0: calls.append(("ev", f, d))),
            patch("agent.tools.virtual_cursor.time.sleep"),
        ):
            vc.virtual_scroll(800, 450, direction="down", amount=3)

        self.assertEqual(events[-1]["type"], "cursor_click")
        self.assertEqual(events[-1]["direction"], "down")
        self.assertEqual(calls[0], ("move_abs", 800, 450))
        self.assertEqual(calls[1], ("pos", 800, 450))
        self.assertEqual(calls[2], ("ev", vc._MOUSEEVENTF_WHEEL, -360))
        self.assertEqual(calls[-1], ("pos", 50, 60))

    def test_virtual_move_with_hwnd_uses_background_wm_mousemove(self):
        events = []
        set_event_listener(events.append)

        with (
            patch.object(vc, "_post_wm_mousemove", return_value=True) as mock_post,
            patch.object(vc, "_set_cursor_pos") as mock_set_pos,
            patch("agent.tools.virtual_cursor.time.sleep"),
        ):
            vc.virtual_move(500, 300, duration=0.1, hwnd=12345)

        mock_post.assert_called_once_with(12345, 500, 300)
        mock_set_pos.assert_not_called()
        self.assertEqual(events[0]["type"], "cursor_move")

    def test_virtual_drag_emits_drag_and_restores_pointer(self):
        events = []
        set_event_listener(events.append)
        calls = []

        with (
            patch.object(vc, "_last_agent_pos", (100, 100)),
            patch.object(vc, "_wait_for_user_mouse_release"),
            patch.object(vc, "_get_cursor_pos", return_value=(999, 888)),
            patch.object(vc, "_send_mouse_move_abs", side_effect=lambda x, y: calls.append(("move_abs", x, y))),
            patch.object(vc, "_set_cursor_pos", side_effect=lambda x, y: calls.append(("pos", x, y))),
            patch.object(vc, "_send_mouse_event", side_effect=lambda f, d=0: calls.append(("ev", f, d))),
            patch("agent.tools.virtual_cursor.time.sleep"),
        ):
            vc.virtual_drag(100, 100, 400, 300, button="left", duration=0.1)

        self.assertEqual([e["type"] for e in events], ["cursor_move", "cursor_drag"])
        down_idx = calls.index(("ev", vc._MOUSEEVENTF_LEFTDOWN, 0))
        up_idx = calls.index(("ev", vc._MOUSEEVENTF_LEFTUP, 0))
        # Must emit native SendInput absolute moves between DOWN and UP for WinUI/Paint
        drag_moves = [c for c in calls[down_idx + 1 : up_idx] if c[0] == "move_abs"]
        self.assertGreaterEqual(len(drag_moves), 12)
        self.assertEqual(drag_moves[-1], ("move_abs", 400, 300))
        self.assertEqual(calls[-1], ("pos", 999, 888))

    def test_virtual_desk_abs_handles_negative_multimonitor_coords(self):
        # Left vertical monitor (-1080, -393, 1080x1920) + Primary (0, 0, 3440x1440)
        vrect = (-1080, -393, 4520, 1920)
        self.assertEqual(vc._to_virtual_desk_abs(-1080, -393, vrect=vrect), (0, 0))
        self.assertEqual(vc._to_virtual_desk_abs(3439, 1526, vrect=vrect), (65535, 65535))
        ax, ay = vc._to_virtual_desk_abs(0, 0, vrect=vrect)
        self.assertTrue(15000 < ax < 16500)
        self.assertTrue(13000 < ay < 14000)

    def test_agent_cursor_overlay_renders_offscreen(self):
        import time
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        widget = AgentCursorOverlay()
        widget.show_for("Firefox Agent", phys_x=300, phys_y=200)
        widget._alpha = 1.0
        widget.move_to(700, 420, duration_ms=250)
        # Advance mid-flight along Bezier arc
        widget._move_t0 = time.monotonic() - 0.12
        widget._tick()
        self.assertGreater(widget._cur_x, 300.0)
        self.assertLess(widget._cur_x, 700.0)

        widget.trigger_click(700, 420, button="left")
        pixmap = widget.grab()
        self.assertGreater(pixmap.width(), 80)
        self.assertGreater(pixmap.height(), 60)

        widget.trigger_click(700, 420, button="scroll", direction="down")
        self.assertTrue(widget._scroll_active)
        widget.hide_cursor(immediate=True)
        app.processEvents()

    def test_overlay_leaves_bottom_strip_for_autohide_taskbar(self):
        import queue
        from PySide6.QtCore import QRect
        from PySide6.QtWidgets import QApplication
        from gui.overlay import _OverlayWindow

        app = QApplication.instance() or QApplication([])
        win = _OverlayWindow(queue.Queue(), lambda: None, None)
        full = win._screen.geometry()
        # Simulate Windows auto-hide taskbar where availableGeometry == full monitor rect
        win._apply_screen_geometry(QRect(full))
        self.assertLessEqual(win.geometry().bottom(), full.bottom() - 4)
        win.close()
        app.processEvents()


if __name__ == "__main__":
    unittest.main()
