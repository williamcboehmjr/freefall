"""Modern modular dark-glass UI for Freefall on Windows."""

from __future__ import annotations

import html
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from PySide6.QtCore import (
    QEasingCurve,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    QTimer,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QGuiApplication,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from freefall.capture.displays import list_displays

from .memory import AGENT_DIR, compact_memory, get_memory_stats, refresh_environment
from .platform_utils import exclude_window_from_capture
from .sensenova_client import get_sensenova_client
from .settings import KOKORO_VOICES, AppSettings, get_ollama_base_url, list_audio_devices, list_ollama_models
from .updater import UpdateInfo, UpdaterWorker
from .version import GITHUB_REPO, __version__
from .win_open import choose_callout_anchor, foreground_window_rect

ACCENT_PRESETS = (
    ("Indigo", "#6366F1"),
    ("Blue", "#3B82F6"),
    ("Cyan", "#06B6D4"),
    ("Emerald", "#10B981"),
    ("Violet", "#8B5CF6"),
    ("Rose", "#F43F5E"),
    ("Amber", "#F59E0B"),
)


def _accent_pair(hex_color: str) -> tuple[str, str]:
    c = QColor(hex_color)
    if not c.isValid():
        c = QColor("#6366F1")
    lighter = c.lighter(114)
    return c.name(), lighter.name()


def _rgba(hex_color: str, alpha: float) -> str:
    c = QColor(hex_color)
    if not c.isValid():
        c = QColor("#6366F1")
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha:.2f})"


_ASSETS_DIR = Path(__file__).resolve().parent / "assets"
_CHEVRON_DOWN_SVG = (_ASSETS_DIR / "chevron_down.svg").as_posix()
_CHECK_WHITE_SVG = (_ASSETS_DIR / "check_white.svg").as_posix()


def build_qss(accent_hex: str = "#6366F1") -> str:
    ac, _ = _accent_pair(accent_hex)
    if sys.platform == "darwin":
        ui_font = '"-apple-system", "SF Pro Text", sans-serif'
        mono_font = '"SF Mono", "Menlo", monospace'
    else:
        ui_font = '"Segoe UI Variable", "Segoe UI", sans-serif'
        mono_font = '"Cascadia Mono", "Consolas", monospace'
    return f"""
* {{
    font-family: {ui_font};
    color: #F4F5F8;
}}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background-color: rgba(255, 255, 255, 0.055);
    border: 1px solid rgba(255, 255, 255, 0.14);
    border-radius: 9px;
    padding: 4px 10px;
    min-height: 24px;
    font-size: 12px;
    color: #F4F5F8;
    selection-background-color: {ac};
}}
QComboBox {{
    padding: 4px 32px 4px 10px;
}}
QComboBox QLineEdit {{
    background-color: transparent;
    border: none;
    padding: 0 2px 0 0;
    margin: 0;
    min-height: 0;
}}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border: 1px solid {ac};
    background-color: {_rgba(ac, 0.10)};
}}
QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 28px;
    border-left: 1px solid rgba(255, 255, 255, 0.12);
    border-top-right-radius: 8px;
    border-bottom-right-radius: 8px;
    background-color: rgba(255, 255, 255, 0.05);
}}
QComboBox::drop-down:hover {{
    background-color: rgba(255, 255, 255, 0.12);
}}
QComboBox::down-arrow {{
    image: url("{_CHEVRON_DOWN_SVG}");
    width: 12px;
    height: 12px;
}}
QComboBox QAbstractItemView {{
    background-color: #131620;
    border: 1px solid rgba(255, 255, 255, 0.14);
    selection-background-color: {ac};
    color: #F4F5F8;
    padding: 4px;
}}
QPlainTextEdit {{
    background-color: rgba(255, 255, 255, 0.03);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 10px;
    padding: 8px 10px;
    font-family: {mono_font};
    font-size: 11px;
    color: #D6DBE8;
}}
QScrollBar:vertical {{
    width: 6px;
    background: transparent;
}}
QScrollBar::handle:vertical {{
    background: rgba(255, 255, 255, 0.16);
    border-radius: 3px;
    min-height: 24px;
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px;
}}
QCheckBox {{
    spacing: 9px;
    font-size: 12px;
    color: #DCE0EC;
}}
QCheckBox::indicator {{
    width: 16px;
    height: 16px;
    border-radius: 5px;
    border: 1px solid rgba(255, 255, 255, 0.24);
    background: rgba(255, 255, 255, 0.04);
}}
QCheckBox::indicator:checked {{
    background: {ac};
    border-color: {ac};
    image: url("{_CHECK_WHITE_SVG}");
}}
"""


def make_tray_icon(state: str = "idle", accent_hex: str = "#6366F1") -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setBrush(QColor(13, 16, 23))
    p.setPen(QPen(QColor(255, 255, 255, 42), 2))
    p.drawEllipse(4, 4, 56, 56)

    ac = QColor(accent_hex)
    if not ac.isValid():
        ac = QColor("#6366F1")
    ring_color = {
        "idle": QColor(148, 163, 184),
        "listening": ac,
        "thinking": ac.lighter(120),
        "acting": ac,
    }.get(state, ac)

    p.setPen(QPen(ring_color, 5))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawEllipse(15, 15, 34, 34)
    if state != "idle":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ring_color)
        p.drawEllipse(25, 25, 14, 14)
    p.end()
    return QIcon(pix)


def _make_transport_icon(kind: str, color_hex: str) -> QIcon:
    """Crisp minimalist vector transport icon (play / pause / stop) on a 32x32 transparent canvas."""
    pix = QPixmap(32, 32)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    col = QColor(color_hex)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(col)
    if kind == "play":
        poly = QPolygonF([QPointF(9.5, 6.0), QPointF(25.5, 16.0), QPointF(9.5, 26.0)])
        p.drawPolygon(poly)
    elif kind == "pause":
        p.drawRoundedRect(QRectF(8.0, 6.5, 5.5, 19.0), 2.0, 2.0)
        p.drawRoundedRect(QRectF(18.5, 6.5, 5.5, 19.0), 2.0, 2.0)
    elif kind == "stop":
        p.drawRoundedRect(QRectF(7.5, 7.5, 17.0, 17.0), 3.0, 3.0)
    p.end()
    return QIcon(pix)


def _make_callout_icon(kind: str, color_hex: str) -> QIcon:
    """Minimalist 24x24 vector icon for callout pin / close buttons."""
    pix = QPixmap(24, 24)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    col = QColor(color_hex)
    pen = QPen(col, 1.8)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    if kind == "close":
        p.drawLine(QPointF(7.5, 7.5), QPointF(16.5, 16.5))
        p.drawLine(QPointF(16.5, 7.5), QPointF(7.5, 16.5))
    elif kind == "pin":
        p.drawLine(QPointF(12.0, 14.0), QPointF(12.0, 19.5))
        p.drawLine(QPointF(8.0, 13.5), QPointF(16.0, 13.5))
        p.drawLine(QPointF(9.5, 6.0), QPointF(14.5, 6.0))
        p.drawLine(QPointF(9.5, 6.0), QPointF(8.5, 13.5))
        p.drawLine(QPointF(14.5, 6.0), QPointF(15.5, 13.5))
    p.end()
    return QIcon(pix)


class MicWaveform(QWidget):
    """Compact 5-bar animated voice level indicator."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(26, 18)
        self._level = 0.0
        self._active = False
        self._accent = QColor("#6366F1")

    def set_accent(self, accent_hex: str) -> None:
        c = QColor(accent_hex)
        if c.isValid():
            self._accent = c
            self.update()

    def set_active(self, active: bool) -> None:
        self._active = active
        if not active:
            self._level = 0.0
        self.update()

    def set_level(self, level: float) -> None:
        self._level = max(0.0, min(1.0, level))
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        weights = (0.45, 0.85, 1.0, 0.78, 0.5)
        bar_w = 3
        gap = 2.5
        total_w = 5 * bar_w + 4 * gap
        start_x = (self.width() - total_w) / 2.0
        mid_y = self.height() / 2.0
        color = self._accent if self._active else QColor(138, 146, 166, 140)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        for idx, w in enumerate(weights):
            h = 4.0 + (12.0 * max(0.18, self._level) * w if self._active else 0.0)
            x = start_x + idx * (bar_w + gap)
            p.drawRoundedRect(int(x), int(mid_y - h / 2.0), bar_w, int(h), 1.5, 1.5)


class CollapsibleSection(QWidget):
    """Modular panel section with smooth animated expand/collapse."""

    toggled = Signal(bool)
    height_changing = Signal()

    def __init__(self, title: str, content: QWidget, expanded: bool = True, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._expanded = expanded
        self._content = content

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(5)

        self._hdr_row = QHBoxLayout()
        self._hdr_row.setContentsMargins(2, 0, 2, 0)
        self._hdr_row.setSpacing(6)

        self._toggle_btn = QPushButton(f"{'▾' if expanded else '▸'}  {title.upper()}")
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.setFlat(True)
        self._toggle_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; padding: 2px 0; "
            "font-size: 10px; font-weight: 700; letter-spacing: 0.7px; color: #8A93AA; text-align: left; }"
            "QPushButton:hover { color: #D7DCE9; }"
        )
        self._toggle_btn.clicked.connect(lambda: self.set_expanded(not self._expanded))
        self._title = title

        self._hdr_row.addWidget(self._toggle_btn)
        self._hdr_row.addStretch(1)
        lay.addLayout(self._hdr_row)

        self._wrap = QWidget()
        wlay = QVBoxLayout(self._wrap)
        wlay.setContentsMargins(0, 0, 0, 0)
        wlay.addWidget(content)
        lay.addWidget(self._wrap)

        self._anim = QPropertyAnimation(self._wrap, b"maximumHeight", self)
        self._anim.setDuration(180)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(lambda _v: self.height_changing.emit())
        self._anim.finished.connect(self._on_anim_done)

        if not expanded:
            self._wrap.setMaximumHeight(0)
            self._wrap.setVisible(False)
        else:
            self._wrap.setMaximumHeight(16777215)
            self._wrap.setVisible(True)

    def add_header_widget(self, widget: QWidget) -> None:
        self._hdr_row.addWidget(widget)

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool, animate: bool = True) -> None:
        if self._expanded == expanded:
            return
        self._expanded = expanded
        self._toggle_btn.setText(f"{'▾' if expanded else '▸'}  {self._title.upper()}")
        self.toggled.emit(expanded)

        if not animate:
            self._wrap.setVisible(expanded)
            self._wrap.setMaximumHeight(16777215 if expanded else 0)
            self.height_changing.emit()
            return

        self._anim.stop()
        if expanded:
            self._wrap.setVisible(True)
            self._wrap.setMaximumHeight(16777215)
            target_h = max(36, self._content.sizeHint().height() + 4)
            self._wrap.setMaximumHeight(0)
            self._anim.setStartValue(0)
            self._anim.setEndValue(target_h)
        else:
            cur_h = max(0, self._wrap.height())
            self._wrap.setMaximumHeight(cur_h)
            self._anim.setStartValue(cur_h)
            self._anim.setEndValue(0)
        self._anim.start()

    def _on_anim_done(self) -> None:
        if self._expanded:
            self._wrap.setMaximumHeight(16777215)
        else:
            self._wrap.setVisible(False)
        self.height_changing.emit()


def _activate_macos_app() -> None:
    """Bring the LSUIElement app forward on macOS so popup menus and dialogs stay visible."""
    if sys.platform != "darwin":
        return
    try:
        from AppKit import NSApplication

        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
    except Exception:
        pass


def _apply_macos_popup_level(widget: QWidget) -> None:
    """Keep a Qt popup menu above floating NSFloatingWindowLevel+1 tool windows on macOS."""
    if sys.platform != "darwin":
        return
    try:
        import objc
        from AppKit import (
            NSPopUpMenuWindowLevel,
            NSWindowCollectionBehaviorCanJoinAllSpaces,
            NSWindowCollectionBehaviorFullScreenAuxiliary,
        )

        view = objc.objc_object(c_void_p=int(widget.winId()))
        ns_win = view.window() if view is not None else None
        if ns_win is not None:
            ns_win.setHidesOnDeactivate_(False)
            ns_win.setLevel_(NSPopUpMenuWindowLevel)
            ns_win.setCollectionBehavior_(
                NSWindowCollectionBehaviorCanJoinAllSpaces
                | NSWindowCollectionBehaviorFullScreenAuxiliary
            )
    except Exception:
        pass


def _apply_macos_floating(widget: QWidget) -> None:
    """Keep a Qt tool window floating above all apps and excluded from OS screen captures."""
    exclude_window_from_capture(widget)
    if sys.platform != "darwin":
        return
    try:
        import objc
        from AppKit import (
            NSFloatingWindowLevel,
            NSWindowCollectionBehaviorCanJoinAllSpaces,
            NSWindowCollectionBehaviorFullScreenAuxiliary,
        )

        view = objc.objc_object(c_void_p=int(widget.winId()))
        ns_win = view.window() if view is not None else None
        if ns_win is not None:
            ns_win.setHidesOnDeactivate_(False)
            ns_win.setLevel_(NSFloatingWindowLevel + 1)
            ns_win.setCollectionBehavior_(
                NSWindowCollectionBehaviorCanJoinAllSpaces
                | NSWindowCollectionBehaviorFullScreenAuxiliary
            )
    except Exception:
        pass


def _move_widget_to_corner(widget: QWidget, corner: str, offset_y: int = 0) -> None:
    """Move a floating widget to a screen corner ('top-left'|'top-right'|'bottom-left'|'bottom-right')."""
    from PySide6.QtGui import QGuiApplication

    screens = QGuiApplication.screens()
    screen = widget.screen() or QGuiApplication.primaryScreen() or (screens[0] if screens else None)
    if screen is None:
        return
    geo = screen.availableGeometry()
    w = max(widget.width(), widget.sizeHint().width())
    h = max(widget.height(), widget.sizeHint().height())
    c = (corner or "top-right").strip().lower()
    mx, my = 16, 12
    x = geo.x() + mx if "left" in c else geo.x() + geo.width() - w - mx
    if "bottom" in c:
        y = geo.y() + geo.height() - h - my - offset_y
    else:
        y = geo.y() + my + offset_y
    widget.move(max(geo.x() + 8, x), max(geo.y() + 8, y))


class StatusPill(QWidget):
    """Minimal floating always-on-top status, voice, pen, and panel pill."""

    toggle_mic_clicked = Signal()
    toggle_panel_clicked = Signal()
    pen_toggled = Signal(bool)
    hide_to_tray_clicked = Signal()
    stop_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._drag_pos: QPoint | None = None
        self._state = "idle"
        self._live_on = False
        self._pen_on = False
        self._accent = "#6366F1"
        self._hotkey = "Ctrl+Alt+Space"

        root = QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)

        self._shell = QFrame()
        self._shell.setStyleSheet(
            """
            QFrame {
                background-color: rgba(12, 14, 21, 240);
                border: 1px solid rgba(255, 255, 255, 0.13);
                border-radius: 19px;
            }
            """
        )

        row = QHBoxLayout(self._shell)
        row.setContentsMargins(10, 5, 8, 5)
        row.setSpacing(6)

        self._dot = QLabel("●")
        self._dot.setFixedWidth(12)
        self._dot.setStyleSheet("border: none; background: transparent; color: #7C859B; font-size: 10px;")

        self._label = QLabel("Freefall · Idle")
        self._label.setFixedWidth(116)
        self._label.setStyleSheet(
            "border: none; background: transparent; color: #ECEEF4; font-size: 12px; font-weight: 600;"
        )

        self._wave = MicWaveform()
        self._wave.setStyleSheet("border: none; background: transparent;")

        self._mic_btn = QPushButton("Live")
        self._mic_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._mic_btn.setFixedHeight(22)
        self._mic_btn.clicked.connect(self.toggle_mic_clicked.emit)

        self._pen_btn = QPushButton("Pen")
        self._pen_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pen_btn.setFixedHeight(26)
        self._pen_btn.setToolTip("Sketch on screen (right-click screen to exit)")
        self._pen_btn.clicked.connect(self._on_pen_click)

        self._panel_btn = QPushButton("Panel")
        self._panel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._panel_btn.setFixedHeight(26)
        self._panel_btn.setStyleSheet(
            """
            QPushButton {
                background-color: rgba(255, 255, 255, 0.06);
                border: 1px solid rgba(255, 255, 255, 0.10);
                border-radius: 12px;
                padding: 0 10px;
                color: #D2D6E2;
                font-size: 11px;
                font-weight: 500;
            }
            QPushButton:hover { background-color: rgba(255, 255, 255, 0.13); }
            """
        )
        self._panel_btn.clicked.connect(self.toggle_panel_clicked.emit)

        self._close_btn = QPushButton("×")
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.setFixedSize(22, 22)
        self._close_btn.setToolTip("Hide to system tray")
        self._close_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 11px; color: #8A93AA; font-size: 13px; }"
            "QPushButton:hover { background: rgba(255,255,255,0.10); color: #F4F5F8; }"
        )
        self._close_btn.clicked.connect(self.hide_to_tray_clicked.emit)

        row.addWidget(self._dot)
        row.addWidget(self._label)
        row.addStretch(1)
        row.addWidget(self._wave)
        row.addWidget(self._mic_btn)
        row.addWidget(self._pen_btn)
        row.addWidget(self._panel_btn)
        row.addWidget(self._close_btn)
        root.addWidget(self._shell)
        self.setFixedWidth(404)
        self.setFixedHeight(50)

        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(150)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade_hide_connected = False

        self._style_mic_btn(False)
        self._style_pen_btn(False)

    def set_accent(self, accent_hex: str) -> None:
        self._accent = accent_hex
        self._wave.set_accent(accent_hex)
        self._style_mic_btn(self._live_on or self._state == "listening")
        self.set_state(self._state)

    def fade_show(self) -> None:
        self._fade.stop()
        if self._fade_hide_connected:
            try:
                self._fade.finished.disconnect(self.hide)
            except Exception:
                pass
            self._fade_hide_connected = False
        self.setWindowOpacity(0.0)
        self.show()
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.start()

    def fade_hide(self) -> None:
        if not self.isVisible():
            return
        self._fade.stop()
        if not self._fade_hide_connected:
            self._fade.finished.connect(self.hide)
            self._fade_hide_connected = True
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(0.0)
        self._fade.start()

    def _on_pen_click(self) -> None:
        self._pen_on = not self._pen_on
        self._style_pen_btn(self._pen_on)
        self.pen_toggled.emit(self._pen_on)

    def set_pen(self, active: bool) -> None:
        self._pen_on = active
        self._style_pen_btn(active)

    def _style_pen_btn(self, on: bool) -> None:
        if on:
            self._pen_btn.setStyleSheet(
                "QPushButton { background-color: rgba(56, 189, 248, 0.25); border: 1px solid #38BDF8; "
                "border-radius: 12px; padding: 0 9px; color: #E0F2FE; font-size: 11px; font-weight: 600; }"
            )
        else:
            self._pen_btn.setStyleSheet(
                "QPushButton { background-color: rgba(255, 255, 255, 0.06); border: 1px solid rgba(255, 255, 255, 0.10); "
                "border-radius: 12px; padding: 0 9px; color: #D2D6E2; font-size: 11px; font-weight: 500; }"
                "QPushButton:hover { background-color: rgba(255, 255, 255, 0.13); }"
            )

    def _style_mic_btn(self, hot: bool) -> None:
        ac, hov = _accent_pair(self._accent)
        if hot:
            self._mic_btn.setText("Live On")
            self._mic_btn.setStyleSheet(
                f"QPushButton {{ background-color: {ac}; border: none; border-radius: 10px; "
                f"padding: 0 7px; color: #FFFFFF; font-size: 10px; font-weight: 600; }}"
                f"QPushButton:hover {{ background-color: {hov}; }}"
            )
        else:
            self._mic_btn.setText("Live")
            self._mic_btn.setStyleSheet(
                f"QPushButton {{ background-color: rgba(255, 255, 255, 0.06); border: 1px solid rgba(255, 255, 255, 0.10); "
                f"border-radius: 10px; padding: 0 7px; color: #D2D6E2; font-size: 10px; font-weight: 500; }}"
                f"QPushButton:hover {{ background-color: {_rgba(ac, 0.24)}; border-color: {ac}; }}"
            )

    def set_live(self, active: bool) -> None:
        self._live_on = active
        self._style_mic_btn(active)
        self._wave.set_active(active)
        self._shell.update()
        self.update()

    def set_hotkey_hint(self, hotkey: str) -> None:
        self._hotkey = hotkey
        self._mic_btn.setToolTip(f"Toggle Freefall Live mode ({hotkey})")

    def set_state(self, state: str) -> None:
        self._state = state
        ac, hov = _accent_pair(self._accent)
        colors = {
            "idle": ("#7C859B", "Idle"),
            "listening": (ac, "Live"),
            "thinking": (hov, "Thinking"),
            "acting": (ac, "Acting"),
            "paused": ("#F59E0B", "Paused"),
        }
        dot_color, text = colors.get(state, ("#7C859B", state.title()))
        self._dot.setStyleSheet(f"border: none; background: transparent; color: {dot_color}; font-size: 10px;")
        self._label.setText(f"Freefall · {text}")
        hot = self._live_on or state == "listening"
        self._wave.set_active(hot)
        self._style_mic_btn(hot)
        self._shell.update()
        self.update()

    def set_audio_level(self, level: float) -> None:
        self._wave.set_level(level)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, _event) -> None:
        self._drag_pos = None

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.stop_clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _apply_macos_floating(self)

    def move_to_corner(self, corner: str) -> None:
        _move_widget_to_corner(self, corner, offset_y=0)


_TICKER_SUPPRESS_RE = re.compile(
    r"(?i)("
    r"tailing\s+.*\.jsonl"
    r"|dynamic\s+budget:"
    r"|budget\s+extended"
    r"|extended\s+tool\s+budget"
    r"|budget\s+extension"
    r"|agent\s+memory\s+ready"
    r"|run\s+ended:"
    r"|turn\s+\d+:\s+\d+\s+cmd"
    r"|turn\s+\d+\s+emitted\s+0"
    r"|blocked\s+duplicate\s+click"
    r"|coord_normalized"
    r"|planner\s+model\s+switched\s+to"
    r"|connecting\s+live\s*\("
    r"|watch\s+armed"
    r"|uia\s+on\b"
    r"|mcp\s+drive\s+consent:"
    r"|mcp\s+action\s+(?:approved|denied)"
    r"|settings\s+saved\s*&\s*applied"
    r"|compacting\s+agent\s+memory"
    r"|^memory:\s+\d+\s+active"
    r")"
)
_SENSITIVE_TEXT_RE = re.compile(
    r"(?i)(password|passwd|passcode|secret|token|api[_\s-]?key|\bpin\b|ssn|cvv)"
)


def _short_host(raw: str) -> str:
    s = (raw or "").strip().strip("'\"")
    if not s:
        return ""
    if "://" not in s and "." in s and " " not in s:
        s = "https://" + s
    try:
        parsed = urlparse(s)
        host = (parsed.hostname or "").strip()
        if host.startswith("www."):
            host = host[4:]
        if host:
            return host
    except Exception:
        pass
    return s.split("/", 1)[0].strip()


def _ticker_clip(text: str, limit: int = 72) -> str:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip(" ,;:-") + "…"


def _extract_arg(args: str, *names: str) -> str:
    for name in names:
        m = re.search(rf"""(?:^|[\s,])\b{re.escape(name)}\s*=\s*(['"])(.*?)\1""", args)
        if m:
            return m.group(2).strip()
        m = re.search(rf"""(?:^|[\s,])\b{re.escape(name)}\s*=\s*([^,\s)]+)""", args)
        if m:
            return m.group(1).strip().strip("'\"")
    return ""


def _humanize_key_press(key_text: str) -> str:
    k = (key_text or "").strip().strip("'\"").lower()
    if k in {"return", "enter"}:
        return "Pressing Enter…"
    if k in {"esc", "escape"}:
        return "Pressing Escape…"
    return "Using a shortcut…"


def _humanize_typed_text(txt: str) -> str:
    clean = (txt or "").strip()
    if not clean or len(clean) > 24 or _SENSITIVE_TEXT_RE.search(clean):
        return "Typing…"
    return f"Typing “{_ticker_clip(clean, 24)}”…"


def _humanize_ticker(kind: str, msg: str) -> str | None:
    """Translate technical engine/runner logs into short plain-English ticker text."""
    if kind == "timing":
        return None
    raw = re.sub(r"\s+", " ", (msg or "")).strip()
    if not raw:
        return None

    # Check high-priority human-facing lifecycle messages before suppression.
    if re.search(r"(?i)paused:\s*user\s+moved\s+mouse", raw):
        return "Paused — you took over the mouse"

    m_ask = re.match(r"^(?:\[[^\]]+\]\s*)?ask_user:\s*(.+)$", raw, flags=re.IGNORECASE)
    if m_ask:
        return _ticker_clip(m_ask.group(1))

    if re.search(
        r"(?i)(halted.*loop|stopped\s+scrolling|scroll\s+produced\s+identical)", raw
    ):
        return "Pausing — didn't find what I needed"

    if re.search(r"(?i)kill\s+switch", raw):
        return "Stopped"

    if _TICKER_SUPPRESS_RE.search(raw) or re.search(r"(?i)\bstep_details\b", raw):
        return None

    if re.search(r"(?i)(verifying\s+screen\s+state|\bassessor\b)", raw):
        return "Double-checking the result…"

    if re.search(r"(?i)live\s+connected", raw):
        return "Listening — go ahead and speak"

    if re.search(r"(?i)turn\s+\d+\s+planning", raw):
        return "Thinking through next step…"

    if re.search(r"(?i)thinking\s+deeper", raw):
        return "Taking a closer look…"

    if re.search(r"(?i)\bnoca\s+replan\b", raw):
        return "Adjusting the plan…"

    m_plan = re.match(r"(?i)^noca\s+plan\b(?:\s*\([^)]*\))?:\s*(.*)$", raw)
    if m_plan:
        first = m_plan.group(1).split("|", 1)[0].strip()
        first = re.sub(r"^\[[^\]]+\]\s*", "", first).strip()
        if first:
            return _ticker_clip(f"Working on: {first}")
        return "Planning next steps…"

    # NOCA / structured tool calls: "[s1] tool_name(args...)"
    m_tool = re.match(r"^(?:\[[^\]]+\]\s*)?([a-z]+_[a-z0-9_]+)\((.*)\)$", raw)
    if m_tool:
        tool = m_tool.group(1).lower()
        args = m_tool.group(2)
        if tool == "browser_open_url":
            host = _short_host(_extract_arg(args, "url", "href") or args)
            return _ticker_clip(f"Opening {host}…") if host else "Opening webpage…"
        if tool == "browser_search_web":
            q = _extract_arg(args, "query", "q")
            if q and len(q) <= 32:
                return f"Searching for “{q}”…"
            return "Searching the web…"
        if tool == "browser_inspect_page":
            return "Reading the webpage…"
        if tool == "browser_download_url":
            url_arg = _extract_arg(args, "url", "href", "path")
            fname = Path(urlparse(url_arg).path).name if url_arg else ""
            if fname and "." in fname and len(fname) <= 36:
                return f"Downloading {fname}…"
            return "Downloading file…"
        if tool == "browser_list_tabs":
            return "Checking open tabs…"
        if tool == "browser_read_tab":
            return "Reading the current tab…"
        if tool == "browser_switch_tab":
            return "Switching browser tabs…"
        if tool == "terminal_open_app":
            app = _extract_arg(args, "app", "name", "target") or args.strip().strip("'\"")
            return _ticker_clip(f"Opening {app}…") if app else "Opening app…"
        if tool in {"terminal_list_dir", "terminal_read_file", "terminal_stat_file"}:
            return "Checking your files…"
        if tool == "terminal_run_cmd":
            return "Running a quick command…"
        if tool == "computer_observe":
            return "Looking at your screen…"
        if tool == "computer_click":
            target = _extract_arg(args, "target", "label", "name", "text")
            if target:
                return _ticker_clip(f"Clicking “{target}”…")
            return "Clicking on screen…"
        if tool == "computer_type":
            return _humanize_typed_text(_extract_arg(args, "text", "value", "content"))
        if tool == "computer_press":
            return _humanize_key_press(_extract_arg(args, "key", "keys", "combo") or args)
        if tool == "computer_scroll":
            return "Scrolling the page…"
        if tool == "computer_wait":
            return "Waiting a moment…"

    # Raw Freefall commands: e.g. `1.2  open "Chrome"`, `click 450 300 left`, `type "hi"`
    m_cmd = re.sub(r"^\d+(?:\.\d+)?\s+", "", raw).strip()
    m_open = re.match(r"""(?i)^open\s+(?:['"]([^'"]+)['"]|(\S+))""", m_cmd)
    if m_open:
        target = (m_open.group(1) or m_open.group(2) or "").strip()
        if "://" in target or (re.match(r"^[\w.-]+\.[a-z]{2,}(?:/|$)", target, re.IGNORECASE)):
            host = _short_host(target)
            return _ticker_clip(f"Opening {host}…") if host else "Opening webpage…"
        return _ticker_clip(f"Opening {target}…") if target else "Opening app…"
    if re.match(r"(?i)^click\b", m_cmd):
        return "Clicking on screen…"
    m_type = re.match(r"""(?i)^type\s+['"](.*)['"]$""", m_cmd)
    if m_type:
        return _humanize_typed_text(m_type.group(1))
    if re.match(r"(?i)^type\b", m_cmd):
        return "Typing…"
    m_press = re.match(r"(?i)^press\s+(.+)$", m_cmd)
    if m_press:
        return _humanize_key_press(m_press.group(1))
    if re.match(r"(?i)^scroll\b", m_cmd):
        return "Scrolling…"
    if re.match(r"(?i)^wait\b", m_cmd):
        return "Waiting a moment…"

    # Demo learner capture lines.
    if raw.startswith("👁 #"):
        return "Learning your steps…"

    # Clean fallback: strip technical brackets, model tags, timings, and prefixes.
    clean = raw
    clean = re.sub(r"\[(?:step_\d+|s\d+)\]\s*", "", clean, flags=re.IGNORECASE)
    clean = re.sub(
        r"\[(?:browser_use|computer_use|terminal_use|uia|vision|instant|open|gemma)[^\]]*\]\s*",
        "",
        clean,
        flags=re.IGNORECASE,
    )
    clean = re.sub(r"\(\s*(?:ollama|gemini|sensenova|opencode):[^)]*\)", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\[\s*\d+(?:\.\d+)?\s*ms\s*\]", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\bNOCA\s*", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"(?i)^done\s+after\s+\d+\s+turn[s]?[^:]*:\s*", "", clean)
    clean = re.sub(r"^[→◆·▶•✓✕!👁\s]+", "", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return None
    return _ticker_clip(clean)


class FreefallPanel(QWidget):
    """Single floating dark-glass bar with expandable/collapsible sections and an executing dot state."""

    task_submitted = Signal(str)
    mic_toggled = Signal()
    pen_toggled = Signal(bool)
    pause_clicked = Signal()
    resume_clicked = Signal()
    stop_clicked = Signal()
    settings_clicked = Signal()
    hide_to_tray_clicked = Signal()
    model_changed = Signal(str)
    sections_changed = Signal(dict)  # {show_transcript, show_live_log, show_preview, panel_collapsed}

    _MODELS = (
        ("OpenCode Active", "opencode:active"),
        ("Hydrogen", "gemini:gemini-4-hydrogen"),
        ("Flash-Lite", "gemini:gemini-3.5-flash-lite"),
        ("Neon", "gemini:gemini-4-neon"),
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._accent = "#6366F1"
        self.setStyleSheet(build_qss(self._accent))
        self._drag_pos: QPoint | None = None
        self._collapsed = True
        self._panel_width = 700
        self._bar_height = 64
        self._dot_mode = False
        self._dot_peek = False
        self._dot_pulse_hi = False
        self._pre_dot_collapsed = True
        self._bar_right_x: int | None = None
        self._bar_top_y: int | None = None
        self._bar_x: int | None = None
        self._live_on = False
        self._pen_on = False
        self._state = "idle"

        self._outer_lay = QVBoxLayout(self)
        self._outer_lay.setContentsMargins(6, 6, 6, 6)

        self._card = QFrame()
        self._card.setObjectName("glassCard")
        self._card.setStyleSheet(
            "#glassCard { background-color: rgba(12, 14, 21, 240); "
            "border: 1px solid rgba(255, 255, 255, 0.12); border-radius: 16px; }"
        )

        self._vbox = QVBoxLayout(self._card)
        self._vbox.setContentsMargins(10, 8, 10, 8)
        self._vbox.setSpacing(8)

        # Executing HUD (top-center pulsing dot + semi-transparent live ticker while active)
        self._dot_wrap = QWidget()
        dot_lay = QVBoxLayout(self._dot_wrap)
        dot_lay.setContentsMargins(0, 0, 0, 0)
        dot_lay.setSpacing(5)
        self._dot_btn = QPushButton("")
        self._dot_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._dot_btn.setFixedSize(26, 26)
        self._dot_btn.setToolTip("Freefall is active — click to stop (Esc×2)")
        self._dot_btn.clicked.connect(self._on_dot_click)
        self._live_ticker = QLabel("Working…")
        self._live_ticker.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._live_ticker.setWordWrap(True)
        self._live_ticker.setMaximumWidth(400)
        self._live_ticker.setStyleSheet(
            "QLabel { background-color: rgba(12, 14, 21, 228); "
            "border: 1px solid rgba(255, 255, 255, 0.22); border-radius: 10px; "
            "padding: 4px 12px; font-size: 11px; color: #F4F5F8; }"
        )
        dot_lay.addWidget(self._dot_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        dot_lay.addWidget(self._live_ticker, 0, Qt.AlignmentFlag.AlignHCenter)
        self._live_ticker.hide()
        self._ticker_hide_timer = QTimer(self)
        self._ticker_hide_timer.setSingleShot(True)
        self._ticker_hide_timer.setInterval(2200)
        self._ticker_hide_timer.timeout.connect(self._hide_live_ticker)
        self._dot_wrap.hide()
        self._vbox.addWidget(self._dot_wrap, 0, Qt.AlignmentFlag.AlignHCenter)

        # Single top bar (always visible when idle/listening/paused)
        self._bar_widget = QWidget()
        bar = QHBoxLayout(self._bar_widget)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(6)

        self._status_dot = QLabel("")
        self._status_dot.setFixedSize(10, 10)
        self._status_dot.setStyleSheet("background: #6B7280; border-radius: 5px; border: none;")

        self._input = QLineEdit()
        self._input.setPlaceholderText("Ask or type a task…")
        self._input.setFixedHeight(32)
        self._input.setStyleSheet(
            "QLineEdit { padding: 2px 10px; min-height: 26px; font-size: 12.5px; }"
        )
        self._input.returnPressed.connect(self._submit_input)

        self._play_btn = QPushButton("")
        self._play_btn.setToolTip("Run task / Resume")
        self._play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._play_btn.setFixedSize(28, 28)
        self._play_btn.setIconSize(QSize(13, 13))
        self._play_btn.clicked.connect(self._on_play_click)

        self._live_btn = QPushButton("Live")
        self._live_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._live_btn.setFixedHeight(26)
        self._live_btn.setToolTip("Toggle live voice listening")
        self._live_btn.clicked.connect(self.mic_toggled.emit)

        self._pen_btn = QPushButton("Pen")
        self._pen_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pen_btn.setCheckable(True)
        self._pen_btn.setFixedHeight(26)
        self._pen_btn.setToolTip("Toggle on-screen pen drawing")
        self._pen_btn.clicked.connect(lambda checked=False: self.pen_toggled.emit(bool(checked)))

        self._model_idx = 0
        self._active_provider = self._MODELS[0][1]
        self._ollama_base_url = ""
        self._model_btn = QPushButton("qwen3.5:9b ▾")
        self._model_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._model_btn.setFixedHeight(26)
        self._model_btn.setMaximumWidth(145)
        self._model_btn.setToolTip("Switch planner / vision model (Ollama or Gemini)")
        self._model_btn.clicked.connect(self._show_model_menu)

        icon_btn_qss = (
            "QPushButton { background: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.10); "
            "border-radius: 8px; font-size: 12px; color: #C8CEDD; }"
            "QPushButton:hover { background: rgba(255, 255, 255, 0.13); color: #FFFFFF; }"
        )

        self._collapse_btn = QPushButton("▾")
        self._collapse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._collapse_btn.setFixedSize(26, 26)
        self._collapse_btn.setToolTip("Expand / collapse transcript, log, and preview")
        self._collapse_btn.setStyleSheet(icon_btn_qss)
        self._collapse_btn.clicked.connect(self.toggle_collapse)

        self._gear_btn = QPushButton("⚙")
        self._gear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gear_btn.setFixedSize(26, 26)
        self._gear_btn.setToolTip("Settings")
        self._gear_btn.setStyleSheet(icon_btn_qss)
        self._gear_btn.clicked.connect(self.settings_clicked.emit)

        self._close_btn = QPushButton("×")
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.setFixedSize(24, 26)
        self._close_btn.setToolTip("Hide bar (tray keeps running)")
        self._close_btn.setStyleSheet(icon_btn_qss)
        self._close_btn.clicked.connect(self.hide_to_tray_clicked.emit)

        bar.addWidget(self._status_dot)
        bar.addWidget(self._input, 1)
        bar.addWidget(self._play_btn)
        bar.addWidget(self._live_btn)
        bar.addWidget(self._pen_btn)
        bar.addWidget(self._model_btn)
        bar.addWidget(self._collapse_btn)
        bar.addWidget(self._gear_btn)
        bar.addWidget(self._close_btn)
        self._vbox.addWidget(self._bar_widget)

        # Collapsible body (expanded below the bar on demand)
        self._body = QWidget()
        body_lay = QVBoxLayout(self._body)
        body_lay.setContentsMargins(0, 2, 0, 2)
        body_lay.setSpacing(8)

        # Compact status + transport strip inside drawer
        meta_row = QHBoxLayout()
        meta_row.setSpacing(6)
        self._state_badge = QLabel("IDLE")
        self._state_badge.setStyleSheet(
            "background: rgba(255, 255, 255, 0.06); border: 1px solid rgba(255, 255, 255, 0.08); "
            "border-radius: 9px; padding: 2px 8px; font-size: 10px; font-weight: 700; color: #9BA3B8;"
        )
        self._tok_badge = QLabel("")
        self._tok_badge.setStyleSheet(
            "background: rgba(255, 255, 255, 0.04); border: 1px solid rgba(255, 255, 255, 0.08); "
            "border-radius: 8px; padding: 2px 6px; font-size: 9px; font-weight: 600; color: #8A93AA;"
        )
        self._tok_badge.hide()

        self._pause_btn = QPushButton("")
        self._pause_btn.setToolTip("Pause running task")
        self._pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pause_btn.setFixedSize(26, 26)
        self._pause_btn.setIconSize(QSize(12, 12))
        self._pause_btn.setEnabled(False)
        self._pause_btn.clicked.connect(self.pause_clicked.emit)

        self._stop_btn = QPushButton("")
        self._stop_btn.setToolTip("Stop everything (Esc×2)")
        self._stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stop_btn.setFixedSize(26, 26)
        self._stop_btn.setIconSize(QSize(12, 12))
        self._stop_btn.clicked.connect(self.stop_clicked.emit)

        meta_row.addWidget(self._state_badge)
        meta_row.addWidget(self._tok_badge)
        meta_row.addStretch(1)
        meta_row.addWidget(self._pause_btn)
        meta_row.addWidget(self._stop_btn)
        body_lay.addLayout(meta_row)
        self._style_transport("idle")

        # Section 1: Transcript & Plan
        tx_wrap = QWidget()
        tx_wrap_lay = QVBoxLayout(tx_wrap)
        tx_wrap_lay.setContentsMargins(0, 0, 0, 0)
        tx_wrap_lay.setSpacing(6)

        self._tx_box = QFrame()
        tx_lay = QVBoxLayout(self._tx_box)
        tx_lay.setContentsMargins(10, 8, 10, 8)
        self._tx_lbl = QLabel("Ready — press Ctrl+Alt+Space or type a command.")
        self._tx_lbl.setWordWrap(True)
        self._tx_lbl.setStyleSheet("font-size: 12px; color: #F4F5F8; border: none; background: transparent;")
        tx_lay.addWidget(self._tx_lbl)
        tx_wrap_lay.addWidget(self._tx_box)

        self._chk_container = QWidget()
        self._chk_lay = QVBoxLayout(self._chk_container)
        self._chk_lay.setContentsMargins(2, 0, 2, 0)
        self._chk_lay.setSpacing(4)
        self._chk_placeholder = QLabel("Checklist appears on multi-step tasks.")
        self._chk_placeholder.setStyleSheet("font-size: 11px; color: #727A92;")
        self._chk_lay.addWidget(self._chk_placeholder)
        tx_wrap_lay.addWidget(self._chk_container)

        self.sec_transcript = CollapsibleSection("Transcript + Plan", tx_wrap, expanded=True)
        body_lay.addWidget(self.sec_transcript)

        # Section 2: Live Log (independently hideable / collapsible)
        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setMaximumBlockCount(400)
        self._log.setFixedHeight(170)

        self.sec_log = CollapsibleSection("Live Log", self._log, expanded=True)
        clear_log_btn = QPushButton("Clear")
        clear_log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_log_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: #7C859B; font-size: 10px; padding: 1px 4px; }"
            "QPushButton:hover { color: #E2E6F2; }"
        )
        clear_log_btn.clicked.connect(self._log.clear)
        self.sec_log.add_header_widget(clear_log_btn)
        body_lay.addWidget(self.sec_log)

        # Section 3: Screen Preview
        self._thumb = QLabel("Waiting for screen capture…")
        self._thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._thumb.setFixedHeight(138)
        self._thumb.setStyleSheet(
            "background: rgba(255, 255, 255, 0.03); border: 1px solid rgba(255, 255, 255, 0.08); "
            "border-radius: 10px; font-size: 11px; color: #727A92;"
        )
        self.sec_preview = CollapsibleSection("Screen Preview", self._thumb, expanded=True)
        body_lay.addWidget(self.sec_preview)

        self._body.setVisible(not self._collapsed)
        self._vbox.addWidget(self._body)
        self._outer_lay.addWidget(self._card)

        for sec in (self.sec_transcript, self.sec_log, self.sec_preview):
            sec.height_changing.connect(self._refit_height)
            sec.toggled.connect(lambda _exp: self._emit_sections())

        self._dot_pulse_timer = QTimer(self)
        self._dot_pulse_timer.setInterval(650)
        self._dot_pulse_timer.timeout.connect(self._tick_dot_pulse)

        self._geom_anim = QPropertyAnimation(self, b"geometry", self)
        self._geom_anim.setDuration(170)
        self._geom_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(160)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade_hide_connected = False

        self.set_accent(self._accent)
        self.set_live(False)
        self.set_pen(False)
        self._refit_height()

    def set_accent(self, accent_hex: str) -> None:
        self._accent = accent_hex
        ac, hov = _accent_pair(accent_hex)
        self.setStyleSheet(build_qss(ac))
        self._model_btn.setStyleSheet(
            f"QPushButton {{ background: {_rgba(ac, 0.18)}; border: 1px solid {_rgba(ac, 0.38)}; "
            f"border-radius: 8px; padding: 0 9px; font-size: 11px; font-weight: 600; color: #E2E6FD; }}"
            f"QPushButton:hover {{ background: {_rgba(ac, 0.30)}; }}"
        )
        self._style_transport(self._state)
        self._tx_box.setStyleSheet(
            f"background: {_rgba(ac, 0.08)}; border: 1px solid {_rgba(ac, 0.24)}; border-radius: 10px;"
        )
        self.set_state("idle" if self._state_badge.text() == "IDLE" else self._state_badge.text().lower())

    def apply_section_prefs(self, settings: AppSettings) -> None:
        self.sec_transcript.set_expanded(settings.show_transcript, animate=False)
        self.sec_log.set_expanded(settings.show_live_log, animate=False)
        self.sec_preview.set_expanded(settings.show_preview, animate=False)
        if settings.panel_collapsed != self._collapsed:
            self._collapsed = settings.panel_collapsed
            if not self._dot_mode:
                self._body.setVisible(not self._collapsed)
                self._collapse_btn.setText("▾" if self._collapsed else "▴")
        self._refit_height()

    def _emit_sections(self) -> None:
        self.sections_changed.emit(
            {
                "show_transcript": self.sec_transcript.is_expanded,
                "show_live_log": self.sec_log.is_expanded,
                "show_preview": self.sec_preview.is_expanded,
                "panel_collapsed": self._collapsed,
            }
        )

    def _refit_height(self) -> None:
        if self._dot_mode:
            return
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)
        self.setFixedWidth(self._panel_width)
        if self._collapsed:
            self.setFixedHeight(self._bar_height)
            self.resize(self._panel_width, self._bar_height)
        else:
            target_h = max(160, self.sizeHint().height())
            self.setFixedHeight(target_h)
            self.resize(self._panel_width, target_h)

    def _style_dot_btn(self) -> None:
        ac, _ = _accent_pair(self._accent)
        if self._dot_pulse_hi:
            self._dot_btn.setStyleSheet(
                f"QPushButton {{ background: {ac}; border: 2px solid #FFFFFF; border-radius: 13px; }}"
            )
        else:
            self._dot_btn.setStyleSheet(
                f"QPushButton {{ background: {_rgba(ac, 0.78)}; border: 2px solid {_rgba(ac, 0.38)}; border-radius: 13px; }}"
            )

    def _hide_live_ticker(self) -> None:
        self._live_ticker.hide()
        if self._dot_mode:
            self._fit_dot_hud()

    def _fit_dot_hud(self) -> None:
        if not self._dot_mode:
            return
        self._dot_wrap.adjustSize()
        if self._live_ticker.isVisible():
            hud_w = max(220, min(430, self._live_ticker.sizeHint().width() + 28))
            hud_h = max(62, self._dot_wrap.sizeHint().height() + 6)
        else:
            hud_w, hud_h = 38, 38
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)
        self.setFixedSize(hud_w, hud_h)
        primary = self.screen() or QGuiApplication.primaryScreen()
        if primary is not None:
            geo = primary.availableGeometry()
            cx = geo.x() + (geo.width() - hud_w) // 2
            ty = geo.y() + 56
            self.move(cx, ty)

    def _tick_dot_pulse(self) -> None:
        self._dot_pulse_hi = not self._dot_pulse_hi
        self._style_dot_btn()

    def _on_dot_click(self) -> None:
        self.stop_clicked.emit()

    def _enter_dot_mode(self) -> None:
        if self._dot_mode:
            return
        self._geom_anim.stop()
        self._bar_x = self.x()
        self._bar_right_x = self.x() + self.width()
        self._bar_top_y = self.y()
        self._pre_dot_collapsed = self._collapsed
        self._dot_mode = True
        self._bar_widget.hide()
        self._body.hide()
        self._dot_wrap.show()
        self._outer_lay.setContentsMargins(0, 0, 0, 0)
        self._vbox.setContentsMargins(0, 0, 0, 0)
        self._card.setStyleSheet("#glassCard { background: transparent; border: none; }")
        self._style_dot_btn()
        self._fit_dot_hud()
        self.update()
        self._dot_pulse_timer.start()

    def _exit_dot_mode(self, restore_collapsed: bool | None = None) -> None:
        if not self._dot_mode:
            return
        self._geom_anim.stop()
        self._dot_pulse_timer.stop()
        self._ticker_hide_timer.stop()
        self._dot_mode = False
        self._live_ticker.hide()
        self._dot_wrap.hide()
        self._outer_lay.setContentsMargins(6, 6, 6, 6)
        self._vbox.setContentsMargins(10, 8, 10, 8)
        self._card.setStyleSheet(
            "#glassCard { background-color: rgba(12, 14, 21, 240); "
            "border: 1px solid rgba(255, 255, 255, 0.12); border-radius: 16px; }"
        )
        self._bar_widget.show()
        if restore_collapsed is not None:
            self._collapsed = bool(restore_collapsed)
        self._body.setVisible(not self._collapsed)
        self._collapse_btn.setText("▾" if self._collapsed else "▴")
        self._refit_height()
        if self._bar_x is not None and self._bar_top_y is not None:
            target_x = int(self._bar_x)
            target_y = int(self._bar_top_y)
            primary = self.screen() or QGuiApplication.primaryScreen()
            if primary is not None:
                geo = primary.availableGeometry()
                target_x = max(geo.x() + 8, min(target_x, geo.x() + geo.width() - self.width() - 8))
                target_y = max(geo.y() + 8, min(target_y, geo.y() + geo.height() - self.height() - 8))
            self.move(target_x, target_y)
        self.update()

    def set_live(self, on: bool) -> None:
        self._live_on = bool(on)
        ac, _ = _accent_pair(self._accent)
        if self._live_on:
            self._live_btn.setStyleSheet(
                f"QPushButton {{ background: {_rgba(ac, 0.28)}; border: 1px solid {_rgba(ac, 0.65)}; "
                f"border-radius: 8px; padding: 0 9px; font-size: 11px; font-weight: 600; color: #FFFFFF; }}"
                f"QPushButton:hover {{ background: {_rgba(ac, 0.40)}; }}"
            )
            if not self._dot_mode:
                self._enter_dot_mode()
        else:
            self._live_btn.setStyleSheet(
                "QPushButton { background: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.10); "
                "border-radius: 8px; padding: 0 9px; font-size: 11px; font-weight: 500; color: #C8CEDD; }"
                "QPushButton:hover { background: rgba(255, 255, 255, 0.12); color: #FFFFFF; }"
            )
            if self._dot_mode and self._state not in ("thinking", "acting"):
                self._exit_dot_mode(restore_collapsed=self._pre_dot_collapsed)

    def set_pen(self, on: bool) -> None:
        self._pen_on = bool(on)
        self._pen_btn.setChecked(self._pen_on)
        ac, _ = _accent_pair(self._accent)
        if self._pen_on:
            self._pen_btn.setStyleSheet(
                f"QPushButton {{ background: {_rgba(ac, 0.28)}; border: 1px solid {_rgba(ac, 0.65)}; "
                f"border-radius: 8px; padding: 0 9px; font-size: 11px; font-weight: 600; color: #FFFFFF; }}"
                f"QPushButton:hover {{ background: {_rgba(ac, 0.40)}; }}"
            )
        else:
            self._pen_btn.setStyleSheet(
                "QPushButton { background: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.10); "
                "border-radius: 8px; padding: 0 9px; font-size: 11px; font-weight: 500; color: #C8CEDD; }"
                "QPushButton:hover { background: rgba(255, 255, 255, 0.12); color: #FFFFFF; }"
            )

    def fade_show(self) -> None:
        self._fade.stop()
        if self._fade_hide_connected:
            try:
                self._fade.finished.disconnect(self.hide)
            except Exception:
                pass
            self._fade_hide_connected = False
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.start()

    def fade_hide(self) -> None:
        if not self.isVisible():
            return
        self._fade.stop()
        if not self._fade_hide_connected:
            self._fade.finished.connect(self.hide)
            self._fade_hide_connected = True
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(0.0)
        self._fade.start()

    def set_ollama_base_url(self, url: str) -> None:
        self._ollama_base_url = (url or "").strip()

    @staticmethod
    def _format_model_label(provider: str, *, compact: bool = False) -> str:
        clean = (provider or "").strip()
        for label, spec in FreefallPanel._MODELS:
            if spec == clean:
                return label
        low = clean.lower()
        if low.startswith("ollama:"):
            raw = clean.split(":", 1)[1].strip()
            base = raw.rsplit("/", 1)[-1]
            return base if compact else f"{base} (Local)"
        short = clean.split(":", 1)[-1].removeprefix("gemini-")[:14]
        return short or "Custom"

    def _select_model(self, provider: str) -> None:
        self.set_model(provider)
        self.model_changed.emit(provider)

    def _show_model_menu(self) -> None:
        menu = QMenu(self)
        ac, _ = _accent_pair(self._accent)
        menu.setStyleSheet(
            f"QMenu {{ background: #11141D; border: 1px solid rgba(255,255,255,0.12); padding: 5px; border-radius: 10px; }}"
            f"QMenu::item {{ padding: 6px 14px; color: #F4F5F8; border-radius: 6px; font-size: 11.5px; }}"
            f"QMenu::item:selected {{ background: {ac}; }}"
            f"QMenu::separator {{ height: 1px; background: rgba(255,255,255,0.08); margin: 4px 8px; }}"
        )
        for label, spec in self._MODELS:
            act = QAction(label, menu)
            act.setCheckable(True)
            act.setChecked(spec == self._active_provider)
            act.triggered.connect(lambda _checked=False, sp=spec: self._select_model(sp))
            menu.addAction(act)
        local_models = list_ollama_models(self._ollama_base_url or None)
        if local_models:
            menu.addSeparator()
            for name in local_models:
                spec = f"ollama:{name}"
                act = QAction(self._format_model_label(spec), menu)
                act.setCheckable(True)
                act.setChecked(spec == self._active_provider)
                act.setToolTip(spec)
                act.triggered.connect(lambda _checked=False, sp=spec: self._select_model(sp))
                menu.addAction(act)
        pos = self._model_btn.mapToGlobal(QPoint(0, self._model_btn.height() + 4))
        if sys.platform == "darwin":
            _activate_macos_app()
            self.raise_()
            menu.aboutToShow.connect(lambda m=menu: QTimer.singleShot(0, lambda: _apply_macos_popup_level(m)))
        menu.exec(pos)

    def set_model(self, provider: str) -> None:
        self._active_provider = (provider or "").strip() or self._MODELS[0][1]
        for idx, (_label, spec) in enumerate(self._MODELS):
            if spec == self._active_provider:
                self._model_idx = idx
                break
        self._model_btn.setText(f"{self._format_model_label(self._active_provider, compact=True)} ▾")

    def _on_play_click(self) -> None:
        if self._state == "paused":
            self.resume_clicked.emit()
        else:
            self._submit_input()

    def _style_transport(self, state: str) -> None:
        active_run = state in ("thinking", "acting")
        paused = state == "paused"
        self._play_btn.setToolTip("Resume paused task" if paused else "Run task")

        # Minimalist green Play
        play_col = "#4ADE80" if paused else "#22C55E"
        self._play_btn.setIcon(_make_transport_icon("play", play_col))
        if paused:
            self._play_btn.setStyleSheet(
                "QPushButton { background: rgba(34, 197, 94, 0.16); border: 1px solid rgba(74, 222, 128, 0.55); border-radius: 8px; padding: 0; }"
                "QPushButton:hover { background: rgba(34, 197, 94, 0.28); border-color: #4ADE80; }"
            )
        else:
            self._play_btn.setStyleSheet(
                "QPushButton { background: rgba(255, 255, 255, 0.04); border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 8px; padding: 0; }"
                "QPushButton:hover { background: rgba(34, 197, 94, 0.18); border-color: rgba(34, 197, 94, 0.45); }"
            )

        # Minimalist yellow Pause
        self._pause_btn.setEnabled(active_run)
        self._pause_btn.setIcon(_make_transport_icon("pause", "#EAB308" if active_run else "#6B7280"))
        if active_run:
            self._pause_btn.setStyleSheet(
                "QPushButton { background: rgba(234, 179, 8, 0.14); border: 1px solid rgba(234, 179, 8, 0.48); border-radius: 8px; padding: 0; }"
                "QPushButton:hover { background: rgba(234, 179, 8, 0.28); border-color: #FACC15; }"
            )
        else:
            self._pause_btn.setStyleSheet(
                "QPushButton { background: rgba(255, 255, 255, 0.03); border: 1px solid rgba(255, 255, 255, 0.07); border-radius: 8px; padding: 0; }"
            )

        # Minimalist red Stop
        hot_stop = active_run or paused or state == "listening"
        self._stop_btn.setIcon(_make_transport_icon("stop", "#F87171" if hot_stop else "#EF4444"))
        if hot_stop:
            self._stop_btn.setStyleSheet(
                "QPushButton { background: rgba(239, 68, 68, 0.16); border: 1px solid rgba(248, 113, 113, 0.52); border-radius: 8px; padding: 0; }"
                "QPushButton:hover { background: rgba(239, 68, 68, 0.30); border-color: #F87171; }"
            )
        else:
            self._stop_btn.setStyleSheet(
                "QPushButton { background: rgba(255, 255, 255, 0.04); border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 8px; padding: 0; }"
                "QPushButton:hover { background: rgba(239, 68, 68, 0.18); border-color: rgba(239, 68, 68, 0.45); }"
            )

    def _submit_input(self) -> None:
        text = self._input.text().strip()
        if text:
            self._input.clear()
            self.task_submitted.emit(text)

    def set_state(self, state: str) -> None:
        self._state = state
        ac, _ = _accent_pair(self._accent)
        styles = {
            "idle": ("rgba(255, 255, 255, 0.06)", "rgba(255, 255, 255, 0.10)", "#9BA3B8", "IDLE", "#6B7280"),
            "listening": (_rgba(ac, 0.24), _rgba(ac, 0.42), "#E0E7FF", "LIVE", "#22C55E"),
            "thinking": (_rgba(ac, 0.16), _rgba(ac, 0.34), "#C7D2FE", "THINKING", ac),
            "acting": (_rgba(ac, 0.28), _rgba(ac, 0.50), "#FFFFFF", "ACTING", ac),
            "paused": ("rgba(245, 158, 11, 0.22)", "rgba(245, 158, 11, 0.52)", "#FCD34D", "PAUSED", "#F59E0B"),
        }
        bg, brd, fg, label, dot_col = styles.get(state, styles["idle"])
        self._status_dot.setStyleSheet(f"background: {dot_col}; border-radius: 5px; border: none;")
        self._state_badge.setText(label)
        self._state_badge.setStyleSheet(
            f"background: {bg}; border: 1px solid {brd}; "
            f"border-radius: 9px; padding: 2px 8px; font-size: 10px; font-weight: 700; color: {fg};"
        )
        self._style_transport(state)
        if self._live_on or state in ("listening", "thinking", "acting"):
            if not self._dot_mode:
                self._enter_dot_mode()
        else:
            self._dot_peek = False
            if self._dot_mode:
                self._exit_dot_mode(restore_collapsed=self._pre_dot_collapsed)

    def set_token_usage(self, usage: dict) -> None:
        total = int(usage.get("total") or 0)
        if total <= 0:
            self._tok_badge.hide()
            return
        txt = f"{total / 1000:.1f}k tok" if total >= 1000 else f"{total} tok"
        self._tok_badge.setText(txt)
        cost = float(usage.get("cost") or 0.0)
        self._tok_badge.setToolTip(
            f"Live session: {total:,} tokens (~${cost:.4f})\n"
            f"In: text {int(usage.get('in_text', 0)):,} · audio {int(usage.get('in_audio', 0)):,} · image {int(usage.get('in_image', 0)):,}\n"
            f"Out: text {int(usage.get('out_text', 0)):,} · audio {int(usage.get('out_audio', 0)):,}"
        )
        self._tok_badge.show()

    def set_transcript(self, text: str) -> None:
        self._tx_lbl.setText(text)
        self._refit_height()

    def set_checklist(self, items: list[dict]) -> None:
        while self._chk_lay.count():
            item = self._chk_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        if not items:
            lbl = QLabel("Checklist appears on multi-step tasks.")
            lbl.setStyleSheet("font-size: 11px; color: #727A92;")
            self._chk_lay.addWidget(lbl)
            self._refit_height()
            return
        for it in items:
            done = bool(it.get("done", False))
            step = str(it.get("step", ""))
            mark = "✓" if done else "○"
            color = "#A5B4FC" if done else "#C8CEDD"
            lbl = QLabel(f"{mark}  {step}")
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"font-size: 11px; color: {color};")
            self._chk_lay.addWidget(lbl)
        self._refit_height()

    def append_log(self, kind: str, msg: str) -> None:
        prefix = {
            "task": "▶",
            "plan": "•",
            "turn": "◆",
            "cmd": "→",
            "timing": " ",
            "meta": "·",
            "done": "✓",
            "warn": "!",
            "error": "✕",
        }.get(kind, "·")
        line = f"{prefix} {msg}"
        self._log.appendPlainText(line)
        clean = (msg or "").replace("\n", " ").strip()
        if clean:
            friendly = _humanize_ticker(kind, msg)
            if friendly:
                self._live_ticker.setText(friendly)
                if self._dot_mode:
                    self._live_ticker.show()
                    self._fit_dot_hud()
                    self._ticker_hide_timer.start()

    def set_screenshot(self, jpeg_bytes: bytes) -> None:
        pix = QPixmap()
        if pix.loadFromData(jpeg_bytes, "JPEG"):
            scaled = pix.scaled(
                max(200, self._thumb.width() - 6),
                max(100, self._thumb.height() - 6),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._thumb.setPixmap(scaled)

    def toggle_collapse(self) -> None:
        self.set_collapsed(not self._collapsed)

    def set_collapsed(self, collapsed: bool) -> None:
        if self._dot_mode:
            self._pre_dot_collapsed = bool(collapsed)
            return
        self._collapsed = bool(collapsed)
        self._body.setVisible(not self._collapsed)
        self._collapse_btn.setText("▾" if self._collapsed else "▴")
        cur = self.geometry()
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)
        self.setFixedWidth(self._panel_width)
        if self._collapsed:
            target_h = self._bar_height
            self.setFixedHeight(target_h)
        else:
            target_h = max(160, self.sizeHint().height())
            self.setFixedHeight(target_h)
        self._geom_anim.stop()
        self._geom_anim.setStartValue(cur)
        self._geom_anim.setEndValue(QRect(cur.x(), cur.y(), self._panel_width, target_h))
        self._geom_anim.start()
        self._emit_sections()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _apply_macos_floating(self)

    def move_to_corner(self, corner: str, pill_height: int = 0) -> None:
        _move_widget_to_corner(self, corner, offset_y=pill_height)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, _event) -> None:
        self._drag_pos = None

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.stop_clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)


LiveLogPanel = FreefallPanel


class ActionPromptCard(QWidget):
    """Interactive dark-glass card where Freefall asks the user a question or confirmation on screen."""

    answered = Signal(str)
    dismissed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._accent = "#6366F1"
        self.setStyleSheet(build_qss(self._accent))
        self._drag_pos: QPoint | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        self._card = QFrame()
        self._card.setObjectName("askCard")

        lay = QVBoxLayout(self._card)
        lay.setContentsMargins(14, 11, 14, 12)
        lay.setSpacing(9)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self._dot = QLabel("●")
        self._badge = QLabel("FREEFALL ASKS")
        self._badge.setStyleSheet(
            "font-size: 9px; font-weight: 700; letter-spacing: 0.8px; color: #A5B4FC; border: none; background: transparent;"
        )
        close_btn = QPushButton("✕")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setFixedSize(20, 20)
        close_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: #8A93AA; font-size: 11px; border-radius: 6px; }"
            "QPushButton:hover { background: rgba(255,255,255,0.08); color: #F4F5F8; }"
        )
        close_btn.clicked.connect(self._on_dismiss)
        hdr.addWidget(self._dot)
        hdr.addWidget(self._badge)
        hdr.addStretch(1)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        self._question = QLabel("")
        self._question.setWordWrap(True)
        self._question.setStyleSheet(
            "font-size: 15px; font-weight: 600; color: #F4F5F8; border: none; background: transparent;"
        )
        lay.addWidget(self._question)

        self._btn_row = QHBoxLayout()
        self._btn_row.setSpacing(7)
        lay.addLayout(self._btn_row)

        self._reply = QLineEdit()
        self._reply.setPlaceholderText("Or type / speak your reply…")
        self._reply.returnPressed.connect(self._on_reply_entered)
        lay.addWidget(self._reply)

        outer.addWidget(self._card)
        self.setFixedWidth(420)
        self.set_accent(self._accent)

    def set_accent(self, accent_hex: str) -> None:
        self._accent = accent_hex
        ac, _ = _accent_pair(accent_hex)
        self.setStyleSheet(build_qss(ac))
        self._card.setStyleSheet(
            f"#askCard {{ background-color: rgba(12, 14, 21, 244); "
            f"border: 1px solid {_rgba(ac, 0.55)}; border-radius: 14px; }}"
        )
        self._dot.setStyleSheet(f"color: {ac}; font-size: 9px; border: none; background: transparent;")

    def show_prompt(
        self,
        question: str,
        options: list[str] | None = None,
        gx: float | None = None,
        gy: float | None = None,
    ) -> None:
        self._question.setText(question)
        self._reply.clear()

        while self._btn_row.count():
            item = self._btn_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        opts = [str(o).strip() for o in (options or []) if str(o).strip()] or ["Yes", "No"]
        ac, hov = _accent_pair(self._accent)

        for idx, opt in enumerate(opts[:4]):
            btn = QPushButton(opt)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(28)
            if idx == 0:
                btn.setStyleSheet(
                    f"QPushButton {{ background: {ac}; border: none; border-radius: 8px; padding: 0 12px; color: #FFFFFF; font-size: 11px; font-weight: 600; }}"
                    f"QPushButton:hover {{ background: {hov}; }}"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton { background: rgba(255,255,255,0.07); border: 1px solid rgba(255,255,255,0.12); border-radius: 8px; padding: 0 12px; color: #E2E5EF; font-size: 11px; font-weight: 500; }"
                    "QPushButton:hover { background: rgba(255,255,255,0.14); }"
                )
            btn.clicked.connect(lambda _checked=False, ans=opt: self._pick(ans))
            self._btn_row.addWidget(btn)
        self._btn_row.addStretch(1)

        self.adjustSize()
        self._place(gx, gy)
        self.show()
        self.raise_()

    def _place(self, gx: float | None, gy: float | None) -> None:
        from PySide6.QtGui import QGuiApplication

        screens = QGuiApplication.screens()
        target_scr = QGuiApplication.primaryScreen() or (screens[0] if screens else None)
        if gx is not None and gy is not None:
            for scr in screens:
                if scr.geometry().contains(int(gx), int(gy)):
                    target_scr = scr
                    break
        if target_scr is None:
            return
        geo = target_scr.availableGeometry()
        w, h = self.width(), self.sizeHint().height()
        if gx is not None and gy is not None:
            px = int(gx) + 28
            if px + w > geo.x() + geo.width() - 12:
                px = int(gx) - w - 28
            py = int(gy) - 24
        else:
            px = geo.x() + (geo.width() - w) // 2
            py = geo.y() + 68
        px = max(geo.x() + 12, min(px, geo.x() + geo.width() - w - 12))
        py = max(geo.y() + 12, min(py, geo.y() + geo.height() - h - 12))
        self.move(px, py)

    def _pick(self, answer: str) -> None:
        self.hide()
        self.answered.emit(answer)

    def _on_reply_entered(self) -> None:
        txt = self._reply.text().strip()
        if txt:
            self._pick(txt)

    def _on_dismiss(self) -> None:
        self.hide()
        self.dismissed.emit()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, _event) -> None:
        self._drag_pos = None

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _apply_macos_floating(self)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._on_dismiss()
            event.accept()
            return
        super().keyPressEvent(event)


def _strip_callout_md(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", (text or "").strip())


def _format_callout_html(text: str) -> str:
    lines: list[str] = []
    for raw in (text or "").strip().splitlines():
        esc = html.escape(raw)
        esc = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", esc)
        if re.match(r"^\s*[-*]\s+", raw):
            esc = re.sub(r"^\s*[-*]\s+", "&bull;&nbsp;", esc)
        lines.append(esc)
    return "<br/>".join(lines)


class ScreenCalloutCard(QWidget):
    """Sleek dark-glass HUD card for Freefall answers, spoken replies, and follow-up questions."""

    replied = Signal(str)
    dismissed = Signal()

    _BADGE_MAP = {
        "answer": "ANSWER",
        "speech": "FREEFALL",
        "question": "ASKING",
        "working": "WORKING",
    }

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._accent = "#6366F1"
        self._pinned = False
        self._sticky = True
        self._hovered = False
        self._full_text = ""
        self._plain_text = ""
        self._typed_chars = 0
        self._drag_pos: QPoint | None = None

        self.setStyleSheet(build_qss(self._accent))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 12, 18, 22)

        self._card = QFrame()
        self._card.setObjectName("calloutCard")
        shadow = QGraphicsDropShadowEffect(self._card)
        shadow.setBlurRadius(28)
        shadow.setXOffset(0)
        shadow.setYOffset(10)
        shadow.setColor(QColor(0, 0, 0, 150))
        self._card.setGraphicsEffect(shadow)

        lay = QVBoxLayout(self._card)
        lay.setContentsMargins(18, 13, 16, 14)
        lay.setSpacing(9)

        hdr = QHBoxLayout()
        hdr.setSpacing(7)
        self._dot = QLabel("●")
        self._badge = QLabel("FREEFALL")

        self._pin_btn = QPushButton("")
        self._pin_btn.setCheckable(True)
        self._pin_btn.setToolTip("Pin on screen")
        self._pin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pin_btn.setFixedSize(22, 22)
        self._pin_btn.setIconSize(QSize(13, 13))
        self._pin_btn.toggled.connect(self._on_pin_toggled)

        self._close_btn = QPushButton("")
        self._close_btn.setToolTip("Dismiss (Esc)")
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.setFixedSize(22, 22)
        self._close_btn.setIconSize(QSize(13, 13))
        self._close_btn.setIcon(_make_callout_icon("close", "#94A3B8"))
        self._close_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 6px; padding: 0; }"
            "QPushButton:hover { background: rgba(255,255,255,0.09); }"
        )
        self._close_btn.clicked.connect(self.dismiss_callout)

        hdr.addWidget(self._dot)
        hdr.addWidget(self._badge)
        hdr.addStretch(1)
        hdr.addWidget(self._pin_btn)
        hdr.addWidget(self._close_btn)
        lay.addLayout(hdr)

        self._body = QLabel("")
        self._body.setWordWrap(True)
        self._body.setTextFormat(Qt.TextFormat.RichText)
        self._body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._body.setStyleSheet(
            "font-size: 14.5px; font-weight: 500; color: #F1F5F9; border: none; background: transparent;"
        )
        lay.addWidget(self._body)

        self._footer = QWidget()
        self._footer.setStyleSheet("background: transparent; border: none;")
        flay = QVBoxLayout(self._footer)
        flay.setContentsMargins(0, 4, 0, 0)
        flay.setSpacing(7)

        self._btn_row = QHBoxLayout()
        self._btn_row.setSpacing(6)
        flay.addLayout(self._btn_row)

        self._reply = QLineEdit()
        self._reply.setPlaceholderText("Reply or follow up…")
        self._reply.setFixedHeight(30)
        self._reply.setStyleSheet(
            "QLineEdit { background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.09); "
            "border-radius: 8px; padding: 0 10px; font-size: 12px; color: #F1F5F9; }"
            "QLineEdit:focus { border-color: rgba(255,255,255,0.24); background: rgba(255,255,255,0.06); }"
        )
        self._reply.returnPressed.connect(self._on_reply_entered)
        flay.addWidget(self._reply)
        lay.addWidget(self._footer)

        outer.addWidget(self._card)
        self.setFixedWidth(476)

        self._type_timer = QTimer(self)
        self._type_timer.setInterval(16)
        self._type_timer.timeout.connect(self._on_type_tick)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._on_auto_hide)

        self._fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade_anim.setDuration(160)
        self._fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        self.set_accent(self._accent)
        self._update_pin_style()

    @property
    def is_pinned(self) -> bool:
        return self._pinned

    def set_accent(self, accent_hex: str) -> None:
        self._accent = accent_hex
        ac, _ = _accent_pair(accent_hex)
        self.setStyleSheet(build_qss(ac))
        self._card.setStyleSheet(
            "#calloutCard { background-color: rgba(14, 17, 25, 246); "
            "border: 1px solid rgba(255, 255, 255, 0.12); border-radius: 15px; }"
        )
        self._dot.setStyleSheet(f"color: {ac}; font-size: 8px; border: none; background: transparent;")
        self._badge.setStyleSheet(
            "font-size: 9.5px; font-weight: 700; letter-spacing: 1.0px; color: #94A3B8; border: none; background: transparent;"
        )
        self._update_pin_style()

    def _update_pin_style(self) -> None:
        ac, _ = _accent_pair(self._accent)
        if self._pinned:
            self._pin_btn.setIcon(_make_callout_icon("pin", ac))
            self._pin_btn.setStyleSheet(
                f"QPushButton {{ background: {_rgba(ac, 0.20)}; border: 1px solid {_rgba(ac, 0.45)}; border-radius: 6px; padding: 0; }}"
            )
        else:
            self._pin_btn.setIcon(_make_callout_icon("pin", "#7C859B"))
            self._pin_btn.setStyleSheet(
                "QPushButton { background: transparent; border: none; border-radius: 6px; padding: 0; }"
                "QPushButton:hover { background: rgba(255,255,255,0.09); }"
            )

    def _on_pin_toggled(self, checked: bool) -> None:
        self._pinned = bool(checked)
        self._update_pin_style()
        if self._pinned:
            self._hide_timer.stop()
        elif not self._sticky and not self._hovered and self.isVisible():
            self._hide_timer.start(self._auto_hide_ms())

    def _auto_hide_ms(self) -> int:
        return max(2500, min(5500, len(self._plain_text) * 40))

    def finish_typing(self) -> None:
        self._type_timer.stop()
        self._typed_chars = len(self._plain_text)
        self._body.setText(_format_callout_html(self._full_text))

    def _on_type_tick(self) -> None:
        if self._typed_chars >= len(self._plain_text):
            self.finish_typing()
            return
        step = max(4, len(self._plain_text) // 32)
        self._typed_chars = min(len(self._plain_text), self._typed_chars + step)
        if self._typed_chars >= len(self._plain_text):
            self.finish_typing()
        else:
            partial = html.escape(self._plain_text[: self._typed_chars]).replace("\n", "<br/>")
            self._body.setText(partial)

    def show_callout(
        self,
        text: str,
        *,
        kind: str = "answer",
        options: list[str] | None = None,
        sticky: bool | None = None,
        target_xy: tuple[float, float] | None = None,
        anchor_near_window: bool = True,
        animate: bool = True,
    ) -> tuple[int, int, tuple[float, float] | None]:
        clean = (text or "").strip()
        clean = re.sub(
            r"^(?:done|stopped|stuck|max_turns|timeout)\s+after\s+\d+\s+turn\(s\),\s*\d+\s+command\(s\):\s*",
            "",
            clean,
            flags=re.I,
        ).strip()
        if not clean:
            return self.x(), self.y(), None

        self._type_timer.stop()
        self._hide_timer.stop()
        self._full_text = clean
        self._plain_text = _strip_callout_md(clean)
        self._badge.setText(self._BADGE_MAP.get(kind, "FREEFALL"))

        is_sticky = bool(sticky if sticky is not None else (kind in ("answer", "question") or clean.endswith("?")))
        self._sticky = is_sticky

        while self._btn_row.count():
            item = self._btn_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        show_footer = bool(is_sticky or options)
        self._footer.setVisible(show_footer)
        self._reply.clear()

        opts = [str(o).strip() for o in (options or []) if str(o).strip()]
        if not opts and is_sticky:
            opts = ["Yes", "No"] if (kind == "question" or clean.endswith("?")) else ["Dismiss"]

        ac, _hov = _accent_pair(self._accent)
        for idx, opt in enumerate(opts[:4]):
            btn = QPushButton(opt)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(26)
            if idx == 0 and len(opts) > 1:
                btn.setStyleSheet(
                    f"QPushButton {{ background: {_rgba(ac, 0.22)}; border: 1px solid {_rgba(ac, 0.50)}; border-radius: 7px; padding: 0 12px; color: #F8FAFC; font-size: 11.5px; font-weight: 600; }}"
                    f"QPushButton:hover {{ background: {_rgba(ac, 0.36)}; }}"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton { background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.12); border-radius: 7px; padding: 0 12px; color: #CBD5E1; font-size: 11.5px; font-weight: 500; }"
                    "QPushButton:hover { background: rgba(255,255,255,0.12); color: #F8FAFC; }"
                )
            if opt.lower() in {"got it", "dismiss", "close", "ok"}:
                btn.clicked.connect(self.dismiss_callout)
            else:
                btn.clicked.connect(lambda _checked=False, ans=opt: self._pick(ans))
            self._btn_row.addWidget(btn)
        if opts:
            self._btn_row.addStretch(1)

        self._body.setMinimumHeight(0)
        self._body.setText(_format_callout_html(self._full_text))
        self.adjustSize()
        self._body.setMinimumHeight(self._body.sizeHint().height())
        self.adjustSize()
        card_w = max(self.width(), self.sizeHint().width())
        card_h = max(100, self.sizeHint().height(), self.height())

        if anchor_near_window:
            _, _, wrect, fdisp = foreground_window_rect()
            px, py, ptr = choose_callout_anchor(card_w, card_h, target_xy=target_xy, window_rect=wrect, display=fdisp)
        else:
            px, py, ptr = choose_callout_anchor(card_w, card_h, target_xy=target_xy, window_rect=None, display=None)

        self.move(px, py)
        if animate and len(self._plain_text) > 12:
            self._typed_chars = 0
            self._body.setText("")
            self._type_timer.start()
        else:
            self.finish_typing()

        self._fade_anim.stop()
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self._fade_anim.setStartValue(0.0)
        self._fade_anim.setEndValue(1.0)
        self._fade_anim.start()
        if not self._sticky and not self._pinned and not self._hovered:
            self._hide_timer.start(self._auto_hide_ms())
        return px, py, ptr

    def _pick(self, answer: str) -> None:
        self._clear_and_hide()
        self.replied.emit(answer)

    def _on_reply_entered(self) -> None:
        txt = self._reply.text().strip()
        if txt:
            self._pick(txt)

    def _on_auto_hide(self) -> None:
        if not self._pinned and not self._sticky and not self._hovered:
            self.dismiss_callout()

    def _clear_and_hide(self) -> None:
        self._type_timer.stop()
        self._hide_timer.stop()
        if self._pinned:
            self._pin_btn.setChecked(False)
        self._pinned = False
        self.hide()

    def dismiss_callout(self) -> None:
        self._clear_and_hide()
        self.dismissed.emit()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self._hide_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        if not self._pinned and not self._sticky and self.isVisible():
            self._hide_timer.start(self._auto_hide_ms())
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if self._type_timer.isActive():
                self.finish_typing()
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, _event) -> None:
        self._drag_pos = None

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.dismiss_callout()
            event.accept()
            return
        super().keyPressEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _apply_macos_floating(self)


class CaptionToast(QWidget):
    """Floating dark-glass caption pill for Freefall say/speech messages on screen."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)
        self._frame = QFrame()
        lay = QHBoxLayout(self._frame)
        lay.setContentsMargins(12, 8, 12, 8)
        self._lbl = QLabel("")
        self._lbl.setWordWrap(True)
        self._lbl.setMaximumWidth(360)
        self._lbl.setStyleSheet("border: none; background: transparent; color: #F4F5F8; font-size: 12px;")
        lay.addWidget(self._lbl)
        outer.addWidget(self._frame)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)
        self.set_accent("#6366F1")

    def set_accent(self, accent_hex: str) -> None:
        ac, _ = _accent_pair(accent_hex)
        self._frame.setStyleSheet(
            f"QFrame {{ background-color: rgba(12, 14, 21, 240); border: 1px solid {_rgba(ac, 0.40)}; border-radius: 12px; }}"
        )

    def show_message(self, text: str, anchor_x: int | None = None, anchor_y: int | None = None) -> None:
        from PySide6.QtGui import QGuiApplication

        clean = text.strip()
        if not clean:
            return
        self._lbl.setText(clean)
        self.adjustSize()
        screens = QGuiApplication.screens()
        primary = QGuiApplication.primaryScreen() or (screens[0] if screens else None)
        if primary is not None:
            geo = primary.availableGeometry()
            w = self.sizeHint().width()
            x = anchor_x if anchor_x is not None else geo.x() + (geo.width() - w) // 2
            y = anchor_y if anchor_y is not None else geo.y() + 66
            x = max(geo.x() + 12, min(x, geo.x() + geo.width() - w - 12))
            self.move(x, y)
        self.show()
        self.raise_()
        ms = 4000 if clean.endswith("?") else 2500
        self._hide_timer.start(ms)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _apply_macos_floating(self)


class SettingsDialog(QDialog):
    """Full macOS-Freefall-parity Settings modal with sidebar navigation."""

    def __init__(self, settings: AppSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Freefall Settings")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint)
        self._settings = settings
        ac, hov = _accent_pair(settings.accent_color)

        self.setStyleSheet(
            build_qss(ac)
            + f"""
            QDialog {{
                background-color: #0D1017;
                border: 1px solid rgba(255, 255, 255, 0.12);
            }}
            QListWidget {{
                background-color: rgba(255, 255, 255, 0.025);
                border: 1px solid rgba(255, 255, 255, 0.07);
                border-radius: 12px;
                padding: 6px;
                outline: none;
            }}
            QListWidget::item {{
                padding: 9px 12px;
                border-radius: 8px;
                color: #B4BCCF;
                font-size: 12px;
                font-weight: 500;
            }}
            QListWidget::item:selected {{
                background-color: {_rgba(ac, 0.24)};
                color: #FFFFFF;
                font-weight: 600;
            }}
            QListWidget::item:hover:!selected {{
                background-color: rgba(255, 255, 255, 0.05);
            }}
            """
        )
        self.setFixedSize(780, 620)
        from PySide6.QtGui import QGuiApplication

        scr = QGuiApplication.primaryScreen()
        if scr is not None:
            g = scr.availableGeometry()
            self.move(g.x() + (g.width() - self.width()) // 2, g.y() + (g.height() - self.height()) // 2)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(12)

        body = QHBoxLayout()
        body.setSpacing(14)

        self._nav = QListWidget()
        self._nav.setFixedWidth(154)
        for name in ("General", "Models", "Capture", "Voice & Audio", "Safety & Overlay", "Agent Memory", "Updates"):
            self._nav.addItem(QListWidgetItem(name))

        self._stack = QStackedWidget()
        body.addWidget(self._nav)
        body.addWidget(self._stack, 1)
        root.addLayout(body, 1)

        self._build_pages(settings)
        self._nav.currentRowChanged.connect(self._stack.setCurrentIndex)
        self._nav.setCurrentRow(0)

        # Footer
        foot = QHBoxLayout()
        reset_btn = QPushButton("Reset Defaults")
        reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        reset_btn.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.10); "
            "border-radius: 8px; padding: 7px 12px; font-size: 12px; color: #B4BCCF; }"
            "QPushButton:hover { background: rgba(255,255,255,0.09); color: #FFFFFF; }"
        )
        reset_btn.clicked.connect(self._reset_defaults)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.12); "
            "border-radius: 8px; padding: 7px 15px; font-size: 12px; }"
            "QPushButton:hover { background: rgba(255,255,255,0.12); }"
        )
        cancel_btn.clicked.connect(self.reject)

        save_btn = QPushButton("Save && Apply")
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.setStyleSheet(
            f"QPushButton {{ background: {ac}; border: none; border-radius: 8px; padding: 7px 18px; "
            f"font-size: 12px; font-weight: 600; color: #FFFFFF; }}"
            f"QPushButton:hover {{ background: {hov}; }}"
        )
        save_btn.clicked.connect(self.accept)

        foot.addWidget(reset_btn)
        foot.addStretch(1)
        foot.addWidget(cancel_btn)
        foot.addWidget(save_btn)
        root.addLayout(foot)

    def _page_shell(self, title: str, subtitle: str) -> tuple[QWidget, QFormLayout, QVBoxLayout]:
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(6, 4, 6, 4)
        vbox.setSpacing(12)

        hdr = QLabel(title)
        hdr.setStyleSheet("font-size: 16px; font-weight: 700; color: #F4F5F8;")
        sub = QLabel(subtitle)
        sub.setWordWrap(True)
        sub.setStyleSheet("font-size: 11px; color: #8A93AA;")
        vbox.addWidget(hdr)
        vbox.addWidget(sub)

        form = QFormLayout()
        form.setSpacing(10)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        vbox.addLayout(form)
        vbox.addStretch(1)
        return page, form, vbox

    def _build_pages(self, s: AppSettings) -> None:
        # 1. General
        p_gen, f_gen, v_gen = self._page_shell(
            "General",
            "Global hotkey, default interaction mode, and modular panel layout.",
        )
        self._default_mode = QComboBox()
        for label, val in (
            ("Freefall Live (Real-Time Voice + Vision)", "live"),
            ("Planner (Turn-Based Multi-Step)", "planner"),
            ("Dry-Run (Preview Commands Only)", "dry-run"),
        ):
            self._default_mode.addItem(label, val)
        self._default_mode.setCurrentIndex(max(0, self._default_mode.findData(s.default_mode)))
        f_gen.addRow("Default mode", self._default_mode)

        self._hotkey = QLineEdit(s.hotkey)
        f_gen.addRow("Global hotkey", self._hotkey)

        self._ptt = QCheckBox("Push-to-talk (hold hotkey while speaking instead of toggle)")
        self._ptt.setChecked(s.push_to_talk)
        self._show_tx = QCheckBox("Show Transcript & Plan section")
        self._show_tx.setChecked(s.show_transcript)
        self._show_log = QCheckBox("Show Live Log section")
        self._show_log.setChecked(s.show_live_log)
        self._show_prev = QCheckBox("Show Screen Preview thumbnail")
        self._show_prev.setChecked(s.show_preview)
        os_name = "macOS" if sys.platform == "darwin" else "Windows"
        uia_label = (
            "Use macOS Accessibility (~15 ms local grounding)"
            if sys.platform == "darwin"
            else "Use Windows UI Automation (~15 ms local grounding)"
        )
        self._use_uia = QCheckBox(uia_label)
        self._use_uia.setChecked(s.use_uia)
        self._instant_cmds = QCheckBox("Enable zero-LLM Instant Commands (open, scroll, tabs, zoom)")
        self._instant_cmds.setChecked(s.instant_commands)
        self._hybrid_mode = QCheckBox("NOCA Hybrid Orchestrator (Browser + Terminal + Computer profiles)")
        self._hybrid_mode.setChecked(bool(getattr(s, "hybrid_mode", True)))
        self._start_login = QCheckBox(f"Start Freefall minimized to tray on {os_name} login")
        self._start_login.setChecked(s.start_on_login)

        v_gen.insertWidget(v_gen.count() - 1, self._ptt)
        v_gen.insertWidget(v_gen.count() - 1, self._show_tx)
        v_gen.insertWidget(v_gen.count() - 1, self._show_log)
        v_gen.insertWidget(v_gen.count() - 1, self._show_prev)
        v_gen.insertWidget(v_gen.count() - 1, self._use_uia)
        v_gen.insertWidget(v_gen.count() - 1, self._instant_cmds)
        v_gen.insertWidget(v_gen.count() - 1, self._hybrid_mode)
        v_gen.insertWidget(v_gen.count() - 1, self._start_login)
        self._stack.addWidget(p_gen)

        # 2. Models
        p_mod, f_mod, _ = self._page_shell(
            "Models & Budgets",
            "Select Gemini or local Ollama models for vision, clicking, and multi-step planning.",
        )
        from .settings import get_gemini_api_key

        has_key = bool(get_gemini_api_key())
        key_row = QWidget()
        key_lay = QHBoxLayout(key_row)
        key_lay.setContentsMargins(0, 0, 0, 0)
        key_lay.setSpacing(6)
        self._api_key = QLineEdit()
        self._api_key.setMinimumHeight(32)
        self._api_key.setMaximumHeight(34)
        self._api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key.setPlaceholderText(
            "Saved (leave blank to keep current key)" if has_key else "Paste Google AI Studio key (AIza...)"
        )
        btn_show_key = QPushButton("Show")
        btn_show_key.setCheckable(True)
        btn_show_key.setFixedSize(58, 32)
        btn_show_key.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_show_key.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.14); "
            "border-radius: 8px; font-size: 11px; color: #DCE0EC; padding: 0 8px; }"
            "QPushButton:hover { background: rgba(255,255,255,0.13); color: #FFFFFF; }"
            "QPushButton:checked { background: rgba(255,255,255,0.16); color: #FFFFFF; }"
        )

        def _toggle_key_vis(checked: bool) -> None:
            self._api_key.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
            btn_show_key.setText("Hide" if checked else "Show")

        btn_show_key.toggled.connect(_toggle_key_vis)
        self._api_key_status = QLabel("Saved" if has_key else "Not set")
        self._api_key_status.setStyleSheet(
            "color: #34D399; font-size: 11px; font-weight: 600;"
            if has_key
            else "color: #F59E0B; font-size: 11px; font-weight: 600;"
        )
        key_lay.addWidget(self._api_key, 1)
        key_lay.addWidget(btn_show_key)
        key_lay.addWidget(self._api_key_status)
        f_mod.addRow("Gemini API key", key_row)

        self._model = QComboBox()
        self._model.setEditable(True)
        self._model.setMinimumWidth(260)
        f_mod.addRow("Planner / Vision model", self._model)

        self._live_model = QComboBox()
        self._live_model.setEditable(True)
        self._live_model.setMinimumWidth(260)
        for lm in ("gemini-live-1", "gemini-4-live", "gemini-live-duplex-1"):
            self._live_model.addItem(lm)
        self._live_model.setCurrentText(s.live_model or "gemini-live-1")
        f_mod.addRow("Live model (Gemini Live only)", self._live_model)

        self._grounder = QComboBox()
        self._grounder.setEditable(True)
        self._grounder.setMinimumWidth(260)
        f_mod.addRow("Click grounder", self._grounder)

        self._sensenova_enabled = QCheckBox("Use SenseNova-Decision-4B (local llama.cpp clicker && judge)")
        self._sensenova_enabled.setChecked(bool(getattr(s, "sensenova_enabled", True)))
        f_mod.addRow("", self._sensenova_enabled)

        self._sensenova_url = QLineEdit(str(getattr(s, "sensenova_url", "") or ""))
        self._sensenova_url.setMinimumWidth(260)
        self._sensenova_url.setPlaceholderText("Optional LAN HTTP URL (leave blank for local worker)")
        f_mod.addRow("SenseNova URL", self._sensenova_url)

        self._sensenova_status = QLabel("")
        self._sensenova_status.setWordWrap(True)
        sn_st = get_sensenova_client(s).status()
        if sn_st["mode"] == "local-worker":
            self._sensenova_status.setText("SenseNova-Decision-4B ready (local llama.cpp worker)")
            self._sensenova_status.setStyleSheet("font-size: 11px; font-weight: 600; color: #34D399;")
        elif sn_st["mode"] == "http":
            self._sensenova_status.setText(f"SenseNova-Decision-4B via HTTP ({sn_st['url']})")
            self._sensenova_status.setStyleSheet("font-size: 11px; font-weight: 600; color: #34D399;")
        else:
            self._sensenova_status.setText("SenseNova not installed yet (run setup_sensenova.sh / -SetupSenseNova)")
            self._sensenova_status.setStyleSheet("font-size: 11px; font-weight: 600; color: #F59E0B;")
        f_mod.addRow("", self._sensenova_status)

        self._ollama_url = QLineEdit(getattr(s, "ollama_base_url", "") or "http://127.0.0.1:11434")
        self._ollama_url.setMinimumWidth(260)
        self._ollama_url.setPlaceholderText("http://127.0.0.1:11434 (or LAN IP, e.g. http://192.168.0.2:11434)")
        f_mod.addRow("Ollama server URL", self._ollama_url)

        ref_row = QHBoxLayout()
        ref_row.setContentsMargins(0, 0, 0, 0)
        self._ollama_status = QLabel("")
        self._ollama_status.setStyleSheet("font-size: 11px; color: #8A93AA;")
        ref_row.addWidget(self._ollama_status)
        ref_row.addStretch(1)
        self._refresh_ollama_btn = QPushButton("↻  Refresh Ollama models")
        self._refresh_ollama_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_ollama_btn.setToolTip(f"Re-query installed models from {get_ollama_base_url(self._ollama_url.text())}")
        self._refresh_ollama_btn.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.10); "
            "border-radius: 7px; padding: 4px 10px; font-size: 11px; color: #C8CEDD; }"
            "QPushButton:hover { background: rgba(255,255,255,0.11); color: #FFFFFF; }"
        )
        self._refresh_ollama_btn.clicked.connect(self._refresh_ollama_models)
        ref_row.addWidget(self._refresh_ollama_btn)
        ref_wrap = QWidget()
        ref_wrap.setLayout(ref_row)
        f_mod.addRow("", ref_wrap)
        self._populate_model_combos(s.provider, s.grounder)

        self._max_turns = QSpinBox()
        self._max_turns.setRange(4, 60)
        self._max_turns.setValue(int(s.max_turns))
        f_mod.addRow("Max turns", self._max_turns)

        self._max_tokens = QSpinBox()
        self._max_tokens.setRange(600, 16384)
        self._max_tokens.setSingleStep(512)
        self._max_tokens.setValue(int(s.max_tokens))
        f_mod.addRow("Max tokens", self._max_tokens)

        self._max_seconds = QSpinBox()
        self._max_seconds.setRange(30, 900)
        self._max_seconds.setSingleStep(30)
        self._max_seconds.setValue(int(s.max_seconds))
        f_mod.addRow("Task timeout (s)", self._max_seconds)

        self._app_timeout = QDoubleSpinBox()
        self._app_timeout.setRange(0.2, 5.0)
        self._app_timeout.setSingleStep(0.1)
        self._app_timeout.setValue(float(s.app_response_timeout_s))
        f_mod.addRow("Settle wait (s)", self._app_timeout)
        self._stack.addWidget(p_mod)

        # 3. Capture
        p_cap, f_cap, _ = self._page_shell(
            "Screen Capture",
            "Choose which display to capture and tune frame size and rate.",
        )
        self._display = QComboBox()
        self._display.addItem("Follow cursor (Display 0)", 0)
        for idx, d in enumerate(list_displays() or [], 1):
            tag = "Primary" if d.is_main else f"({int(d.x)},{int(d.y)})"
            self._display.addItem(f"Display {idx} · {int(d.width_pt)}×{int(d.height_pt)} {tag}", idx)
        self._display.setCurrentIndex(max(0, self._display.findData(int(s.display))))
        f_cap.addRow("Target display", self._display)

        self._max_edge = QComboBox()
        for edge in (1024, 1280, 1600, 1920):
            self._max_edge.addItem(f"{edge} px", edge)
        self._max_edge.setCurrentIndex(max(0, self._max_edge.findData(int(s.max_edge))))
        f_cap.addRow("Max frame width", self._max_edge)

        self._fps = QDoubleSpinBox()
        self._fps.setRange(1.0, 15.0)
        self._fps.setSingleStep(1.0)
        self._fps.setValue(float(s.fps))
        f_cap.addRow("Capture FPS", self._fps)

        self._jpeg_q = QSpinBox()
        self._jpeg_q.setRange(40, 95)
        self._jpeg_q.setValue(int(s.jpeg_quality))
        f_cap.addRow("JPEG quality", self._jpeg_q)

        self._change_thr = QDoubleSpinBox()
        self._change_thr.setRange(0.2, 10.0)
        self._change_thr.setSingleStep(0.2)
        self._change_thr.setValue(float(s.change_threshold))
        f_cap.addRow("Change threshold", self._change_thr)
        self._stack.addWidget(p_cap)

        # 4. Voice & Audio
        p_aud, f_aud, v_aud = self._page_shell(
            "Voice & Audio",
            "Configure Gemini Live talkback, speech detection, and audio devices.",
        )
        self._voice = QCheckBox("Enable agent voice talkback (Local Kokoro TTS / Gemini Live audio)")
        self._voice.setChecked(s.voice_enabled)
        self._local_chat = QCheckBox("Back-and-forth local voice chat with Ollama (Gemma 4 + Kokoro TTS)")
        self._local_chat.setChecked(bool(getattr(s, "local_chat_enabled", True)))
        self._silence_gate = QCheckBox("Local mic silence gate (drop silent audio before streaming)")
        self._silence_gate.setChecked(s.mic_silence_gate)
        self._pause_idle_frames = QCheckBox("Pause screen video stream while idle (saves Live video tokens)")
        self._pause_idle_frames.setChecked(s.pause_idle_frames)
        v_aud.insertWidget(2, self._voice)
        v_aud.insertWidget(3, self._local_chat)
        v_aud.insertWidget(4, self._silence_gate)
        v_aud.insertWidget(5, self._pause_idle_frames)

        self._voice_backend = QComboBox()
        self._voice_backend.addItem("Gemini Live 1 (Voice + talkback)", "gemini-live")
        self._voice_backend.addItem("Local Whisper (Fast, no talkback)", "local-whisper")
        self._voice_backend.setCurrentIndex(max(0, self._voice_backend.findData(getattr(s, "voice_backend", "gemini-live"))))
        f_aud.addRow("Voice listener", self._voice_backend)

        self._stt_model = QComboBox()
        self._stt_model.setEditable(True)
        for wm in ("large-v3-turbo", "distil-large-v3", "medium.en", "small.en", "base.en", "tiny.en"):
            self._stt_model.addItem(wm)
        self._stt_model.setCurrentText(getattr(s, "stt_model", "large-v3-turbo"))
        if self._stt_model.lineEdit() is not None:
            self._stt_model.lineEdit().setCursorPosition(0)
        f_aud.addRow("Whisper model", self._stt_model)

        self._tts_voice = QComboBox()
        self._tts_voice.setEditable(True)
        for kv in KOKORO_VOICES:
            self._tts_voice.addItem(kv)
        self._tts_voice.setCurrentText(getattr(s, "local_tts_voice", "af_heart"))
        f_aud.addRow("Local TTS voice", self._tts_voice)

        self._idle_min = QSpinBox()
        self._idle_min.setRange(0, 120)
        self._idle_min.setSuffix(" min")
        self._idle_min.setSpecialValueText("Off")
        self._idle_min.setValue(int(s.live_idle_timeout_min))
        f_aud.addRow("Auto-sleep Live after", self._idle_min)

        self._silence_ms = QSpinBox()
        self._silence_ms.setRange(150, 1500)
        self._silence_ms.setSingleStep(50)
        self._silence_ms.setValue(int(s.live_silence_ms))
        f_aud.addRow("End-of-speech silence (ms)", self._silence_ms)

        self._stt_lang = QLineEdit(s.stt_language)
        self._stt_lang.setPlaceholderText("auto (or ISO code: en, es, fr, ja…)")
        f_aud.addRow("Spoken language", self._stt_lang)

        in_devs, out_devs = list_audio_devices()
        self._in_dev = QComboBox()
        self._in_dev.addItem("System Default", "")
        for d in in_devs:
            self._in_dev.addItem(d, d)
        self._in_dev.setCurrentIndex(max(0, self._in_dev.findData(s.input_device)))
        f_aud.addRow("Microphone", self._in_dev)

        self._out_dev = QComboBox()
        self._out_dev.addItem("System Default", "")
        for d in out_devs:
            self._out_dev.addItem(d, d)
        self._out_dev.setCurrentIndex(max(0, self._out_dev.findData(s.output_device)))
        f_aud.addRow("Speaker", self._out_dev)
        self._stack.addWidget(p_aud)

        # 5. Safety & Overlay
        p_saf, f_saf, v_saf = self._page_shell(
            "Safety & Overlay",
            "Control confirmations, on-screen drawings, click trails, and accent color.",
        )
        self._confirm = QCheckBox("Confirm before destructive / Enter actions in Planner")
        self._confirm.setChecked(s.confirm_destructive)
        self._mcp_drive = QCheckBox("Allow external MCP agents to drive (with safety gate)")
        self._mcp_drive.setChecked(s.mcp_drive_consent)
        self._proactive_ask = QCheckBox("Show interactive 'Freefall Asks' prompt cards before posting/sending")
        self._proactive_ask.setChecked(s.proactive_ask)
        self._app_notes = QCheckBox("Use per-app notes (~/.freefall/app-notes.json)")
        self._app_notes.setChecked(s.app_notes)
        self._overlay = QCheckBox("Enable transparent per-monitor screen overlay")
        self._overlay.setChecked(s.overlay_enabled)
        self._screen_callouts = QCheckBox("Dynamic on-screen answer & speech callouts")
        self._screen_callouts.setChecked(s.screen_callouts_enabled)
        self._click_trail = QCheckBox("Show target rings and cursor trail before clicks")
        self._click_trail.setChecked(s.show_click_trail)

        for cb in (
            self._confirm,
            self._mcp_drive,
            self._proactive_ask,
            self._app_notes,
            self._overlay,
            self._screen_callouts,
            self._click_trail,
        ):
            v_saf.insertWidget(v_saf.count() - 1, cb)

        self._risk_thr = QDoubleSpinBox()
        self._risk_thr.setRange(0.1, 0.95)
        self._risk_thr.setSingleStep(0.05)
        self._risk_thr.setValue(float(s.risk_threshold))
        f_saf.addRow("Risk threshold", self._risk_thr)

        self._draw_dur = QDoubleSpinBox()
        self._draw_dur.setRange(2.0, 30.0)
        self._draw_dur.setSingleStep(0.5)
        self._draw_dur.setValue(float(s.draw_duration_s))
        f_saf.addRow("Drawing fade (s)", self._draw_dur)

        self._accent_box = QComboBox()
        for name, hex_c in ACCENT_PRESETS:
            self._accent_box.addItem(f"{name} ({hex_c})", hex_c)
        idx = self._accent_box.findData(s.accent_color.upper())
        if idx < 0:
            for i, (_n, hc) in enumerate(ACCENT_PRESETS):
                if hc.lower() == s.accent_color.lower():
                    idx = i
                    break
        self._accent_box.setCurrentIndex(max(0, idx))
        f_saf.addRow("Accent color", self._accent_box)
        self._stack.addWidget(p_saf)

        # 6. Agent Memory
        p_mem, _f_mem, v_mem = self._page_shell(
            "Agent Memory",
            "Manage Freefall's soul.md, spatial monitor map (environment.md), memory.md, and auto-compaction.",
        )
        self._memory_enabled = QCheckBox("Enable persistent agent memory (soul.md, environment.md, experience)")
        self._memory_enabled.setChecked(bool(getattr(s, "memory_enabled", True)))
        v_mem.insertWidget(2, self._memory_enabled)

        self._mem_stats_lbl = QLabel("")
        self._mem_stats_lbl.setWordWrap(True)
        self._mem_stats_lbl.setStyleSheet(
            "background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.08); "
            "border-radius: 10px; padding: 10px 12px; font-size: 11px; color: #C5CCDF;"
        )
        v_mem.insertWidget(3, self._mem_stats_lbl)

        mem_btns = QHBoxLayout()
        mem_btns.setSpacing(8)
        btn_style = (
            "QPushButton { background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.12); "
            "border-radius: 8px; padding: 7px 11px; font-size: 11px; color: #E2E5EF; }"
            "QPushButton:hover { background: rgba(255,255,255,0.13); }"
        )
        b_ref = QPushButton("Refresh Screen Layout")
        b_cmp = QPushButton("Compact Memory Now")
        b_opn = QPushButton("Open Memory Folder")
        for b in (b_ref, b_cmp, b_opn):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(btn_style)
            mem_btns.addWidget(b)
        mem_btns.addStretch(1)
        v_mem.insertLayout(4, mem_btns)

        self._mem_action_lbl = QLabel("")
        self._mem_action_lbl.setWordWrap(True)
        self._mem_action_lbl.setStyleSheet("font-size: 11px; color: #8A93AA; background: transparent;")
        v_mem.insertWidget(5, self._mem_action_lbl)

        def _refresh_mem_ui() -> None:
            st = get_memory_stats()
            soul = st["soul"]
            env = st["environment"]
            mem = st["memory"]
            self._mem_stats_lbl.setText(
                f"Folder: {st['agent_dir']}\n"
                f"soul.md: ~{soul['tokens_est']} tok ({soul['chars']} chars)  |  "
                f"environment.md: ~{env['tokens_est']} tok ({env['chars']} chars)\n"
                f"memory.md: ~{mem['tokens_est']} tok ({mem['chars']} / {st['max_memory_chars']} chars)\n"
                f"Episodes: {st['active_episodes']} active, {st['archived_episodes']} archived\n"
                f"Monitors: {st['monitors_summary']}"
            )

        def _on_refresh_env() -> None:
            refresh_environment()
            _refresh_mem_ui()
            self._mem_action_lbl.setText("Refreshed spatial monitor layout into environment.md.")

        def _on_compact_now() -> None:
            res = compact_memory(force=True)
            _refresh_mem_ui()
            self._mem_action_lbl.setText(
                f"Compacted ({res.get('method', 'ok')}): {res.get('before_chars')} -> {res.get('after_chars')} chars, "
                f"archived {res.get('episodes_archived', 0)} episode(s)."
            )

        def _on_open_mem_dir() -> None:
            AGENT_DIR.mkdir(parents=True, exist_ok=True)
            try:
                from .platform_utils import open_path_in_os

                open_path_in_os(AGENT_DIR)
            except Exception:
                pass

        b_ref.clicked.connect(_on_refresh_env)
        b_cmp.clicked.connect(_on_compact_now)
        b_opn.clicked.connect(_on_open_mem_dir)
        _refresh_mem_ui()
        self._stack.addWidget(p_mem)

        # 7. Updates (LocalGravity-style)
        p_upd, f_upd, v_upd = self._page_shell(
            "Updates",
            "Check GitHub Releases (or git upstream) and install updates directly from Freefall.",
        )
        self._ver_badge = QLabel(f"v{__version__}")
        self._ver_badge.setStyleSheet(
            "font-size: 12px; font-weight: 700; color: #E2E5EF; "
            "background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.12); "
            "border-radius: 7px; padding: 3px 10px;"
        )
        f_upd.addRow("Installed version", self._ver_badge)

        self._update_repo = QLineEdit(str(getattr(s, "update_repo", GITHUB_REPO) or GITHUB_REPO))
        self._update_repo.setPlaceholderText(GITHUB_REPO)
        f_upd.addRow("GitHub repository", self._update_repo)

        self._auto_updates = QCheckBox("Automatically check for updates on startup")
        self._auto_updates.setChecked(bool(getattr(s, "auto_check_updates", True)))
        v_upd.insertWidget(2, self._auto_updates)

        upd_btn_row = QHBoxLayout()
        upd_btn_row.setSpacing(8)
        self._btn_check_upd = QPushButton("Check for Updates")
        self._btn_check_upd.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_check_upd.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,0.07); border: 1px solid rgba(255,255,255,0.14); "
            "border-radius: 8px; padding: 7px 14px; font-size: 12px; color: #E8EBF5; }"
            "QPushButton:hover { background: rgba(255,255,255,0.13); }"
        )
        self._btn_install_upd = QPushButton("Download && Install")
        self._btn_install_upd.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_install_upd.setEnabled(False)
        self._btn_install_upd.setStyleSheet(
            "QPushButton { background: #6366F1; border: none; border-radius: 8px; "
            "padding: 7px 14px; font-size: 12px; font-weight: 600; color: #FFFFFF; }"
            "QPushButton:disabled { background: rgba(255,255,255,0.06); color: #6E768C; }"
            "QPushButton:hover:!disabled { background: #4F46E5; }"
        )
        upd_btn_row.addWidget(self._btn_check_upd)
        upd_btn_row.addWidget(self._btn_install_upd)
        upd_btn_row.addStretch(1)
        upd_btn_wrap = QWidget()
        upd_btn_wrap.setLayout(upd_btn_row)
        v_upd.insertWidget(4, upd_btn_wrap)

        self._upd_progress = QProgressBar()
        self._upd_progress.setRange(0, 100)
        self._upd_progress.setValue(0)
        self._upd_progress.setTextVisible(True)
        self._upd_progress.hide()
        v_upd.insertWidget(5, self._upd_progress)

        self._upd_status = QLabel("Up to date — click Check for Updates to query GitHub Releases.")
        self._upd_status.setWordWrap(True)
        self._upd_status.setStyleSheet("font-size: 11.5px; color: #9BA3B8;")
        v_upd.insertWidget(6, self._upd_status)

        self._upd_notes = QPlainTextEdit()
        self._upd_notes.setReadOnly(True)
        self._upd_notes.setPlaceholderText("Release notes will appear here when an update is available.")
        self._upd_notes.setMaximumHeight(140)
        self._upd_notes.setStyleSheet(
            "QPlainTextEdit { background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.08); "
            "border-radius: 9px; padding: 8px; font-size: 11px; color: #C8CEDD; }"
        )
        v_upd.insertWidget(7, self._upd_notes)

        self._pending_update: UpdateInfo | None = None
        self._upd_worker = UpdaterWorker(self)

        def _on_check_done(info: UpdateInfo) -> None:
            self._btn_check_upd.setEnabled(True)
            if info.available:
                self._pending_update = info
                self._btn_install_upd.setEnabled(True)
                self._upd_status.setText(f"Update available: {info.latest_version} ({info.install_mode})")
                self._upd_status.setStyleSheet("font-size: 11.5px; font-weight: 600; color: #34D399;")
                self._upd_notes.setPlainText(info.notes or "No release notes provided.")
            elif info.error:
                self._pending_update = None
                self._btn_install_upd.setEnabled(False)
                self._upd_status.setText(f"Update check failed: {info.error}")
                self._upd_status.setStyleSheet("font-size: 11.5px; color: #F59E0B;")
            else:
                self._pending_update = None
                self._btn_install_upd.setEnabled(False)
                self._upd_status.setText(f"You're on the latest version (v{__version__}).")
                self._upd_status.setStyleSheet("font-size: 11.5px; color: #34D399;")

        def _on_upd_progress(done: int, total: int, msg: str) -> None:
            self._upd_progress.show()
            if total > 0:
                self._upd_progress.setRange(0, 100)
                self._upd_progress.setValue(min(100, int(done * 100 / total)))
            else:
                self._upd_progress.setRange(0, 0)
            self._upd_status.setText(msg)

        def _on_install_done(ok: bool, msg: str) -> None:
            self._upd_progress.setRange(0, 100)
            self._upd_progress.setValue(100 if ok else 0)
            self._btn_check_upd.setEnabled(True)
            self._btn_install_upd.setEnabled(not ok and self._pending_update is not None)
            self._upd_status.setText(msg)
            self._upd_status.setStyleSheet(
                "font-size: 11.5px; font-weight: 600; color: #34D399;"
                if ok
                else "font-size: 11.5px; color: #F87171;"
            )

        def _start_check() -> None:
            self._btn_check_upd.setEnabled(False)
            self._btn_install_upd.setEnabled(False)
            self._upd_status.setText("Checking GitHub Releases…")
            self._upd_status.setStyleSheet("font-size: 11.5px; color: #9BA3B8;")
            self._upd_worker.check_async(self._update_repo.text().strip() or GITHUB_REPO)

        def _start_install() -> None:
            if self._pending_update is None:
                return
            self._btn_check_upd.setEnabled(False)
            self._btn_install_upd.setEnabled(False)
            self._upd_progress.show()
            self._upd_worker.install_async(self._pending_update)

        self._upd_worker.check_done.connect(_on_check_done)
        self._upd_worker.progress.connect(_on_upd_progress)
        self._upd_worker.install_done.connect(_on_install_done)
        self._btn_check_upd.clicked.connect(_start_check)
        self._btn_install_upd.clicked.connect(_start_install)
        self._stack.addWidget(p_upd)

    def _populate_model_combos(self, selected_provider: str, selected_grounder: str) -> None:
        ollama_url = self._ollama_url.text().strip() or None
        if hasattr(self, "_refresh_ollama_btn"):
            self._refresh_ollama_btn.setToolTip(f"Re-query installed models from {get_ollama_base_url(ollama_url)}")
        local = [f"ollama:{name}" for name in list_ollama_models(ollama_url)]
        if hasattr(self, "_ollama_status"):
            if local:
                self._ollama_status.setText(f"{len(local)} Ollama models loaded")
                self._ollama_status.setStyleSheet("font-size: 11px; font-weight: 600; color: #34D399;")
            else:
                self._ollama_status.setText("Ollama unreachable")
                self._ollama_status.setStyleSheet("font-size: 11px; font-weight: 600; color: #F59E0B;")
        planner_items = [
            "opencode:active",
            "gemini:gemini-4-hydrogen",
            "gemini:gemini-3.5-flash-lite",
            "gemini:gemini-4-neon",
            *local,
        ]
        grounder_items = [
            "sensenova:decision-4b",
            "opencode:active",
            "gemini:gemini-3.5-flash-lite",
            "gemini-computer-use:gemini-3.5-flash-lite",
            "gemini:gemini-4-hydrogen",
            *local,
        ]
        sel_p = (selected_provider or "").strip()
        sel_g = (selected_grounder or "").strip()
        if sel_p and sel_p not in planner_items:
            planner_items.append(sel_p)
        if sel_g and sel_g not in grounder_items:
            grounder_items.append(sel_g)

        self._model.blockSignals(True)
        self._model.clear()
        for item in dict.fromkeys(planner_items):
            self._model.addItem(item)
        self._model.setCurrentText(sel_p or planner_items[0])
        self._model.blockSignals(False)

        self._grounder.blockSignals(True)
        self._grounder.clear()
        for item in dict.fromkeys(grounder_items):
            self._grounder.addItem(item)
        self._grounder.setCurrentText(sel_g or grounder_items[0])
        self._grounder.blockSignals(False)

    def _refresh_ollama_models(self) -> None:
        cur_p = self._model.currentText().strip()
        cur_g = self._grounder.currentText().strip()
        self._populate_model_combos(cur_p, cur_g)

    def _reset_defaults(self) -> None:
        d = AppSettings()
        self._default_mode.setCurrentIndex(max(0, self._default_mode.findData(d.default_mode)))
        self._hotkey.setText(d.hotkey)
        self._ptt.setChecked(d.push_to_talk)
        self._show_tx.setChecked(d.show_transcript)
        self._show_log.setChecked(d.show_live_log)
        self._show_prev.setChecked(d.show_preview)
        self._use_uia.setChecked(d.use_uia)
        self._instant_cmds.setChecked(d.instant_commands)
        self._hybrid_mode.setChecked(d.hybrid_mode)
        self._start_login.setChecked(d.start_on_login)
        self._model.setCurrentText(d.provider)
        self._live_model.setCurrentText(d.live_model)
        self._grounder.setCurrentText(d.grounder)
        self._ollama_url.setText(d.ollama_base_url)
        self._sensenova_enabled.setChecked(d.sensenova_enabled)
        self._sensenova_url.setText(d.sensenova_url)
        self._auto_updates.setChecked(d.auto_check_updates)
        self._update_repo.setText(d.update_repo)
        self._max_turns.setValue(d.max_turns)
        self._max_tokens.setValue(d.max_tokens)
        self._max_seconds.setValue(int(d.max_seconds))
        self._app_timeout.setValue(d.app_response_timeout_s)
        self._display.setCurrentIndex(max(0, self._display.findData(d.display)))
        self._max_edge.setCurrentIndex(max(0, self._max_edge.findData(d.max_edge)))
        self._fps.setValue(d.fps)
        self._jpeg_q.setValue(d.jpeg_quality)
        self._change_thr.setValue(d.change_threshold)
        self._voice_backend.setCurrentIndex(max(0, self._voice_backend.findData(d.voice_backend)))
        self._stt_model.setCurrentText(d.stt_model)
        self._tts_voice.setCurrentText(d.local_tts_voice)
        self._local_chat.setChecked(d.local_chat_enabled)
        self._voice.setChecked(d.voice_enabled)
        self._silence_gate.setChecked(d.mic_silence_gate)
        self._pause_idle_frames.setChecked(d.pause_idle_frames)
        self._idle_min.setValue(d.live_idle_timeout_min)
        self._silence_ms.setValue(d.live_silence_ms)
        self._stt_lang.setText(d.stt_language)
        self._in_dev.setCurrentIndex(0)
        self._out_dev.setCurrentIndex(0)
        self._confirm.setChecked(d.confirm_destructive)
        self._mcp_drive.setChecked(d.mcp_drive_consent)
        self._proactive_ask.setChecked(d.proactive_ask)
        self._app_notes.setChecked(d.app_notes)
        self._memory_enabled.setChecked(d.memory_enabled)
        self._overlay.setChecked(d.overlay_enabled)
        self._screen_callouts.setChecked(d.screen_callouts_enabled)
        self._click_trail.setChecked(d.show_click_trail)
        self._risk_thr.setValue(d.risk_threshold)
        self._draw_dur.setValue(d.draw_duration_s)
        self._accent_box.setCurrentIndex(0)

    def updated_settings(self) -> AppSettings:
        raw_key = self._api_key.text().strip()
        if raw_key:
            from .settings import save_gemini_api_key

            save_gemini_api_key(raw_key)
        return AppSettings(
            default_mode=str(self._default_mode.currentData() or "live"),
            hotkey=self._hotkey.text().strip() or "Ctrl+Alt+Space",
            push_to_talk=self._ptt.isChecked(),
            show_transcript=self._show_tx.isChecked(),
            show_live_log=self._show_log.isChecked(),
            show_preview=self._show_prev.isChecked(),
            panel_collapsed=self._settings.panel_collapsed,
            use_uia=self._use_uia.isChecked(),
            instant_commands=self._instant_cmds.isChecked(),
            hybrid_mode=self._hybrid_mode.isChecked(),
            start_on_login=self._start_login.isChecked(),
            provider=self._model.currentText().strip() or "ollama:qwen3.5:9b",
            live_model=self._live_model.currentText().strip() or "gemini-live-1",
            grounder=self._grounder.currentText().strip() or "sensenova:decision-4b",
            ollama_base_url=get_ollama_base_url(self._ollama_url.text().strip() or None),
            sensenova_enabled=self._sensenova_enabled.isChecked(),
            sensenova_url=self._sensenova_url.text().strip(),
            sensenova_bin=str(getattr(self._settings, "sensenova_bin", "") or ""),
            sensenova_model=str(getattr(self._settings, "sensenova_model", "") or ""),
            sensenova_mmproj=str(getattr(self._settings, "sensenova_mmproj", "") or ""),
            max_turns=int(self._max_turns.value()),
            max_tokens=int(self._max_tokens.value()),
            max_seconds=float(self._max_seconds.value()),
            app_response_timeout_s=float(self._app_timeout.value()),
            display=int(self._display.currentData() if self._display.currentData() is not None else 1),
            max_edge=int(self._max_edge.currentData() or 1280),
            fps=float(self._fps.value()),
            jpeg_quality=int(self._jpeg_q.value()),
            change_threshold=float(self._change_thr.value()),
            voice_backend=str(self._voice_backend.currentData() or "gemini-live"),
            stt_model=self._stt_model.currentText().strip() or "large-v3-turbo",
            local_chat_enabled=self._local_chat.isChecked(),
            local_tts_voice=self._tts_voice.currentText().strip() or "af_heart",
            voice_enabled=self._voice.isChecked(),
            mic_silence_gate=self._silence_gate.isChecked(),
            pause_idle_frames=self._pause_idle_frames.isChecked(),
            live_idle_timeout_min=int(self._idle_min.value()),
            live_silence_ms=int(self._silence_ms.value()),
            stt_language=self._stt_lang.text().strip(),
            input_device=str(self._in_dev.currentData() or ""),
            output_device=str(self._out_dev.currentData() or ""),
            confirm_destructive=self._confirm.isChecked(),
            mcp_drive_consent=self._mcp_drive.isChecked(),
            risk_threshold=float(self._risk_thr.value()),
            proactive_ask=self._proactive_ask.isChecked(),
            app_notes=self._app_notes.isChecked(),
            memory_enabled=self._memory_enabled.isChecked(),
            overlay_enabled=self._overlay.isChecked(),
            screen_callouts_enabled=self._screen_callouts.isChecked(),
            show_click_trail=self._click_trail.isChecked(),
            accent_color=str(self._accent_box.currentData() or "#6366F1"),
            draw_duration_s=float(self._draw_dur.value()),
            auto_check_updates=self._auto_updates.isChecked(),
            update_repo=self._update_repo.text().strip() or GITHUB_REPO,
        )


class TrayController:
    """System tray icon, left-click visibility toggle, and right-click Freefall menu."""

    def __init__(self, app_obj) -> None:
        self._accent = "#6366F1"
        self._state = "idle"
        self.tray = QSystemTrayIcon(make_tray_icon("idle", self._accent))
        self.tray.setToolTip("Freefall")
        menu = QMenu()
        menu.setStyleSheet(
            "QMenu { background: #11141D; border: 1px solid rgba(255,255,255,0.12); padding: 5px; border-radius: 10px; }"
            "QMenu::item { padding: 7px 16px; color: #F4F5F8; border-radius: 6px; font-size: 12px; }"
            "QMenu::item:selected { background: #6366F1; }"
            "QMenu::separator { height: 1px; background: rgba(255,255,255,0.08); margin: 4px 8px; }"
        )
        self._menu = menu
        self.act_listen = QAction("Toggle Freefall Live", menu)
        self.model_menu = menu.addMenu("Model")
        self._app_obj = app_obj
        self.model_menu.aboutToShow.connect(self._populate_model_menu)
        self.act_show_hide = QAction("Show / Hide Freefall", menu)
        self.act_toggle_log = QAction("Show / Hide Live Log", menu)
        self.act_pen = QAction("Toggle Screen Pen", menu)
        self.act_clear_ink = QAction("Clear Screen Ink", menu)
        self.act_mcp_drive = QAction("MCP Drive Consent", menu)
        self.act_mcp_drive.setCheckable(True)
        self.act_settings = QAction("Settings…", menu)
        self.act_open_runs = QAction("Open Runs Folder", menu)
        self.act_open_memory = QAction("Open Agent Memory Folder", menu)
        self.act_compact_memory = QAction("Compact Agent Memory", menu)
        self.act_stop = QAction("Stop Everything (Esc×2)", menu)
        self.act_quit = QAction("Quit Freefall", menu)

        menu.addAction(self.act_listen)
        menu.addMenu(self.model_menu)
        menu.addAction(self.act_show_hide)
        menu.addAction(self.act_toggle_log)
        menu.addSeparator()
        menu.addAction(self.act_pen)
        menu.addAction(self.act_clear_ink)
        menu.addSeparator()
        menu.addAction(self.act_mcp_drive)
        menu.addAction(self.act_settings)
        menu.addAction(self.act_open_runs)
        menu.addAction(self.act_open_memory)
        menu.addAction(self.act_compact_memory)
        menu.addSeparator()
        menu.addAction(self.act_stop)
        menu.addAction(self.act_quit)

        self.tray.setContextMenu(menu)
        self.tray.show()

    def _populate_model_menu(self) -> None:
        self.model_menu.clear()
        cur = (getattr(self._app_obj.settings, "provider", "") or "").strip()
        for label, spec in FreefallPanel._MODELS:
            act = QAction(label, self.model_menu)
            act.setCheckable(True)
            act.setChecked(spec == cur)
            act.triggered.connect(lambda _c=False, sp=spec: self._app_obj._on_model_changed(sp))
            self.model_menu.addAction(act)
        local_models = list_ollama_models(getattr(self._app_obj.settings, "ollama_base_url", None))
        if local_models:
            self.model_menu.addSeparator()
            for name in local_models:
                spec = f"ollama:{name}"
                act = QAction(FreefallPanel._format_model_label(spec), self.model_menu)
                act.setCheckable(True)
                act.setChecked(spec == cur)
                act.setToolTip(spec)
                act.triggered.connect(lambda _c=False, sp=spec: self._app_obj._on_model_changed(sp))
                self.model_menu.addAction(act)

    def set_accent(self, accent_hex: str) -> None:
        self._accent = accent_hex
        ac, _ = _accent_pair(accent_hex)
        self._menu.setStyleSheet(
            f"QMenu {{ background: #11141D; border: 1px solid rgba(255,255,255,0.12); padding: 5px; border-radius: 10px; }}"
            f"QMenu::item {{ padding: 7px 16px; color: #F4F5F8; border-radius: 6px; font-size: 12px; }}"
            f"QMenu::item:selected {{ background: {ac}; }}"
            f"QMenu::separator {{ height: 1px; background: rgba(255,255,255,0.08); margin: 4px 8px; }}"
        )
        self.set_state(self._state)

    def set_state(self, state: str) -> None:
        self._state = state
        self.tray.setIcon(make_tray_icon(state, self._accent))
        self.tray.setToolTip(f"Freefall · {state.title()}")
