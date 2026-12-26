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
    QRect,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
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
        self._thread = threading.Thread(target=self._run, name="edith-ws-client", daemon=True)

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
        # Lightweight animation: only runs during active/busy states (~18 fps);
        # completely stopped in idle/muted/done/error so HUD uses ~0% CPU/GPU at rest.
        self._timer.setInterval(55)
        self._timer.start()

    def set_state(self, state: str) -> None:
        self._state = state
        target = STATE_COLORS.get(state, STATE_COLORS["idle"])
        if state in ("listening", "thinking", "executing", "initializing", "active"):
            self._last_ts = time.perf_counter()
            if not self._timer.isActive():
                self._timer.start(55)
        else:
            # Snap directly to target color and pause animation timer (0% idle GPU/CPU)
            self._timer.stop()
            self._cur_r = float(target.red())
            self._cur_g = float(target.green())
            self._cur_b = float(target.blue())
            self._smooth_level = 0.0
            self._level = 0.0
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
        dt = min(0.12, max(0.001, now - self._last_ts))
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

        pulse_rate = 4.5 if self._state == "listening" else (3.2 if self._state in ("thinking", "executing", "initializing") else 1.8)
        self._pulse = (self._pulse + pulse_rate * dt) % (2 * math.pi)

        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        w, h = self.width(), self.height()
        cx, cy = w / 2.0, h / 2.0
        color = QColor(int(self._cur_r), int(self._cur_g), int(self._cur_b))
        breath = math.sin(self._pulse) if self._timer.isActive() else 0.0

        # Subtle ambient glow (lightweight single radial gradient)
        glow_r = 34.0 + self._smooth_level * 5.0
        grad = QRadialGradient(QPointF(cx, cy), glow_r)
        glow_c = QColor(color)
        glow_c.setAlpha(85 if self._state != "muted" else 28)
        grad.setColorAt(0.0, glow_c)
        grad.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setBrush(grad)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(cx, cy), glow_r, glow_r)

        # Outer segmented Arc-Reactor ring
        outer_r = 33.0
        outer_rect = QRectF(cx - outer_r, cy - outer_r, outer_r * 2, outer_r * 2)
        pen_outer = QPen(color, 2.8)
        pen_outer.setCapStyle(Qt.RoundCap)
        painter.setPen(pen_outer)
        painter.setBrush(Qt.NoBrush)
        for seg in range(4):
            start = int((self._angle1 + seg * 90) * 16)
            painter.drawArc(outer_rect, start, 58 * 16)

        # Inner counter-rotating arc ring
        inner_r = 21.0 + self._smooth_level * 3.5
        inner_rect = QRectF(cx - inner_r, cy - inner_r, inner_r * 2, inner_r * 2)
        inner_c = QColor(color)
        inner_c.setAlpha(210)
        pen_inner = QPen(inner_c, 2.2)
        pen_inner.setCapStyle(Qt.RoundCap)
        painter.setPen(pen_inner)
        for seg in range(3):
            start = int((self._angle2 + seg * 120) * 16)
            painter.drawArc(inner_rect, start, 72 * 16)

        # Core energy orb
        core_r = 10.5 + self._smooth_level * 4.5 + (breath * 1.1 if self._state != "muted" else 0.0)
        core_grad = QRadialGradient(QPointF(cx, cy), core_r)
        core_grad.setColorAt(0.0, QColor("#FFFFFF") if self._state != "muted" else QColor("#94A3B8"))
        core_grad.setColorAt(0.45, color)
        core_end = QColor(color)
        core_end.setAlpha(0)
        core_grad.setColorAt(1.0, core_end)
        painter.setBrush(core_grad)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(cx, cy), core_r, core_r)


class EdithHUD(QWidget):
    """
    Futuristic Tony Stark-style floating desktop HUD:
    - Docked in the bottom-right (or bottom-left) corner of the desktop.
    - Always-accessible Mic ON/OFF button to enable/disable 24/7 listening.
    - Smoothly expands on 'Hey Edith' to display live transcript & action status.
    """

    def __init__(self, bridge: BackendBridge) -> None:
        super().__init__()
        self.bridge = bridge
        self.mic_enabled = True
        self.voice_enabled = True
        self.current_state = "initializing"
        self.expanded = False
        self.dock_corner = "right"  # "right" or "left"
        self._open_left = True
        self._open_up = True
        self._drag_offset: Optional[QPoint] = None
        self._custom_pos = False
        self._compact_anchor: Optional[QPoint] = None
        self._standby_at: float = 0.0
        self._expand_progress: float = 0.0
        self._panel_h: int = 0
        self._expanded_w: int = 540
        self._anim_mode: Optional[str] = None
        self._anim_params: dict = {}

        self._countdown_timer = QTimer(self)
        self._countdown_timer.timeout.connect(self._update_standby_countdown)
        self._countdown_timer.start(1000)

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)

        self._build_ui()
        self._connect_signals()
        self._apply_compact_mode()
        self._snap_to_corner()

    def _build_ui(self) -> None:
        # ---- Expanded HUD Panel (Hidden in idle standby) ----
        # Positioned explicitly (no top-level QLayout) so transitions never resize
        # the layered window per frame or trigger text reflow / layout fighting.
        self.panel = QWidget(self)
        self.panel.setObjectName("hudPanel")
        self.panel.setAttribute(Qt.WA_StyledBackground, True)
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
        self._panel_opacity.setEnabled(False)
        self.panel.setGraphicsEffect(self._panel_opacity)

        self._transition_anim = QVariantAnimation(self)
        self._transition_anim.setStartValue(0.0)
        self._transition_anim.setEndValue(1.0)
        self._transition_anim.valueChanged.connect(self._on_transition_step)
        self._transition_anim.finished.connect(self._on_transition_finished)

        # ---- Persistent Bottom Corner Dock ----
        # In idle/muted standby, only the circular Arc-Reactor Orb is visible (102x102, radius 51).
        # When active, the dock smoothly stretches into a capsule pill of the exact same height (102px)
        # while the orb stays anchored at the exact same global pixel coordinate.
        self.dock = QWidget(self)
        self.dock.setObjectName("hudDock")
        self.dock.setAttribute(Qt.WA_StyledBackground, True)

        self.orb = ArcReactorOrb(self.dock)

        self.dock_clip = QWidget(self.dock)
        self.dock_clip.setAttribute(Qt.WA_TranslucentBackground, True)
        self.dock_clip.hide()

        self.dock_details = QWidget(self.dock_clip)
        self.dock_details.setAttribute(Qt.WA_TranslucentBackground, True)
        self._details_opacity = QGraphicsOpacityEffect(self.dock_details)
        self._details_opacity.setOpacity(0.0)
        self._details_opacity.setEnabled(False)
        self.dock_details.setGraphicsEffect(self._details_opacity)

        self.details_layout = QHBoxLayout(self.dock_details)
        self.details_layout.setContentsMargins(0, 0, 0, 0)
        self.details_layout.setSpacing(8)

        status_col = QVBoxLayout()
        status_col.setContentsMargins(0, 0, 0, 0)
        status_col.setSpacing(2)
        status_col.addStretch()
        self.lbl_dock_name = QLabel("E.D.I.T.H.")
        self.lbl_dock_name.setObjectName("dockName")
        self.lbl_dock_sub = QLabel("CONNECTING...")
        self.lbl_dock_sub.setObjectName("dockSub")
        status_col.addWidget(self.lbl_dock_name)
        status_col.addWidget(self.lbl_dock_sub)
        status_col.addStretch()
        self.details_layout.addLayout(status_col)
        self.details_layout.addStretch()

        self.btn_sleep = QPushButton("SLEEP")
        self.btn_sleep.setObjectName("btnMini")
        self.btn_sleep.setToolTip("End active chat & go to Standby (clears context)")
        self.btn_sleep.setCursor(Qt.PointingHandCursor)
        self.btn_sleep.hide()
        self.details_layout.addWidget(self.btn_sleep, 0, Qt.AlignVCenter)

        self.btn_type = QPushButton("CMD")
        self.btn_type.setObjectName("btnMini")
        self.btn_type.setToolTip("Type a command")
        self.btn_type.setCursor(Qt.PointingHandCursor)
        self.details_layout.addWidget(self.btn_type, 0, Qt.AlignVCenter)

        self.btn_mic = QPushButton("MIC ON")
        self.btn_mic.setObjectName("btnMicOn")
        self.btn_mic.setToolTip("Toggle 24/7 E.D.I.T.H. microphone listening")
        self.btn_mic.setCursor(Qt.PointingHandCursor)
        self.details_layout.addWidget(self.btn_mic, 0, Qt.AlignVCenter)

        self.dock.raise_()

        self.setStyleSheet(
            """
            #hudDock {
                background-color: rgba(8, 15, 28, 225);
                border: 1.5px solid rgba(0, 229, 255, 145);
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
                border-radius: 18px;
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
                border-radius: 18px;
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

    @staticmethod
    def _smooth_step(x: float) -> float:
        x = max(0.0, min(1.0, x))
        return x * x * (3.0 - 2.0 * x)

    def _apply_compact_mode(self) -> None:
        self._expand_progress = 0.0
        self._panel_h = 0
        self.panel.hide()
        self.dock_clip.hide()
        self._panel_opacity.setEnabled(False)
        self._details_opacity.setEnabled(False)
        self.resize(132, 132)
        self._layout_children(0.0, 0)

    def _orb_global_center(self) -> QPoint:
        if self.orb.width() > 0 and self.orb.height() > 0:
            return self.orb.mapToGlobal(self.orb.rect().center())
        return self.frameGeometry().center()

    def _current_screen_geometry(self, ref_point: Optional[QPoint] = None) -> QRect:
        if ref_point is None:
            ref_point = self._orb_global_center()
        screen = QApplication.screenAt(ref_point)
        if screen is None:
            screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return QRect(0, 0, 1920, 1080)
        return screen.availableGeometry()

    def _clamp_pos_to_screen(self, pos: QPoint, width: int, height: int, geo: QRect) -> QPoint:
        max_x = geo.left() + geo.width() - width
        max_y = geo.top() + geo.height() - height
        x = geo.left() if max_x < geo.left() else max(geo.left(), min(pos.x(), max_x))
        y = geo.top() if max_y < geo.top() else max(geo.top(), min(pos.y(), max_y))
        return QPoint(x, y)

    def _docked_orb_anchor(self, geo: QRect) -> QPoint:
        margin = 18
        if self.dock_corner == "left":
            ax = geo.left() + margin + 66
        else:
            ax = geo.left() + geo.width() - margin - 66
        ay = geo.top() + geo.height() - margin - 66
        return QPoint(ax, ay)

    def _set_window_geometry_preserving_orb(self, win_w: int, win_h: int, anchor: QPoint, geo: QRect) -> None:
        orb_local_x = (win_w - 66) if self._open_left else 66
        orb_local_y = (win_h - 66) if self._open_up else 66
        pos = self._clamp_pos_to_screen(QPoint(anchor.x() - orb_local_x, anchor.y() - orb_local_y), win_w, win_h, geo)
        self.setGeometry(pos.x(), pos.y(), win_w, win_h)

    def _measure_target_panel_height(self, panel_w: int, geo: QRect) -> int:
        layout = self.panel.layout()
        if layout is None:
            return 100
        self.panel.setMinimumWidth(panel_w)
        self.panel.setMaximumWidth(panel_w)
        self.panel.setMinimumHeight(0)
        self.panel.setMaximumHeight(16777215)
        layout.invalidate()
        layout.activate()
        hint_h = max(self.panel.sizeHint().height(), self.panel.minimumSizeHint().height())
        if layout.hasHeightForWidth():
            hfw = layout.heightForWidth(panel_w)
            if hfw > 0:
                hint_h = max(hint_h, hfw)
        max_panel_h = max(80, geo.height() - 144)
        return max(60, min(hint_h, max_panel_h))

    def _layout_children(self, progress: float, panel_h: int) -> None:
        pad = 15
        outer_pad = 24
        gap = 12
        dock_h = 102
        orb_size = 84
        orb_pad = 9
        orb_reserve = orb_size + orb_pad + 6  # 99px on the orb side

        win_w = self.width()
        win_h = self.height()
        expanded_dock_w = max(dock_h, self._expanded_w - 2 * pad)
        full_details_w = max(0, expanded_dock_w - outer_pad - orb_reserve)

        dock_t = self._smooth_step(min(1.0, progress / 0.78))
        details_t = self._smooth_step(max(0.0, min(1.0, (progress - 0.14) / 0.66)))
        panel_t = self._smooth_step(max(0.0, min(1.0, (progress - 0.18) / 0.82)))

        cur_dock_w = int(round(dock_h + (expanded_dock_w - dock_h) * dock_t))
        dock_x = (win_w - pad - cur_dock_w) if self._open_left else pad
        dock_y = (win_h - pad - dock_h) if self._open_up else pad
        self.dock.setGeometry(dock_x, dock_y, cur_dock_w, dock_h)

        orb_x = (cur_dock_w - orb_pad - orb_size) if self._open_left else orb_pad
        self.orb.setGeometry(orb_x, orb_pad, orb_size, orb_size)

        clip_w = max(0, cur_dock_w - outer_pad - orb_reserve)
        if clip_w > 0 and details_t > 0.01:
            clip_x = outer_pad if self._open_left else orb_reserve
            self.dock_clip.setGeometry(clip_x, 0, clip_w, dock_h)
            details_x = 0 if self._open_left else (clip_w - full_details_w)
            self.dock_details.setGeometry(details_x, 0, full_details_w, dock_h)
            if details_t >= 0.995:
                self._details_opacity.setEnabled(False)
            else:
                self._details_opacity.setEnabled(True)
                self._details_opacity.setOpacity(details_t)
            if not self.dock_clip.isVisible():
                self.dock_clip.show()
            if not self.dock_details.isVisible():
                self.dock_details.show()
        else:
            if self.dock_clip.isVisible():
                self.dock_clip.hide()
            self._details_opacity.setEnabled(False)

        if panel_h > 0 and panel_t > 0.01:
            slide = int(round((1.0 - panel_t) * 16))
            panel_x = pad
            if self._open_up:
                panel_y = dock_y - gap - panel_h + slide
            else:
                panel_y = dock_y + dock_h + gap - slide
            self.panel.setGeometry(panel_x, panel_y, expanded_dock_w, panel_h)
            if panel_t >= 0.995:
                self._panel_opacity.setEnabled(False)
            else:
                self._panel_opacity.setEnabled(True)
                self._panel_opacity.setOpacity(panel_t)
            if not self.panel.isVisible():
                self.panel.show()
            self.dock.raise_()
        else:
            if self.panel.isVisible():
                self.panel.hide()
            self._panel_opacity.setEnabled(False)

    def _on_transition_step(self, value: float) -> None:
        p = self._anim_params
        if not p:
            return
        v = float(value)
        if self._anim_mode == "expand":
            self._expand_progress = max(0.0, min(1.0, v))
            self._layout_children(self._expand_progress, self._panel_h)
        elif self._anim_mode == "resize_panel":
            cur_h = int(round(p["start_panel_h"] + (p["end_panel_h"] - p["start_panel_h"]) * v))
            self._panel_h = max(60, cur_h)
            self._layout_children(1.0, self._panel_h)

    def _on_transition_finished(self) -> None:
        mode = self._anim_mode
        p = self._anim_params
        self._anim_mode = None
        if not p:
            return
        geo = p["geo"]
        anchor = p["anchor"]

        if mode == "expand":
            if self.expanded:
                self._expand_progress = 1.0
                target_win_h = min(geo.height(), 132 + 12 + self._panel_h)
                if self.width() != self._expanded_w or self.height() != target_win_h:
                    self._set_window_geometry_preserving_orb(self._expanded_w, target_win_h, anchor, geo)
                self._layout_children(1.0, self._panel_h)
            else:
                self._expand_progress = 0.0
                self._panel_h = 0
                self.panel.hide()
                self.dock_clip.hide()
                self._panel_opacity.setEnabled(False)
                self._details_opacity.setEnabled(False)
                target_anchor = self._compact_anchor or anchor
                self._compact_anchor = None
                if not self._custom_pos:
                    target_anchor = self._docked_orb_anchor(geo)
                self._set_window_geometry_preserving_orb(132, 132, target_anchor, geo)
                self._layout_children(0.0, 0)
        elif mode == "resize_panel":
            self._panel_h = p["end_panel_h"]
            target_win_h = min(geo.height(), 132 + 12 + self._panel_h)
            if self.width() != self._expanded_w or self.height() != target_win_h:
                self._set_window_geometry_preserving_orb(self._expanded_w, target_win_h, anchor, geo)
            self._layout_children(1.0, self._panel_h)

    def _set_expanded(self, expand: bool) -> None:
        was_expanded = self.expanded
        is_animating = self._transition_anim.state() == QVariantAnimation.Running

        if not was_expanded and not expand and not is_animating and self._expand_progress <= 0.001:
            return

        anchor = self._orb_global_center()
        geo = self._current_screen_geometry(anchor)
        if not self._custom_pos:
            anchor = self._docked_orb_anchor(geo)

        if expand:
            end_w = min(540, max(320, geo.width()))
            end_panel_h = self._measure_target_panel_height(end_w - 30, geo)
            end_win_h = min(geo.height(), 132 + 12 + end_panel_h)

            if not was_expanded:
                if self._expand_progress <= 0.001:
                    self._compact_anchor = anchor
                    if not self._custom_pos:
                        self._open_left = self.dock_corner == "right"
                        self._open_up = True
                    else:
                        self._open_left = anchor.x() > geo.center().x()
                        self._open_up = anchor.y() >= geo.center().y()

                self._transition_anim.stop()
                self.expanded = True
                self._expanded_w = end_w
                self._panel_h = end_panel_h

                # Resize top-level window ONCE before animating so the orb never jitters.
                self._set_window_geometry_preserving_orb(end_w, end_win_h, anchor, geo)
                self._layout_children(self._expand_progress, self._panel_h)

                duration_ms = max(90, int(round(300 * (1.0 - self._expand_progress))))
                self._anim_mode = "expand"
                self._anim_params = {"anchor": anchor, "geo": geo}
                self._transition_anim.setStartValue(self._expand_progress)
                self._transition_anim.setEndValue(1.0)
                self._transition_anim.setDuration(duration_ms)
                self._transition_anim.setEasingCurve(QEasingCurve.Linear)
                self._transition_anim.start()
                return

            # Already expanded (or mid-expand):
            if is_animating and self._anim_mode == "expand":
                # Keep the current expand animation uninterrupted; just update panel target if needed.
                if abs(end_panel_h - self._panel_h) <= 2 and end_w == self._expanded_w:
                    return
                self._expanded_w = end_w
                self._panel_h = end_panel_h
                if end_win_h > self.height() or end_w != self.width():
                    self._set_window_geometry_preserving_orb(end_w, max(self.height(), end_win_h), anchor, geo)
                self._layout_children(self._expand_progress, self._panel_h)
                self._anim_params = {"anchor": anchor, "geo": geo}
                return

            if abs(end_panel_h - self._panel_h) <= 2 and end_w == self._expanded_w and not is_animating:
                return

            self._transition_anim.stop()
            start_panel_h = self._panel_h if self._panel_h > 0 else end_panel_h
            self._expanded_w = end_w
            needed_win_h = max(self.height(), end_win_h)
            if self.width() != end_w or self.height() != needed_win_h:
                self._set_window_geometry_preserving_orb(end_w, needed_win_h, anchor, geo)
                self._layout_children(1.0, start_panel_h)

            self._anim_mode = "resize_panel"
            self._anim_params = {
                "start_panel_h": start_panel_h,
                "end_panel_h": end_panel_h,
                "anchor": anchor,
                "geo": geo,
            }
            self._transition_anim.setStartValue(0.0)
            self._transition_anim.setEndValue(1.0)
            self._transition_anim.setDuration(200)
            self._transition_anim.setEasingCurve(QEasingCurve.OutCubic)
            self._transition_anim.start()
        else:
            self._transition_anim.stop()
            self.expanded = False
            if self._expand_progress <= 0.001:
                self._anim_mode = "expand"
                self._anim_params = {"anchor": anchor, "geo": geo}
                self._on_transition_finished()
                return

            duration_ms = max(90, int(round(240 * self._expand_progress)))
            self._anim_mode = "expand"
            self._anim_params = {"anchor": anchor, "geo": geo}
            self._transition_anim.setStartValue(self._expand_progress)
            self._transition_anim.setEndValue(0.0)
            self._transition_anim.setDuration(duration_ms)
            self._transition_anim.setEasingCurve(QEasingCurve.Linear)
            self._transition_anim.start()

    def set_corner(self, corner: str) -> None:
        self.dock_corner = corner
        self._custom_pos = False
        self._compact_anchor = None
        self._open_left = corner == "right"
        self._open_up = True
        self._layout_children(self._expand_progress, self._panel_h)
        self._snap_to_corner()

    def _snap_to_corner(self) -> None:
        geo = self._current_screen_geometry(self.frameGeometry().center())
        margin = 18
        if self.dock_corner == "left":
            x = geo.left() + margin
        else:
            x = geo.left() + geo.width() - self.width() - margin
        y = geo.top() + geo.height() - self.height() - margin
        self.move(self._clamp_pos_to_screen(QPoint(x, y), self.width(), self.height(), geo))

    # Allow dragging the HUD smoothly anywhere on the desktop
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            self._custom_pos = True
            self._compact_anchor = None
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        was_dragging = self._drag_offset is not None
        self._drag_offset = None
        if was_dragging and self._custom_pos:
            geo = self._current_screen_geometry(self.frameGeometry().center())
            clamped = self._clamp_pos_to_screen(self.pos(), self.width(), self.height(), geo)
            if clamped != self.pos():
                self.move(clamped)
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
    hud = EdithHUD(bridge)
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
