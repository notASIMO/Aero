"""Click-through on-screen guidance overlay for Aero (Dynamic Island laser beam, target highlight, step card).

Runs its PyQt6 transparent window in an isolated helper child process (`python overlay.py --daemon`)
controlled via JSON lines over stdin so Qt's main-thread requirement never collides with pywebview's
WinForms STA message loop in main.py.
"""
from __future__ import annotations

import atexit
import ctypes
import json
import math
import os
import subprocess
import sys
import threading
import time
from typing import Optional

IS_WIN = sys.platform == "win32"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_NOACTIVATE = 0x08000000


def get_primary_screen_size() -> tuple[int, int]:
    """Return physical primary monitor (width, height) in pixels."""
    if IS_WIN:
        try:
            u32 = ctypes.windll.user32
            w = int(u32.GetSystemMetrics(0))
            h = int(u32.GetSystemMetrics(1))
            if w > 0 and h > 0:
                return w, h
        except Exception:
            pass
    return 1920, 1080


def normalize_rect(rect, screen_w: int, screen_h: int) -> Optional[tuple[int, int, int, int]]:
    """Validate and clamp a [left, top, right, bottom] rect to screen bounds."""
    if not rect or len(rect) != 4:
        return None
    try:
        l, t, r, b = (int(round(float(v))) for v in rect)
    except (TypeError, ValueError):
        return None
    if r <= l or b <= t:
        return None
    l = max(0, min(screen_w - 4, l))
    t = max(0, min(screen_h - 4, t))
    r = max(l + 4, min(screen_w, r))
    b = max(t + 4, min(screen_h, b))
    return (l, t, r, b)


def compute_beam_endpoints(
    target_rect: tuple[int, int, int, int],
    screen_w: int,
    pill_y: int = 46,
) -> tuple[tuple[int, int], tuple[int, int]]:
    """Compute laser beam start (bottom-center of Dynamic Island pill) and target edge anchor."""
    sx = screen_w // 2
    sy = max(12, int(pill_y))
    l, t, r, b = target_rect
    cx = (l + r) // 2
    cy = (t + b) // 2
    # Anchor beam on the perimeter point facing the pill rather than obscure inner label text
    if t >= sy + 16:
        return (sx, sy), (cx, t)
    if cx < sx:
        return (sx, sy), (r, cy)
    if cx > sx:
        return (sx, sy), (l, cy)
    return (sx, sy), (cx, b)


def compute_card_rect(
    target_rect: tuple[int, int, int, int],
    screen_w: int,
    screen_h: int,
    card_w: int = 310,
    card_h: int = 86,
    margin: int = 14,
) -> tuple[int, int, int, int]:
    """Place the floating guidance card near target_rect without overlapping target or top pill."""
    l, t, r, b = target_rect
    cx = (l + r) // 2
    top_clearance = 58  # keep Dynamic Island unobstructed

    x = max(12, min(screen_w - card_w - 12, cx - card_w // 2))
    # 1. Prefer directly below target
    if b + margin + card_h <= screen_h - 12:
        return (x, b + margin, card_w, card_h)
    # 2. Above target (staying below Dynamic Island)
    if t - margin - card_h >= top_clearance:
        return (x, t - margin - card_h, card_w, card_h)
    # 3. To the right of target
    if r + margin + card_w <= screen_w - 12:
        y = max(top_clearance, min(screen_h - card_h - 12, (t + b - card_h) // 2))
        return (r + margin, y, card_w, card_h)
    # 4. To the left of target
    if l - margin - card_w >= 12:
        y = max(top_clearance, min(screen_h - card_h - 12, (t + b - card_h) // 2))
        return (l - margin - card_w, y, card_w, card_h)
    # Fallback: safe bottom-center
    return (max(12, (screen_w - card_w) // 2), max(top_clearance, screen_h - card_h - 24), card_w, card_h)


class _OverlayClient:
    """Thread-safe controller managing the lazy PyQt6 overlay child process."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None

    def _disabled(self) -> bool:
        if os.environ.get("AERO_NO_OVERLAY") == "1":
            return True
        if "pytest" in sys.modules and os.environ.get("AERO_FORCE_OVERLAY") != "1":
            return True
        return False

    def _ensure_proc(self) -> Optional[subprocess.Popen]:
        if self._disabled():
            return None
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        try:
            py = sys.executable
            if IS_WIN and os.path.basename(py).lower() == "pythonw.exe":
                py_console = os.path.join(os.path.dirname(py), "python.exe")
                if os.path.exists(py_console):
                    py = py_console
            self._proc = subprocess.Popen(
                [py, os.path.abspath(__file__), "--daemon"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                creationflags=CREATE_NO_WINDOW,
            )
            return self._proc
        except Exception:
            self._proc = None
            return None

    def send(self, payload: dict) -> bool:
        with self._lock:
            for attempt in range(2):
                proc = self._ensure_proc()
                if proc is None or proc.stdin is None:
                    return False
                try:
                    proc.stdin.write(json.dumps(payload) + "\n")
                    proc.stdin.flush()
                    return True
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    self._proc = None
                    if attempt == 0:
                        continue
            return False

    def shutdown(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            if proc is None:
                return
            try:
                if proc.stdin:
                    proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass


_CLIENT = _OverlayClient()
atexit.register(_CLIENT.shutdown)


def show_guidance(
    rect: tuple[int, int, int, int] | list[int],
    title: str,
    subtitle: str = "",
    step: str = "STEP 1",
    timeout: float = 7.0,
) -> bool:
    """Display an on-screen pointer beam, glowing target highlight, and floating instruction card."""
    sw, sh = get_primary_screen_size()
    norm = normalize_rect(rect, sw, sh)
    if norm is None:
        return False
    return _CLIENT.send({
        "cmd": "show",
        "rect": list(norm),
        "title": (title or "")[:90],
        "subtitle": (subtitle or "")[:140],
        "step": (step or "GUIDE")[:24],
        "timeout": max(1.0, min(30.0, float(timeout))),
    })


def clear_guidance() -> bool:
    """Hide any visible guidance overlay."""
    return _CLIENT.send({"cmd": "clear"})


def shutdown_overlay() -> None:
    """Terminate the helper overlay process if running."""
    _CLIENT.shutdown()


# ----------------------------------------------------------------------------
# PyQt6 translucent click-through daemon process
# ----------------------------------------------------------------------------
def _apply_win32_click_through(hwnd: int) -> None:
    if not IS_WIN or not hwnd:
        return
    try:
        u32 = ctypes.windll.user32
        ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ex |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_NOACTIVATE
        u32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)
        # SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED
        u32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0020)
    except Exception:
        pass


def _run_daemon() -> int:
    try:
        from PyQt6 import QtCore, QtGui, QtWidgets
    except Exception:
        return 1

    if IS_WIN:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass

    app = QtWidgets.QApplication(sys.argv)

    class GuidanceWindow(QtWidgets.QWidget):
        command_received = QtCore.pyqtSignal(dict)

        def __init__(self):
            super().__init__()
            self.setWindowFlags(
                QtCore.Qt.WindowType.FramelessWindowHint
                | QtCore.Qt.WindowType.WindowStaysOnTopHint
                | QtCore.Qt.WindowType.Tool
                | QtCore.Qt.WindowType.WindowTransparentForInput
                | QtCore.Qt.WindowType.WindowDoesNotAcceptFocus
            )
            self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

            self._state: Optional[dict] = None
            self._phase = 0.0
            self._hide_at = 0.0

            self._anim_timer = QtCore.QTimer(self)
            self._anim_timer.setInterval(33)
            self._anim_timer.timeout.connect(self._tick)

            self.command_received.connect(self._on_command)

        def _sync_screen_bounds(self):
            screen = app.primaryScreen()
            if screen is not None:
                geo = screen.geometry()
                self.setGeometry(geo)
                return geo.width(), geo.height()
            sw, sh = get_primary_screen_size()
            self.setGeometry(0, 0, sw, sh)
            return sw, sh

        @QtCore.pyqtSlot(dict)
        def _on_command(self, msg: dict):
            cmd = msg.get("cmd")
            if cmd == "quit":
                app.quit()
                return
            if cmd == "clear":
                self._state = None
                self._anim_timer.stop()
                self.hide()
                return
            if cmd == "show":
                self.show()
                sw, sh = self._sync_screen_bounds()
                dpr = self.devicePixelRatioF() or 1.0
                raw_rect = msg.get("rect") or [0, 0, 0, 0]
                scaled = [int(round(v / dpr)) for v in raw_rect]
                norm = normalize_rect(scaled, sw, sh)
                if norm is None:
                    return
                self._state = {
                    "rect": norm,
                    "title": msg.get("title", ""),
                    "subtitle": msg.get("subtitle", ""),
                    "step": msg.get("step", "GUIDE"),
                }
                self._phase = 0.0
                self._hide_at = time.monotonic() + float(msg.get("timeout", 7.0))
                _apply_win32_click_through(int(self.winId()))
                if not self._anim_timer.isActive():
                    self._anim_timer.start()
                self.update()

        def _tick(self):
            if self._state is None or time.monotonic() >= self._hide_at:
                self._state = None
                self._anim_timer.stop()
                self.hide()
                return
            self._phase = (self._phase + 0.14) % (2.0 * math.pi)
            self.update()

        def paintEvent(self, event):
            if not self._state:
                return
            painter = QtGui.QPainter(self)
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)

            w = self.width()
            h = self.height()
            rect = self._state["rect"]
            l, t, r, b = rect
            pulse = 0.5 + 0.5 * math.sin(self._phase)

            # 1. Laser beam from Dynamic Island pill bottom edge to target perimeter
            (sx, sy), (tx, ty) = compute_beam_endpoints(rect, w, pill_y=46)
            grad = QtGui.QLinearGradient(sx, sy, tx, ty)
            grad.setColorAt(0.0, QtGui.QColor(0, 245, 212, 220))
            grad.setColorAt(0.6, QtGui.QColor(56, 189, 248, 210))
            grad.setColorAt(1.0, QtGui.QColor(0, 245, 212, 245))

            glow_pen = QtGui.QPen(QtGui.QColor(0, 245, 212, int(65 + 45 * pulse)), 6.0)
            glow_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            painter.setPen(glow_pen)
            painter.drawLine(sx, sy, tx, ty)

            beam_pen = QtGui.QPen(QtGui.QBrush(grad), 2.2)
            beam_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            painter.setPen(beam_pen)
            painter.drawLine(sx, sy, tx, ty)

            # Endpoint dot
            painter.setBrush(QtGui.QColor(0, 245, 212, 240))
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.drawEllipse(QtCore.QPointF(tx, ty), 4.5 + 1.5 * pulse, 4.5 + 1.5 * pulse)

            # 2. Target spotlight halo + sharp neon border
            pad = 4
            hl = QtCore.QRectF(l - pad, t - pad, (r - l) + 2 * pad, (b - t) + 2 * pad)
            halo_pen = QtGui.QPen(QtGui.QColor(0, 245, 212, int(75 + 65 * pulse)), 6.0)
            painter.setPen(halo_pen)
            painter.setBrush(QtGui.QColor(0, 245, 212, int(14 + 14 * pulse)))
            painter.drawRoundedRect(hl, 10.0, 10.0)

            core_pen = QtGui.QPen(QtGui.QColor(56, 189, 248, 235), 2.0)
            painter.setPen(core_pen)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(hl, 10.0, 10.0)

            # 3. Floating step card
            cx, cy, cw, ch = compute_card_rect(rect, w, h)
            card = QtCore.QRectF(cx, cy, cw, ch)
            painter.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 42), 1.0))
            painter.setBrush(QtGui.QColor(9, 13, 24, 236))
            painter.drawRoundedRect(card, 14.0, 14.0)

            # Top accent rim
            painter.setPen(QtGui.QPen(QtGui.QColor(0, 245, 212, 140), 1.5))
            painter.drawLine(int(cx + 16), int(cy + 1), int(cx + cw - 16), int(cy + 1))

            # Step pill badge
            step_font = QtGui.QFont("Segoe UI", 8, QtGui.QFont.Weight.Bold)
            painter.setFont(step_font)
            painter.setPen(QtGui.QColor(0, 245, 212, 245))
            painter.drawText(
                QtCore.QRectF(cx + 14, cy + 10, cw - 28, 18),
                QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                self._state["step"].upper(),
            )

            # Main instruction title (elided cleanly so it never clips mid-glyph)
            title_font = QtGui.QFont("Segoe UI", 10, QtGui.QFont.Weight.DemiBold)
            painter.setFont(title_font)
            painter.setPen(QtGui.QColor(244, 248, 255, 250))
            title_fm = QtGui.QFontMetrics(title_font)
            elided_title = title_fm.elidedText(self._state["title"], QtCore.Qt.TextElideMode.ElideRight, int(cw - 28))
            painter.drawText(
                QtCore.QRectF(cx + 14, cy + 29, cw - 28, 24),
                QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                elided_title,
            )

            if self._state["subtitle"]:
                sub_font = QtGui.QFont("Segoe UI", 9)
                painter.setFont(sub_font)
                painter.setPen(QtGui.QColor(168, 186, 214, 215))
                sub_fm = QtGui.QFontMetrics(sub_font)
                elided_sub = sub_fm.elidedText(self._state["subtitle"], QtCore.Qt.TextElideMode.ElideRight, int(cw - 28))
                painter.drawText(
                    QtCore.QRectF(cx + 14, cy + 54, cw - 28, 22),
                    QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                    elided_sub,
                )

    win = GuidanceWindow()
    quitting = threading.Event()

    def _stdin_reader():
        try:
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                win.command_received.emit(msg)
                if msg.get("cmd") == "quit":
                    quitting.set()
                    break
        finally:
            quitting.set()
            win.command_received.emit({"cmd": "quit"})

    threading.Thread(target=_stdin_reader, daemon=True).start()
    if quitting.is_set():
        return 0
    return app.exec()


if __name__ == "__main__":
    if "--daemon" in sys.argv:
        raise SystemExit(_run_daemon())
