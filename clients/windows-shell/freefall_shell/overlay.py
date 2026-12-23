"""Per-monitor transparent click-through Freefall canvas for targets, cursor trails, and draw.py shapes."""

from __future__ import annotations

import ctypes
import math
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from PySide6.QtCore import QObject, QPointF, QRectF, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from .platform_utils import exclude_window_from_capture
from .win_open import foreground_window_rect

if sys.platform == "win32":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
else:
    user32 = None  # type: ignore[assignment]
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

NAMED_COLORS: dict[str, QColor] = {
    "red": QColor("#EF4444"),
    "orange": QColor("#F97316"),
    "yellow": QColor("#EAB308"),
    "green": QColor("#22C55E"),
    "mint": QColor("#34D399"),
    "teal": QColor("#14B8A6"),
    "cyan": QColor("#06B6D4"),
    "blue": QColor("#3B82F6"),
    "indigo": QColor("#6366F1"),
    "purple": QColor("#A855F7"),
    "pink": QColor("#EC4899"),
    "brown": QColor("#A16207"),
    "gray": QColor("#94A3B8"),
    "white": QColor("#F8FAFC"),
    "black": QColor("#0F172A"),
}


def parse_color(spec: str | None, default: str = "#6366F1") -> QColor:
    if not spec:
        return QColor(default)
    low = spec.strip().lower()
    if low in NAMED_COLORS:
        return QColor(NAMED_COLORS[low])
    c = QColor(spec)
    return c if c.isValid() else QColor(default)


@dataclass
class TargetPing:
    gx: float
    gy: float
    label: str
    created: float
    duration: float = 1.6


@dataclass
class TrailPoint:
    gx: float
    gy: float
    created: float


@dataclass
class DrawItem:
    verb: str
    params: dict[str, Any]
    created: float
    duration: float = 6.5
    keep: bool = False
    item_id: str = ""
    color: QColor = field(default_factory=lambda: QColor("#6366F1"))
    width: float = 2.8


def _smooth_path(pts: Sequence[QPointF]) -> QPainterPath:
    path = QPainterPath(pts[0])
    if len(pts) == 2:
        path.lineTo(pts[1])
        return path
    for i in range(1, len(pts) - 1):
        mid = QPointF((pts[i].x() + pts[i + 1].x()) / 2.0, (pts[i].y() + pts[i + 1].y()) / 2.0)
        path.quadTo(pts[i], mid)
    path.lineTo(pts[-1])
    return path


class MonitorOverlay(QWidget):
    """Transparent, click-through overlay spanning a single monitor."""

    def __init__(self, screen_geo, manager: "ScreenOverlayManager") -> None:
        super().__init__(None)
        self._manager = manager
        self._geo = screen_geo
        self._user_draw = False
        self._active_pts: list[list[float]] = []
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
        self.setGeometry(screen_geo)
        self.show()
        self._apply_win32_clickthrough(True)
        exclude_window_from_capture(self)

    def _apply_win32_clickthrough(self, clickthrough: bool) -> None:
        if sys.platform == "win32" and user32 is not None:
            hwnd = int(self.winId())
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if clickthrough:
                new_style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            else:
                new_style = (style | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE) & ~WS_EX_TRANSPARENT
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
        elif sys.platform == "darwin":
            try:
                import objc
                from AppKit import (
                    NSFloatingWindowLevel,
                    NSWindowCollectionBehaviorCanJoinAllSpaces,
                    NSWindowCollectionBehaviorFullScreenAuxiliary,
                    NSWindowCollectionBehaviorStationary,
                )

                view = objc.objc_object(c_void_p=int(self.winId()))
                ns_win = view.window() if view is not None else None
                if ns_win is not None:
                    ns_win.setIgnoresMouseEvents_(bool(clickthrough))
                    ns_win.setLevel_(NSFloatingWindowLevel + 2)
                    ns_win.setCollectionBehavior_(
                        NSWindowCollectionBehaviorCanJoinAllSpaces
                        | NSWindowCollectionBehaviorFullScreenAuxiliary
                        | NSWindowCollectionBehaviorStationary
                    )
            except Exception:
                pass

    def set_user_draw(self, enabled: bool) -> None:
        self._user_draw = enabled
        self._active_pts = []
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not enabled)
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, not enabled)
        self.show()
        self._apply_win32_clickthrough(not enabled)
        exclude_window_from_capture(self)
        self.setCursor(Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.ArrowCursor)
        self.update()

    def mousePressEvent(self, event) -> None:
        if not self._user_draw:
            return
        if event.button() == Qt.MouseButton.RightButton:
            self._manager.set_user_draw_mode(False)
            return
        if event.button() == Qt.MouseButton.LeftButton:
            g = event.globalPosition()
            self._active_pts = [[float(g.x()), float(g.y())]]
            self.update()

    def mouseMoveEvent(self, event) -> None:
        if not self._user_draw or not (event.buttons() & Qt.MouseButton.LeftButton):
            return
        g = event.globalPosition()
        pt = [float(g.x()), float(g.y())]
        if not self._active_pts or math.hypot(pt[0] - self._active_pts[-1][0], pt[1] - self._active_pts[-1][1]) >= 4.0:
            self._active_pts.append(pt)
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        if not self._user_draw or event.button() != Qt.MouseButton.LeftButton:
            return
        if len(self._active_pts) >= 2:
            self._manager.add_drawing(
                {
                    "verb": "stroke",
                    "keep": True,
                    "color": "#38BDF8",
                    "width": 3.5,
                    "params": {"points": list(self._active_pts)},
                }
            )
        self._active_pts = []
        self.update()

    def paintEvent(self, _event) -> None:
        now = time.monotonic()
        pings = self._manager.active_pings(now)
        trail = self._manager.active_trail(now)
        drawings = self._manager.active_drawings(now)
        if not pings and len(trail) < 2 and not drawings and not self._user_draw and len(self._active_pts) < 2:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        ox = float(self._geo.x())
        oy = float(self._geo.y())
        w = float(self._geo.width())
        h = float(self._geo.height())

        if self._user_draw:
            # Capture-friendly near-invisible tint so mouse events hit overlay cleanly + subtle Pen border
            painter.fillRect(QRectF(0, 0, w, h), QColor(12, 14, 20, 4))
            painter.setPen(QPen(QColor(56, 189, 248, 120), 2.0))
            painter.drawRect(QRectF(1, 1, w - 2, h - 2))

        for item in drawings:
            self._paint_drawing(painter, item, now, ox, oy, w, h)

        if len(self._active_pts) >= 2:
            pen = QPen(QColor(56, 189, 248, 235), 3.5)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            lpts = [QPointF(pt[0] - ox, pt[1] - oy) for pt in self._active_pts]
            painter.drawPath(_smooth_path(lpts))

        if len(trail) >= 2 and self._manager.show_click_trail:
            ac = self._manager.accent_color
            for i in range(1, len(trail)):
                p0, p1 = trail[i - 1], trail[i]
                age = now - p1.created
                alpha = max(0.0, 1.0 - age / 1.4)
                if alpha <= 0.02:
                    continue
                if not (ox - 20 <= p1.gx <= ox + w + 20 and oy - 20 <= p1.gy <= oy + h + 20):
                    continue
                pen = QPen(QColor(ac.red(), ac.green(), ac.blue(), int(190 * alpha)))
                pen.setWidthF(2.5)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.drawLine(QPointF(p0.gx - ox, p0.gy - oy), QPointF(p1.gx - ox, p1.gy - oy))

        font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        painter.setFont(font)
        fm = painter.fontMetrics()

        ac = self._manager.accent_color
        for ping in pings:
            lx = ping.gx - ox
            ly = ping.gy - oy
            if not (-40 <= lx <= w + 40 and -40 <= ly <= h + 40):
                continue
            t = (now - ping.created) / ping.duration
            fade = max(0.0, 1.0 - t)

            radius = 12.0 + 30.0 * min(1.0, t * 1.4)
            ring_pen = QPen(QColor(ac.red(), ac.green(), ac.blue(), int(230 * fade)))
            ring_pen.setWidthF(2.2)
            painter.setPen(ring_pen)
            painter.setBrush(QColor(ac.red(), ac.green(), ac.blue(), int(42 * fade)))
            painter.drawEllipse(QPointF(lx, ly), radius, radius)

            inner_pen = QPen(QColor(255, 255, 255, int(235 * fade)))
            inner_pen.setWidthF(1.5)
            painter.setPen(inner_pen)
            painter.setBrush(QColor(ac.red(), ac.green(), ac.blue(), int(230 * fade)))
            painter.drawEllipse(QPointF(lx, ly), 5.0, 5.0)

            if ping.label:
                self._draw_pill(painter, fm, lx + 16.0, ly - 36.0, ping.label, fade, w, h)

    def _draw_pill(
        self,
        painter: QPainter,
        fm,
        x: float,
        y: float,
        text: str,
        fade: float,
        mon_w: float,
        mon_h: float,
        accent: QColor | None = None,
        max_w: float = 420.0,
        ph: float = 30.0,
    ) -> None:
        tw = fm.horizontalAdvance(text)
        pw = min(max_w, tw + 24.0)
        px = min(max(8.0, x), mon_w - pw - 8.0)
        py = min(max(8.0, y), mon_h - ph - 8.0)
        rect = QRectF(px, py, pw, ph)
        path = QPainterPath()
        path.addRoundedRect(rect, 10, 10)
        painter.fillPath(path, QColor(12, 14, 20, int(238 * fade)))
        border = QColor(accent) if accent else QColor(255, 255, 255)
        border.setAlpha(int((165 if accent else 55) * fade))
        painter.setPen(QPen(border, 1.3))
        painter.drawPath(path)
        painter.setPen(QColor(244, 245, 248, int(250 * fade)))
        painter.drawText(rect.adjusted(12, 0, -12, 0), Qt.AlignmentFlag.AlignVCenter, text)

    def _paint_drawing(
        self,
        painter: QPainter,
        item: DrawItem,
        now: float,
        ox: float,
        oy: float,
        mon_w: float,
        mon_h: float,
    ) -> None:
        age = now - item.created
        if item.keep:
            fade = min(1.0, age / 0.16)
        else:
            fade_in = min(1.0, age / 0.16)
            fade_out = max(0.0, min(1.0, (item.duration - age) / 0.8))
            fade = fade_in * fade_out
        if fade <= 0.01:
            return

        p = item.params
        col = QColor(item.color)
        col.setAlpha(int(235 * fade))
        fill = QColor(item.color)
        fill.setAlpha(int(40 * fade))

        font = QFont("Segoe UI", 10, QFont.Weight.DemiBold)
        painter.setFont(font)
        fm = painter.fontMetrics()

        v = item.verb
        if v in ("box", "highlight"):
            lx, ly = float(p["x"]) - ox, float(p["y"]) - oy
            rw, rh = float(p["w"]), float(p["h"])
            if lx + rw < -40 or ly + rh < -40 or lx > mon_w + 40 or ly > mon_h + 40:
                return
            rect = QRectF(lx, ly, rw, rh)
            path = QPainterPath()
            path.addRoundedRect(rect, 8, 8)
            painter.fillPath(path, fill)
            painter.setPen(QPen(col, item.width))
            painter.drawPath(path)
            if p.get("label"):
                self._draw_pill(painter, fm, lx, ly - 32, str(p["label"]), fade, mon_w, mon_h, col)

        elif v == "circle":
            lx, ly, r = float(p["x"]) - ox, float(p["y"]) - oy, max(8.0, float(p.get("r", 28.0)))
            if not (-r - 40 <= lx <= mon_w + r + 40 and -r - 40 <= ly <= mon_h + r + 40):
                return
            pulse = 1.0 + 0.06 * math.sin(age * 6.0)
            painter.setPen(QPen(col, item.width))
            painter.setBrush(fill)
            painter.drawEllipse(QPointF(lx, ly), r * pulse, r * pulse)
            if p.get("label"):
                self._draw_pill(painter, fm, lx + r + 10, ly - 13, str(p["label"]), fade, mon_w, mon_h, col)

        elif v == "ellipse":
            lx, ly = float(p["x"]) - ox, float(p["y"]) - oy
            rw, rh = float(p["w"]), float(p["h"])
            if lx + rw < -40 or ly + rh < -40 or lx > mon_w + 40 or ly > mon_h + 40:
                return
            painter.setPen(QPen(col, item.width))
            painter.setBrush(fill)
            painter.drawEllipse(QRectF(lx, ly, rw, rh))
            if p.get("label"):
                self._draw_pill(painter, fm, lx, ly - 32, str(p["label"]), fade, mon_w, mon_h, col)

        elif v in ("line", "arrow"):
            x1, y1 = float(p["x1"]) - ox, float(p["y1"]) - oy
            x2, y2 = float(p["x2"]) - ox, float(p["y2"]) - oy
            if max(x1, x2) < -40 or min(x1, x2) > mon_w + 40 or max(y1, y2) < -40 or min(y1, y2) > mon_h + 40:
                return
            pen = QPen(col, max(2.6, item.width))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)

            if v == "arrow" and not p.get("straight"):
                mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
                dx, dy = x2 - x1, y2 - y1
                dist = math.hypot(dx, dy) or 1.0
                bend = min(48.0, dist * 0.18)
                cx, cy = mx - dy / dist * bend, my + dx / dist * bend
                path = QPainterPath(QPointF(x1, y1))
                path.quadTo(QPointF(cx, cy), QPointF(x2, y2))
                painter.drawPath(path)
                angle = math.atan2(y2 - cy, x2 - cx)
            else:
                painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))
                angle = math.atan2(y2 - y1, x2 - x1)

            if v == "arrow":
                head = 13.0
                a1 = angle + math.pi * 0.82
                a2 = angle - math.pi * 0.82
                poly = QPolygonF(
                    [
                        QPointF(x2, y2),
                        QPointF(x2 + head * math.cos(a1), y2 + head * math.sin(a1)),
                        QPointF(x2 + head * math.cos(a2), y2 + head * math.sin(a2)),
                    ]
                )
                painter.setBrush(col)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawPolygon(poly)

            if p.get("label"):
                self._draw_pill(
                    painter,
                    fm,
                    (x1 + x2) / 2.0 + 8,
                    (y1 + y2) / 2.0 - 16,
                    str(p["label"]),
                    fade,
                    mon_w,
                    mon_h,
                    col,
                )

        elif v in ("stroke", "pen", "marker"):
            pts = p.get("points") or []
            if len(pts) < 2:
                return
            local_pts = [QPointF(float(pt[0]) - ox, float(pt[1]) - oy) for pt in pts]
            if all(pt.x() < -40 or pt.x() > mon_w + 40 or pt.y() < -40 or pt.y() > mon_h + 40 for pt in local_pts):
                return
            stroke_col = QColor(item.color)
            if v == "marker":
                stroke_col.setAlpha(int(105 * fade))
                sw = max(14.0, item.width)
            else:
                stroke_col.setAlpha(int(235 * fade))
                sw = max(2.5, item.width)
            pen = QPen(stroke_col, sw)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(_smooth_path(local_pts))

        elif v == "step":
            lx, ly = float(p["x"]) - ox, float(p["y"]) - oy
            if not (-40 <= lx <= mon_w + 40 and -40 <= ly <= mon_h + 40):
                return
            num = str(p.get("step", 1))
            r = 15.0
            painter.setPen(QPen(QColor(255, 255, 255, int(230 * fade)), 1.6))
            painter.setBrush(col)
            painter.drawEllipse(QPointF(lx, ly), r, r)
            painter.setPen(QColor(255, 255, 255, int(250 * fade)))
            painter.drawText(QRectF(lx - r, ly - r, r * 2, r * 2), Qt.AlignmentFlag.AlignCenter, num)
            if p.get("label"):
                self._draw_pill(painter, fm, lx + r + 8, ly - 13, str(p["label"]), fade, mon_w, mon_h, col)

        elif v == "label":
            lx, ly = float(p["x"]) - ox, float(p["y"]) - oy
            if not (-40 <= lx <= mon_w + 40 and -40 <= ly <= mon_h + 40):
                return
            lbl_font = QFont("Segoe UI", 11, QFont.Weight.DemiBold)
            painter.setFont(lbl_font)
            lfm = painter.fontMetrics()
            self._draw_pill(
                painter, lfm, lx, ly, str(p.get("text", "")), fade, mon_w, mon_h, col, max_w=420.0, ph=30.0
            )

        elif v == "text":
            lx, ly = float(p["x"]) - ox, float(p["y"]) - oy
            if not (-40 <= lx <= mon_w + 40 and -40 <= ly <= mon_h + 40):
                return
            txt = re.sub(r"\*\*(.+?)\*\*", r"\1", str(p.get("text", "")))
            try:
                pt_size = max(12, int(p.get("size", 20)))
            except Exception:
                pt_size = 20
            big = QFont("Segoe UI", pt_size, QFont.Weight.Bold)
            painter.setFont(big)
            painter.setPen(QColor(6, 8, 14, int(230 * fade)))
            for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2), (-1, -1), (1, 1), (-1, 1), (1, -1)):
                painter.drawText(QPointF(lx + dx, ly + dy), txt)
            painter.setPen(QColor(248, 250, 252, int(252 * fade)))
            painter.drawText(QPointF(lx, ly), txt)

        elif v in ("card", "answer"):
            txt = re.sub(r"\*\*(.+?)\*\*", r"\1", str(p.get("text", "")).strip())
            if not txt:
                return
            max_w = 480.0
            card_font = QFont("Segoe UI", 13)
            painter.setFont(card_font)
            cfm = painter.fontMetrics()
            bounds = cfm.boundingRect(QRectF(0, 0, max_w - 32, 900).toRect(), Qt.TextFlag.TextWordWrap, txt)
            cw = min(max_w, max(240.0, bounds.width() + 36.0))
            ch = min(520.0, bounds.height() + 32.0)
            if "x" in p and "y" in p and p["x"] is not None:
                lx = float(p["x"]) - ox
                ly = float(p["y"]) - oy
                if not (-40 <= lx <= mon_w + 40 and -40 <= ly <= mon_h + 40):
                    return
            else:
                _, _, _wrect, fdisp = foreground_window_rect()
                target_ox = float(fdisp.x) if fdisp is not None else 0.0
                target_oy = float(fdisp.y) if fdisp is not None else 0.0
                if abs(ox - target_ox) > 2.0 or abs(oy - target_oy) > 2.0:
                    return
                lx = mon_w - cw - 28.0
                ly = 72.0
            px = min(max(12.0, lx), mon_w - cw - 12.0)
            py = min(max(12.0, ly), mon_h - ch - 12.0)
            rect = QRectF(px, py, cw, ch)
            path = QPainterPath()
            path.addRoundedRect(rect, 15, 15)
            painter.fillPath(path, QColor(11, 14, 22, int(244 * fade)))
            border = QColor(item.color)
            border.setAlpha(int(175 * fade))
            painter.setPen(QPen(border, 1.5))
            painter.drawPath(path)
            painter.setPen(QColor(244, 245, 248, int(252 * fade)))
            painter.drawText(
                rect.adjusted(16, 14, -16, -14),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
                txt,
            )


class ScreenOverlayManager(QObject):
    """Manages per-monitor click-through overlays for targets, trails, and Freefall drawings."""

    user_draw_changed = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.enabled = True
        self.show_click_trail = True
        self.accent_color = QColor("#6366F1")
        self.default_draw_duration = 6.5
        self.user_draw_mode = False
        self._pings: list[TargetPing] = []
        self._trail: list[TrailPoint] = []
        self._drawings: list[DrawItem] = []
        self._overlays: list[MonitorOverlay] = []
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self._rebuild_screens()

    def apply_settings(self, settings) -> None:
        self.set_enabled(bool(getattr(settings, "overlay_enabled", True)))
        self.show_click_trail = bool(getattr(settings, "show_click_trail", True))
        self.accent_color = parse_color(getattr(settings, "accent_color", "#6366F1"))
        self.default_draw_duration = max(1.5, float(getattr(settings, "draw_duration_s", 6.5)))
        self._repaint_all()

    def _rebuild_screens(self) -> None:
        for ov in self._overlays:
            ov.close()
        self._overlays = [MonitorOverlay(scr.geometry(), self) for scr in QGuiApplication.screens()]

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if not enabled:
            self.set_user_draw_mode(False)
            self.clear()

    def set_user_draw_mode(self, enabled: bool) -> None:
        if self.user_draw_mode == enabled:
            return
        self.user_draw_mode = enabled
        for ov in self._overlays:
            ov.set_user_draw(enabled)
        self.user_draw_changed.emit(enabled)

    def clear_drawings(self) -> None:
        self._drawings.clear()
        self._repaint_all()

    def show_command(self, info: dict) -> None:
        if not self.enabled or not self.show_click_trail:
            return
        gx = info.get("x")
        gy = info.get("y")
        label = str(info.get("label") or "").strip()
        if gx is None or gy is None:
            return
        now = time.monotonic()
        self._pings.append(TargetPing(float(gx), float(gy), label, now))
        self._trail.append(TrailPoint(float(gx), float(gy), now))
        if len(self._trail) > 8:
            self._trail = self._trail[-8:]
        self._ensure_timer()
        self._repaint_all()

    def add_drawing(self, spec: dict[str, Any]) -> None:
        """Render a draw.py primitive (in global monitor coordinates)."""
        if not self.enabled:
            return
        verb = str(spec.get("verb") or "").lower()
        if verb == "clear":
            self._drawings.clear()
            self._repaint_all()
            return
        if verb == "erase":
            target_id = str(spec.get("id") or "")
            if target_id:
                self._drawings = [d for d in self._drawings if d.item_id != target_id]
            else:
                self._drawings.clear()
            self._repaint_all()
            return

        now = time.monotonic()
        item_id = str(spec.get("id") or "")
        if item_id:
            self._drawings = [d for d in self._drawings if d.item_id != item_id]
        keep = bool(spec.get("keep", False))
        dur = float(spec.get("duration", max(self.default_draw_duration, 10.0) if verb in ("card", "answer", "step") else self.default_draw_duration))
        item = DrawItem(
            verb=verb,
            params=dict(spec.get("params") or {}),
            created=now,
            duration=dur,
            keep=keep,
            item_id=item_id,
            color=parse_color(spec.get("color"), self.accent_color.name()),
            width=float(spec.get("width") or 2.8),
        )
        self._drawings.append(item)
        if len(self._drawings) > 32:
            self._drawings = self._drawings[-32:]
        self._ensure_timer()
        self._repaint_all()

    def clear(self) -> None:
        self._pings.clear()
        self._trail.clear()
        self._drawings.clear()
        self._timer.stop()
        self._repaint_all()

    def _ensure_timer(self) -> None:
        if not self._timer.isActive():
            self._timer.start()

    def active_pings(self, now: float) -> Sequence[TargetPing]:
        return [p for p in self._pings if (now - p.created) < p.duration]

    def active_trail(self, now: float) -> Sequence[TrailPoint]:
        return [p for p in self._trail if (now - p.created) < 1.4]

    def active_drawings(self, now: float) -> Sequence[DrawItem]:
        return [d for d in self._drawings if d.keep or (now - d.created) < d.duration]

    def _tick(self) -> None:
        now = time.monotonic()
        self._pings = [p for p in self._pings if (now - p.created) < p.duration]
        self._trail = [p for p in self._trail if (now - p.created) < 1.4]
        self._drawings = [d for d in self._drawings if d.keep or (now - d.created) < d.duration]
        self._repaint_all()
        if not self._pings and not self._trail and not self._drawings:
            self._timer.stop()

    def _repaint_all(self) -> None:
        for ov in self._overlays:
            ov.update()

    def close_all(self) -> None:
        self._timer.stop()
        for ov in self._overlays:
            ov.close()
        self._overlays.clear()
