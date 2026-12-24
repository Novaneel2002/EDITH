import asyncio
import html
import json
import math
import signal
import sys
import threading
import time
from typing import Optional

import websockets
from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QConicalGradient,
    QFont,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

WS_URI = "ws://127.0.0.1:8765"

STATE_COLORS = {
    "initializing": QColor("#38BDF8"),
    "idle": QColor("#00E5FF"),
    "active": QColor("#22D3EE"),
    "listening": QColor("#4DFAFF"),
    "thinking": QColor("#FFB800"),
    "executing": QColor("#FFB800"),
    "done": QColor("#00F5A0"),
    "confirm": QColor("#FF9F1C"),
    "error": QColor("#FF4B5C"),
    "muted": QColor("#64748B"),
}


class BackendBridge(QObject):
    """Runs an asyncio WebSocket client in a background thread and emits Qt signals."""

    state_received = Signal(dict)
    level_received = Signal(float)
    connection_changed = Signal(bool)

    def __init__(self, uri: str = WS_URI) -> None:
        super().__init__()
        self.uri = uri
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ws = None
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="jarvis-ws-client", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop = True
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)

    def send(self, payload: dict) -> None:
        if self._loop and self._loop.is_running() and self._ws is not None:
            asyncio.run_coroutine_threadsafe(self._send_async(payload), self._loop)

    async def _send_async(self, payload: dict) -> None:
        try:
            if self._ws is not None:
                await self._ws.send(json.dumps(payload))
        except Exception:
            pass

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._connect_forever())
        except Exception:
            pass

    async def _connect_forever(self) -> None:
        while not self._stop:
            try:
                async with websockets.connect(self.uri, ping_interval=20, ping_timeout=10) as ws:
                    self._ws = ws
                    self.connection_changed.emit(True)
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if msg.get("type") == "state":
                            self.state_received.emit(msg)
                        elif msg.get("type") == "level":
                            self.level_received.emit(float(msg.get("level", 0.0)))
            except Exception:
                pass
            # Runs on both errors AND clean server-side closes (previously a clean close left
            # a stale _ws and never reported the disconnect / backed off).
            self._ws = None
            self.connection_changed.emit(False)
            await asyncio.sleep(1.2)


class ArcReactorOrb(QWidget):
    """Animated Tony Stark-style concentric Arc Reactor HUD widget."""

    clicked = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(84, 84)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Left-click: Listen now (push-to-talk) | Right-click: Menu / Mic ON-OFF")

        self._state = "initializing"
        self._level = 0.0
        self._smooth_level = 0.0
        self._angle1 = 0.0
        self._angle2 = 0.0
        self._sweep_angle = 0.0
        self._cur_speed = 65.0  # deg/sec (smoothly eased)
        self._pulse = 0.0
        self._ripples: list[float] = []  # expanding 0..1 audio/state ripples
        self._ripple_cooldown = 0.0
        self._cur_r = 56.0
        self._cur_g = 189.0
        self._cur_b = 248.0
        self._last_ts = time.perf_counter()
        self._press_pos: Optional[QPoint] = None

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(16)  # silky ~60 fps with delta-time smoothing

    def set_state(self, state: str) -> None:
        if state != self._state and state in ("listening", "done"):
            self._ripples.append(0.0)
        self._state = state
        self.update()

    def set_level(self, level: float) -> None:
        self._level = max(0.0, min(1.0, level))

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._press_pos = event.globalPosition().toPoint()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._press_pos is not None:
            dist = (event.globalPosition().toPoint() - self._press_pos).manhattanLength()
            self._press_pos = None
            if dist < 6:
                self.clicked.emit()
        super().mouseReleaseEvent(event)

    def _tick(self) -> None:
        now = time.perf_counter()
        dt = min(0.05, max(0.001, now - self._last_ts))
        self._last_ts = now

        # Smooth audio level (fast attack, silky decay)
        alpha_lvl = 1.0 - math.exp(-dt * (22.0 if self._level > self._smooth_level else 9.0))
        self._smooth_level += (self._level - self._smooth_level) * alpha_lvl

        # Smooth RGB color morph between states
        target = STATE_COLORS.get(self._state, STATE_COLORS["idle"])
        alpha_col = 1.0 - math.exp(-dt * 8.0)
        self._cur_r += (target.red() - self._cur_r) * alpha_col
        self._cur_g += (target.green() - self._cur_g) * alpha_col
        self._cur_b += (target.blue() - self._cur_b) * alpha_col

        # Smooth turbine-like speed easing (deg/sec)
        if self._state == "muted":
            target_speed = 0.0
        elif self._state in ("thinking", "executing", "initializing"):
            target_speed = 165.0
        elif self._state == "listening":
            target_speed = 115.0 + self._smooth_level * 120.0
        else:
            target_speed = 38.0
        self._cur_speed += (target_speed - self._cur_speed) * (1.0 - math.exp(-dt * 6.0))

        self._angle1 = (self._angle1 + self._cur_speed * dt) % 360.0
        self._angle2 = (self._angle2 - self._cur_speed * 1.35 * dt) % 360.0
        self._sweep_angle = (self._sweep_angle + 220.0 * dt) % 360.0

        pulse_rate = 5.2 if self._state == "listening" else (3.6 if self._state in ("thinking", "executing", "initializing") else 2.0)
        self._pulse = (self._pulse + pulse_rate * dt) % (2 * math.pi)

        # Spawn sonar ripples on voice peaks while listening
        self._ripple_cooldown = max(0.0, self._ripple_cooldown - dt)
        if self._state == "listening" and self._smooth_level > 0.16 and self._ripple_cooldown <= 0.0:
            self._ripples.append(0.0)
            self._ripple_cooldown = 0.28
        self._ripples = [r + dt * 1.55 for r in self._ripples if r + dt * 1.55 < 1.0]

        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        w, h = self.width(), self.height()
        cx, cy = w / 2.0, h / 2.0
        color = QColor(int(self._cur_r), int(self._cur_g), int(self._cur_b))
        breath = math.sin(self._pulse)

        # Ambient radial glow
        glow_r = 35.0 + self._smooth_level * 6.5 + breath * 2.0
        grad = QRadialGradient(QPointF(cx, cy), glow_r)
        glow_c = QColor(color)
        glow_c.setAlpha(105 if self._state != "muted" else 30)
        grad.setColorAt(0.0, glow_c)
        mid_c = QColor(color)
        mid_c.setAlpha(35 if self._state != "muted" else 10)
        grad.setColorAt(0.55, mid_c)
        grad.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setBrush(grad)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(cx, cy), glow_r, glow_r)

        # Expanding sonar ripples (on wake / voice peaks / completion)
        for rp in self._ripples:
            rr = 14.0 + rp * 26.0
            rc = QColor(color)
            rc.setAlpha(int((1.0 - rp) * (1.0 - rp) * 180))
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(rc, 2.0 * (1.0 - rp * 0.6)))
            painter.drawEllipse(QPointF(cx, cy), rr, rr)

        # Holographic radar sweep during thinking / executing / initializing
        if self._state in ("thinking", "executing", "initializing"):
            sweep_r = 32.0
            con = QConicalGradient(QPointF(cx, cy), self._sweep_angle)
            c_head = QColor(color)
            c_head.setAlpha(120)
            c_tail = QColor(color)
            c_tail.setAlpha(0)
            con.setColorAt(0.0, c_head)
            con.setColorAt(0.28, c_tail)
            con.setColorAt(1.0, c_tail)
            painter.setBrush(con)
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPointF(cx, cy), sweep_r, sweep_r)

        # Outer segmented Arc-Reactor ring (rotating clockwise)
        outer_r = 33.0
        outer_rect = QRectF(cx - outer_r, cy - outer_r, outer_r * 2, outer_r * 2)
        pen_outer = QPen(color, 2.8)
        pen_outer.setCapStyle(Qt.RoundCap)
        painter.setPen(pen_outer)
        painter.setBrush(Qt.NoBrush)
        for seg in range(4):
            start = int((self._angle1 + seg * 90) * 16)
            painter.drawArc(outer_rect, start, 58 * 16)

        # Subtle precision tick ring
        tick_c = QColor(color)
        tick_c.setAlpha(110 if self._state != "muted" else 40)
        painter.setPen(QPen(tick_c, 1.4, Qt.SolidLine, Qt.RoundCap))
        for i in range(12):
            ang = math.radians(self._angle2 * 0.5 + i * 30.0)
            r1 = 26.5 + self._smooth_level * 2.5
            r2 = r1 + (3.2 if i % 3 == 0 else 1.8)
            painter.drawLine(
                QPointF(cx + math.cos(ang) * r1, cy + math.sin(ang) * r1),
                QPointF(cx + math.cos(ang) * r2, cy + math.sin(ang) * r2),
            )

        # Inner counter-rotating arc ring
        inner_r = 21.0 + self._smooth_level * 3.8
        inner_rect = QRectF(cx - inner_r, cy - inner_r, inner_r * 2, inner_r * 2)
        inner_c = QColor(color)
        inner_c.setAlpha(215)
        pen_inner = QPen(inner_c, 2.2)
        pen_inner.setCapStyle(Qt.RoundCap)
        painter.setPen(pen_inner)
        for seg in range(3):
            start = int((self._angle2 + seg * 120) * 16)
            painter.drawArc(inner_rect, start, 72 * 16)

        # Core energy orb
        core_r = 10.5 + self._smooth_level * 5.5 + (breath * 1.3 if self._state != "muted" else 0.0)
        core_grad = QRadialGradient(QPointF(cx, cy), core_r)
        core_grad.setColorAt(0.0, QColor("#FFFFFF") if self._state != "muted" else QColor("#94A3B8"))
        core_grad.setColorAt(0.45, color)
        core_end = QColor(color)
        core_end.setAlpha(0)
        core_grad.setColorAt(1.0, core_end)
        painter.setBrush(core_grad)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(cx, cy), core_r, core_r)


class JarvisHUD(QWidget):
    """
    Futuristic Tony Stark-style floating desktop HUD:
    - Docked in the bottom-right (or bottom-left) corner of the desktop.
    - Always-accessible Mic ON/OFF button to enable/disable 24/7 listening.
    - Smoothly expands on 'Hey Jarvis' to display live transcript & action status.
    """

    def __init__(self, bridge: BackendBridge) -> None:
        super().__init__()
        self.bridge = bridge
        self.mic_enabled = True
        self.voice_enabled = True
        self.current_state = "initializing"
        self.expanded = False
        self.dock_corner = "right"  # "right" or "left"
        self._drag_offset: Optional[QPoint] = None
        self._custom_pos = False
        self._standby_at: float = 0.0

        self._countdown_timer = QTimer(self)
        self._countdown_timer.timeout.connect(self._update_standby_countdown)
        self._countdown_timer.start(1000)

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)

        self._build_ui()
        self._connect_signals()
        self._apply_compact_mode()
        self._snap_to_corner()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(15, 15, 15, 15)
        root.setSpacing(12)

        # ---- Expanded HUD Panel (Hidden in idle standby) ----
        self.panel = QWidget(self)
        self.panel.setObjectName("hudPanel")
        panel_layout = QVBoxLayout(self.panel)
        panel_layout.setContentsMargins(21, 18, 21, 18)
        panel_layout.setSpacing(9)

        header_row = QHBoxLayout()
        self.lbl_title = QLabel("E.D.I.T.H. // LOCAL CORE")
        self.lbl_title.setObjectName("hudTitle")
        self.lbl_badge = QLabel("BOOTING")
        self.lbl_badge.setObjectName("hudBadge")
        header_row.addWidget(self.lbl_title)
        header_row.addStretch()
        header_row.addWidget(self.lbl_badge)
        panel_layout.addLayout(header_row)

        self.lbl_transcript = QLabel("")
        self.lbl_transcript.setObjectName("hudTranscript")
        self.lbl_transcript.setWordWrap(True)
        self.lbl_transcript.hide()
        panel_layout.addWidget(self.lbl_transcript)

        self.lbl_action = QLabel("Initializing local AI...")
        self.lbl_action.setObjectName("hudAction")
        self.lbl_action.setWordWrap(True)
        panel_layout.addWidget(self.lbl_action)

        self.lbl_detail = QLabel("")
        self.lbl_detail.setObjectName("hudDetail")
        self.lbl_detail.setWordWrap(True)
        self.lbl_detail.hide()
        panel_layout.addWidget(self.lbl_detail)

        # Scrollable active-session chat window (automatically cleared & hidden on Standby)
        self.chat_view = QTextBrowser(self.panel)
        self.chat_view.setObjectName("hudChat")
        self.chat_view.setReadOnly(True)
        self.chat_view.setOpenExternalLinks(False)
        self.chat_view.setMaximumHeight(165)
        self.chat_view.setMinimumHeight(60)
        self.chat_view.hide()
        panel_layout.addWidget(self.chat_view)

        # Safety confirmation bar for dangerous shell commands
        self.confirm_row_widget = QWidget(self.panel)
        confirm_row = QHBoxLayout(self.confirm_row_widget)
        confirm_row.setContentsMargins(0, 4, 0, 0)
        confirm_row.setSpacing(8)
        self.btn_approve = QPushButton("APPROVE")
        self.btn_approve.setObjectName("btnApprove")
        self.btn_cancel = QPushButton("CANCEL")
        self.btn_cancel.setObjectName("btnCancel")
        confirm_row.addWidget(self.btn_approve)
        confirm_row.addWidget(self.btn_cancel)
        self.confirm_row_widget.hide()
        panel_layout.addWidget(self.confirm_row_widget)

        # Quick text command input (for silent typing)
        self.input_row_widget = QWidget(self.panel)
        input_row = QHBoxLayout(self.input_row_widget)
        input_row.setContentsMargins(0, 4, 0, 0)
        input_row.setSpacing(6)
        self.txt_command = QLineEdit()
        self.txt_command.setObjectName("hudInput")
        self.txt_command.setPlaceholderText("Type a command (e.g. open chrome)...")
        self.btn_send = QPushButton("RUN")
        self.btn_send.setObjectName("btnSend")
        input_row.addWidget(self.txt_command)
        input_row.addWidget(self.btn_send)
        self.input_row_widget.hide()
        panel_layout.addWidget(self.input_row_widget)

        self.panel.hide()
        self._panel_opacity = QGraphicsOpacityEffect(self.panel)
        self._panel_opacity.setOpacity(0.0)
        self.panel.setGraphicsEffect(self._panel_opacity)
        self._panel_anim = QPropertyAnimation(self._panel_opacity, b"opacity", self)
        self._panel_anim.setDuration(210)
        self._panel_anim.setEasingCurve(QEasingCurve.OutCubic)
        root.addWidget(self.panel)

        # ---- Persistent Bottom Corner Dock ----
        # In idle/muted standby, only the circular Arc-Reactor Orb is visible.
        # Full dock controls + command panel expand automatically when listening/active.
        self.dock = QWidget(self)
        self.dock.setObjectName("hudDockOrbOnly")
        self.dock_layout = QHBoxLayout(self.dock)
        self.dock_layout.setContentsMargins(9, 9, 9, 9)
        self.dock_layout.setSpacing(12)

        self.orb = ArcReactorOrb(self.dock)
        self.dock_layout.addWidget(self.orb)

        self.dock_details = QWidget(self.dock)
        details_layout = QHBoxLayout(self.dock_details)
        details_layout.setContentsMargins(0, 0, 6, 0)
        details_layout.setSpacing(12)

        status_col = QVBoxLayout()
        status_col.setSpacing(1)
        self.lbl_dock_name = QLabel("E.D.I.T.H.")
        self.lbl_dock_name.setObjectName("dockName")
        self.lbl_dock_sub = QLabel("CONNECTING...")
        self.lbl_dock_sub.setObjectName("dockSub")
        status_col.addWidget(self.lbl_dock_name)
        status_col.addWidget(self.lbl_dock_sub)
        details_layout.addLayout(status_col)
        details_layout.addStretch()

        self.btn_sleep = QPushButton("SLEEP")
        self.btn_sleep.setObjectName("btnMini")
        self.btn_sleep.setToolTip("End active chat & go to Standby (clears context)")
        self.btn_sleep.setCursor(Qt.PointingHandCursor)
        self.btn_sleep.hide()
        details_layout.addWidget(self.btn_sleep)

        self.btn_type = QPushButton("CMD")
        self.btn_type.setObjectName("btnMini")
        self.btn_type.setToolTip("Type a command")
        self.btn_type.setCursor(Qt.PointingHandCursor)
        details_layout.addWidget(self.btn_type)

        self.btn_mic = QPushButton("MIC ON")
        self.btn_mic.setObjectName("btnMicOn")
        self.btn_mic.setToolTip("Toggle 24/7 Jarvis microphone listening")
        self.btn_mic.setCursor(Qt.PointingHandCursor)
        details_layout.addWidget(self.btn_mic)

        self.dock_details.hide()
        self.dock_layout.addWidget(self.dock_details)

        root.addWidget(self.dock, 0, Qt.AlignRight)

        self.setStyleSheet(
            """
            #hudDock {
                background-color: rgba(8, 15, 28, 225);
                border: 1.5px solid rgba(0, 229, 255, 130);
                border-radius: 48px;
            }
            #hudDockOrbOnly {
                background-color: rgba(8, 15, 28, 225);
                border: 1.5px solid rgba(0, 229, 255, 150);
                border-radius: 51px;
            }
            #hudPanel {
                background-color: rgba(7, 13, 25, 238);
                border: 1.5px solid rgba(0, 229, 255, 165);
                border-radius: 24px;
            }
            #dockName {
                color: #E2F8FF;
                font-family: 'Segoe UI', 'Consolas', sans-serif;
                font-size: 18px;
                font-weight: 700;
                letter-spacing: 3px;
            }
            #dockSub {
                color: #00E5FF;
                font-family: 'Consolas', 'Segoe UI', monospace;
                font-size: 15px;
                letter-spacing: 1.5px;
            }
            #hudTitle {
                color: rgba(0, 229, 255, 200);
                font-family: 'Consolas', monospace;
                font-size: 15px;
                font-weight: 700;
                letter-spacing: 2px;
            }
            #hudBadge {
                color: #04121F;
                background-color: #00E5FF;
                border-radius: 10px;
                padding: 3px 10px;
                font-family: 'Consolas', monospace;
                font-size: 13px;
                font-weight: 700;
            }
            #hudTranscript {
                color: #94A3B8;
                font-family: 'Segoe UI', sans-serif;
                font-size: 18px;
                font-style: italic;
            }
            #hudAction {
                color: #F0FAFF;
                font-family: 'Segoe UI', sans-serif;
                font-size: 21px;
                font-weight: 600;
            }
            #hudDetail {
                color: #7DD3FC;
                font-family: 'Consolas', monospace;
                font-size: 16px;
            }
            #hudChat {
                background-color: rgba(12, 24, 44, 185);
                border: 1px solid rgba(0, 229, 255, 75);
                border-radius: 12px;
                padding: 8px 10px;
                color: #E2E8F0;
                font-family: 'Segoe UI', sans-serif;
                font-size: 14px;
            }
            #btnMicOn {
                background-color: rgba(0, 229, 255, 42);
                color: #00F0FF;
                border: 1.5px solid rgba(0, 229, 255, 200);
                border-radius: 21px;
                padding: 9px 18px;
                font-family: 'Consolas', monospace;
                font-size: 15px;
                font-weight: 700;
                letter-spacing: 1.5px;
            }
            #btnMicOn:hover {
                background-color: rgba(0, 229, 255, 78);
            }
            #btnMicOff {
                background-color: rgba(255, 75, 92, 42);
                color: #FF6B7A;
                border: 1.5px solid rgba(255, 75, 92, 190);
                border-radius: 21px;
                padding: 9px 18px;
                font-family: 'Consolas', monospace;
                font-size: 15px;
                font-weight: 700;
                letter-spacing: 1.5px;
            }
            #btnMicOff:hover {
                background-color: rgba(255, 75, 92, 80);
            }
            #btnMini {
                background-color: rgba(148, 163, 184, 24);
                color: #CBD5E1;
                border: 1.5px solid rgba(148, 163, 184, 90);
                border-radius: 18px;
                padding: 9px 14px;
                font-family: 'Consolas', monospace;
                font-size: 15px;
                font-weight: 700;
            }
            #btnMini:hover {
                border-color: #00E5FF;
                color: #00E5FF;
            }
            #hudInput {
                background-color: rgba(15, 23, 42, 210);
                color: #E2F8FF;
                border: 1.5px solid rgba(0, 229, 255, 110);
                border-radius: 12px;
                padding: 9px 14px;
                font-family: 'Segoe UI', sans-serif;
                font-size: 18px;
            }
            #btnSend, #btnApprove {
                background-color: rgba(0, 229, 255, 55);
                color: #E0FCFF;
                border: 1.5px solid #00E5FF;
                border-radius: 12px;
                padding: 9px 18px;
                font-family: 'Consolas', monospace;
                font-size: 16px;
                font-weight: 700;
            }
            #btnCancel {
                background-color: rgba(255, 75, 92, 45);
                color: #FFD1D6;
                border: 1.5px solid #FF4B5C;
                border-radius: 12px;
                padding: 9px 18px;
                font-family: 'Consolas', monospace;
                font-size: 16px;
                font-weight: 700;
            }
            """
        )

    def _connect_signals(self) -> None:
        self.bridge.state_received.connect(self._on_state)
        self.bridge.level_received.connect(self.orb.set_level)
        self.bridge.connection_changed.connect(self._on_connection)

        self.btn_mic.clicked.connect(self.toggle_mic)
        self.btn_sleep.clicked.connect(lambda: self.bridge.send({"type": "standby"}))
        self.orb.clicked.connect(self._on_orb_clicked)
        self.btn_type.clicked.connect(self._toggle_text_input)
        self.btn_send.clicked.connect(self._send_typed_command)
        self.txt_command.returnPressed.connect(self._send_typed_command)
        self.btn_approve.clicked.connect(lambda: self.bridge.send({"type": "confirm_action", "approved": True}))
        self.btn_cancel.clicked.connect(lambda: self.bridge.send({"type": "confirm_action", "approved": False}))

    def _on_connection(self, connected: bool) -> None:
        if not connected:
            self.lbl_dock_sub.setText("RECONNECTING...")
            self.orb.set_state("initializing")

    def toggle_mic(self) -> None:
        self.mic_enabled = not self.mic_enabled
        self._update_mic_button()
        self.bridge.send({"type": "set_mic", "enabled": self.mic_enabled})

    def toggle_voice(self) -> None:
        self.voice_enabled = not self.voice_enabled
        self.bridge.send({"type": "set_voice", "enabled": self.voice_enabled})

    def train_voice(self) -> None:
        self.mic_enabled = True
        self._update_mic_button()
        self.bridge.send({"type": "train_voice"})

    def _update_mic_button(self) -> None:
        if self.mic_enabled:
            self.btn_mic.setText("MIC ON")
            self.btn_mic.setObjectName("btnMicOn")
        else:
            self.btn_mic.setText("MIC OFF")
            self.btn_mic.setObjectName("btnMicOff")
        self.btn_mic.style().unpolish(self.btn_mic)
        self.btn_mic.style().polish(self.btn_mic)

    def _on_orb_clicked(self) -> None:
        if self.current_state == "listening":
            self.bridge.send({"type": "cancel"})
        else:
            # Left-clicking the orb always starts listening (turns mic ON if muted).
            # Use the MIC ON/OFF button or right-click menu to mute the mic.
            self.mic_enabled = True
            self._update_mic_button()
            self.bridge.send({"type": "trigger_listen"})

    def contextMenuEvent(self, event) -> None:
        menu = QMenu(self)
        act_mic = menu.addAction("Turn Mic OFF" if self.mic_enabled else "Turn Mic ON")
        act_mic.triggered.connect(self.toggle_mic)

        act_listen = menu.addAction("Listen Now")
        act_listen.triggered.connect(self._trigger_listen_now)

        act_cmd = menu.addAction("Type Command")
        act_cmd.triggered.connect(self._toggle_text_input)

        act_train = menu.addAction("Train My Voice ('Hey Edith')")
        act_train.triggered.connect(self.train_voice)

        menu.addSeparator()
        act_voice = menu.addAction("Mute Voice Reply" if self.voice_enabled else "Enable Voice Reply")
        act_voice.triggered.connect(self.toggle_voice)

        act_corner = menu.addAction("Move to Bottom-Left" if self.dock_corner == "right" else "Move to Bottom-Right")
        act_corner.triggered.connect(lambda: self.set_corner("left" if self.dock_corner == "right" else "right"))

        menu.exec(event.globalPos())

    def _trigger_listen_now(self) -> None:
        self.mic_enabled = True
        self._update_mic_button()
        self.bridge.send({"type": "trigger_listen"})

    def _toggle_text_input(self) -> None:
        show = not self.input_row_widget.isVisible()
        self.input_row_widget.setVisible(show)
        if show:
            self._set_expanded(True)
            self.activateWindow()
            self.txt_command.setFocus()
        else:
            if self.current_state in ("idle", "muted"):
                self._set_expanded(False)

    def _send_typed_command(self) -> None:
        text = self.txt_command.text().strip()
        if not text:
            return
        self.txt_command.clear()
        self.input_row_widget.hide()
        self.bridge.send({"type": "text_command", "text": text})

    def _on_state(self, msg: dict) -> None:
        state = msg.get("state", "idle")
        detail = msg.get("detail", "")
        transcript = msg.get("transcript", "")
        action_label = msg.get("action_label", "")
        self.mic_enabled = bool(msg.get("mic_enabled", self.mic_enabled))
        self.voice_enabled = bool(msg.get("voice_enabled", self.voice_enabled))
        self.current_state = state

        self._update_mic_button()
        self.orb.set_state(state)

        badge_map = {
            "initializing": ("LOADING", "#38BDF8"),
            "idle": ("STANDBY", "#00E5FF"),
            "active": ("ACTIVE", "#22D3EE"),
            "listening": ("LISTENING", "#4DFAFF"),
            "thinking": ("ANALYZING", "#FFB800"),
            "executing": ("EXECUTING", "#FFB800"),
            "done": ("COMPLETE", "#00F5A0"),
            "confirm": ("CONFIRM", "#FF9F1C"),
            "error": ("ALERT", "#FF4B5C"),
            "muted": ("MIC OFF", "#64748B"),
        }
        badge_text, badge_color = badge_map.get(state, (state.upper(), "#00E5FF"))
        self.lbl_badge.setText(badge_text)
        self.lbl_badge.setStyleSheet(
            f"color: #04121F; background-color: {badge_color}; border-radius: 10px; "
            "padding: 3px 10px; font-family: 'Consolas', monospace; font-size: 13px; font-weight: 700;"
        )

        # Dock subtitle
        if state == "idle":
            self.lbl_dock_sub.setText("SAY 'HEY EDITH'")
        elif state == "active":
            self.lbl_dock_sub.setText("ACTIVE CHAT")
        elif state == "muted":
            self.lbl_dock_sub.setText("LISTENING PAUSED")
        else:
            self.lbl_dock_sub.setText(badge_text)

        # Render current session chat log (cleared automatically on Standby)
        chat = msg.get("chat") or []
        if chat and state != "idle":
            lines = []
            for item in chat[-10:]:
                role = item.get("role", "")
                txt = html.escape(str(item.get("text", "")))
                if role == "user":
                    lines.append(f"<div style='margin-bottom:4px;'><span style='color:#38BDF8;font-weight:700;'>You:</span> <span style='color:#CBD5E1;'>{txt}</span></div>")
                else:
                    lines.append(f"<div style='margin-bottom:6px;'><span style='color:#00F5A0;font-weight:700;'>Edith:</span> <span style='color:#F8FAFC;'>{txt}</span></div>")
            self.chat_view.setHtml("".join(lines))
            self.chat_view.verticalScrollBar().setValue(self.chat_view.verticalScrollBar().maximum())
            self.chat_view.show()
        else:
            self.chat_view.clear()
            self.chat_view.hide()

        self.btn_sleep.setVisible(bool(msg.get("active_session", False)))
        self._standby_at = float(msg.get("standby_at", 0.0) or 0.0)
        self._update_standby_countdown()

        # Panel content
        if transcript:
            shown = transcript if len(transcript) <= 140 else transcript[:137] + "..."
            self.lbl_transcript.setText(f'"{shown}"')
            self.lbl_transcript.show()
        else:
            self.lbl_transcript.hide()

        if action_label:
            self.lbl_action.setText(action_label)
            if detail and detail != action_label:
                self.lbl_detail.setText(detail)
                self.lbl_detail.show()
            else:
                self.lbl_detail.hide()
        else:
            self.lbl_action.setText(detail or badge_text)
            self.lbl_detail.hide()

        self.confirm_row_widget.setVisible(state == "confirm")

        should_expand = (
            state in ("initializing", "active", "listening", "thinking", "executing", "done", "confirm", "error")
            or self.input_row_widget.isVisible()
        )
        self._set_expanded(should_expand)

    def _update_standby_countdown(self) -> None:
        if self.current_state == "active" and self._standby_at > 0:
            rem = max(0, int(round(self._standby_at - time.time())))
            mins, secs = divmod(rem, 60)
            self.lbl_badge.setText(f"ACTIVE {mins}:{secs:02d}")
            self.lbl_dock_sub.setText(f"ACTIVE · {mins}:{secs:02d}")

    def _apply_compact_mode(self) -> None:
        self.panel.hide()
        self.dock_details.hide()
        self.dock.setObjectName("hudDockOrbOnly")
        self.dock.style().unpolish(self.dock)
        self.dock.style().polish(self.dock)
        self.dock_layout.setContentsMargins(9, 9, 9, 9)
        self.dock.setFixedSize(102, 102)
        self.setFixedWidth(132)
        self.adjustSize()

    def _set_expanded(self, expand: bool) -> None:
        was_expanded = self.expanded
        self.expanded = expand
        self.panel.setVisible(expand)
        self.dock_details.setVisible(expand)
        if expand:
            self.dock.setObjectName("hudDock")
            self.dock.setMinimumSize(0, 0)
            self.dock.setMaximumSize(16777215, 16777215)
            self.dock_layout.setContentsMargins(12, 9, 15, 9)
            self.setFixedWidth(540)
            if not was_expanded:
                self._panel_anim.stop()
                self._panel_anim.setStartValue(0.0)
                self._panel_anim.setEndValue(1.0)
                self._panel_anim.start()
            else:
                self._panel_opacity.setOpacity(1.0)
        else:
            self._panel_anim.stop()
            self._panel_opacity.setOpacity(0.0)
            self.dock.setObjectName("hudDockOrbOnly")
            self.dock_layout.setContentsMargins(9, 9, 9, 9)
            self.dock.setFixedSize(102, 102)
            self.setFixedWidth(132)
        self.dock.style().unpolish(self.dock)
        self.dock.style().polish(self.dock)
        if self.layout() is not None:
            self.layout().activate()
        hint = self.sizeHint()
        self.resize(self.width(), max(hint.height(), self.minimumSizeHint().height()))
        if not self._custom_pos:
            self._snap_to_corner()

    def set_corner(self, corner: str) -> None:
        self.dock_corner = corner
        self._custom_pos = False
        self._snap_to_corner()

    def _snap_to_corner(self) -> None:
        screen = QApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        margin = 18
        if self.dock_corner == "left":
            x = geo.left() + margin
        else:
            x = geo.right() - self.width() - margin
        y = geo.bottom() - self.height() - margin
        self.move(x, y)

    # Allow dragging the HUD smoothly anywhere on the desktop
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            self._custom_pos = True
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)


def _create_tray_icon() -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor("#00E5FF"), 6))
    p.drawEllipse(10, 10, 44, 44)
    p.setBrush(QColor("#00E5FF"))
    p.setPen(Qt.NoPen)
    p.drawEllipse(22, 22, 20, 20)
    p.end()
    return QIcon(pix)


def main() -> None:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    bridge = BackendBridge(WS_URI)
    hud = JarvisHUD(bridge)
    hud.show()
    bridge.start()

    tray = QSystemTrayIcon(_create_tray_icon(), app)
    tray.setToolTip("E.D.I.T.H. Local Assistant")
    menu = QMenu()

    act_mic = QAction("Toggle Mic ON/OFF", menu)
    act_mic.triggered.connect(hud.toggle_mic)
    menu.addAction(act_mic)

    act_voice = QAction("Toggle E.D.I.T.H. Voice Reply ON/OFF", menu)
    act_voice.triggered.connect(hud.toggle_voice)
    menu.addAction(act_voice)

    act_listen = QAction("Listen Now", menu)
    act_listen.triggered.connect(hud._trigger_listen_now)
    menu.addAction(act_listen)

    act_train = QAction("Train My Voice ('Hey Edith')", menu)
    act_train.triggered.connect(hud.train_voice)
    menu.addAction(act_train)

    menu.addSeparator()

    act_right = QAction("Dock Bottom-Right", menu)
    act_right.triggered.connect(lambda: hud.set_corner("right"))
    menu.addAction(act_right)

    act_left = QAction("Dock Bottom-Left", menu)
    act_left.triggered.connect(lambda: hud.set_corner("left"))
    menu.addAction(act_left)

    menu.addSeparator()

    act_quit = QAction("Quit E.D.I.T.H.", menu)

    def _quit():
        bridge.stop()
        tray.hide()
        app.quit()

    # Let Ctrl+C cleanly quit the Qt event loop instead of spamming KeyboardInterrupt in _tick()
    signal.signal(signal.SIGINT, lambda *_: _quit())

    act_quit.triggered.connect(_quit)
    menu.addAction(act_quit)

    tray.setContextMenu(menu)
    tray.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
