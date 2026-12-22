"""Fast local macOS Accessibility (AXUIElement) element extraction for zero-latency grounding.

Mirrors the exact public API of `uia.WindowsUIAProvider` so `FastResolver` and
`FreefallLiveAgent` work seamlessly on macOS.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Any

from freefall.types import DisplayGeometry, Frame

# Interactive roles prioritized over static/container roles
_KEEP_ROLES = frozenset(
    {
        "AXButton",
        "AXCheckBox",
        "AXComboBox",
        "AXTextField",
        "AXTextArea",
        "AXLink",
        "AXImage",
        "AXRow",
        "AXList",
        "AXMenu",
        "AXMenuBarItem",
        "AXMenuItem",
        "AXMenuButton",
        "AXPopUpButton",
        "AXRadioButton",
        "AXSlider",
        "AXTabGroup",
        "AXTab",
        "AXStaticText",
        "AXToolbar",
        "AXOutlineRow",
        "AXDisclosureTriangle",
        "AXIncrementor",
    }
)

_LOW_PRIORITY_ROLES = frozenset({"AXStaticText", "AXImage", "AXList", "AXToolbar", "AXTabGroup"})
_MAX_ELEMENTS = 300
_MAX_VISITED = 900
_MAX_DEPTH = 14
_TTL_S = 0.25


def _ax_attr(AS: Any, elem: Any, attr: str) -> Any:
    try:
        err, val = AS.AXUIElementCopyAttributeValue(elem, attr, None)
        if err == 0:
            return val
    except Exception:
        pass
    return None


def _ax_point(AS: Any, val: Any) -> tuple[float, float] | None:
    if val is None:
        return None
    try:
        ok, pt = AS.AXValueGetValue(val, AS.kAXValueCGPointType, None)
        if ok and pt is not None:
            return float(pt.x), float(pt.y)
    except Exception:
        pass
    return None


def _ax_size(AS: Any, val: Any) -> tuple[float, float] | None:
    if val is None:
        return None
    try:
        ok, sz = AS.AXValueGetValue(val, AS.kAXValueCGSizeType, None)
        if ok and sz is not None:
            return float(sz.width), float(sz.height)
    except Exception:
        pass
    return None


def _intersects_display(rect: tuple[float, float, float, float], dx: float, dy: float, dw: float, dh: float) -> bool:
    l, t, r, b = rect
    if r - l < 40 or b - t < 40:
        return False
    ix = max(0.0, min(r, dx + dw) - max(l, dx))
    iy = max(0.0, min(b, dy + dh) - max(t, dy))
    return ix > 40.0 and iy > 40.0


def _pick_target_pid(disp_x: float, disp_y: float, disp_w: float, disp_h: float) -> int:
    """Return the PID of the frontmost or topmost visible non-Freefall app on the target display."""
    own_pid = os.getpid()
    try:
        from AppKit import NSWorkspace
        import Quartz

        opts = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
        windows = list(Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID) or [])

        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        front_pid = int(front.processIdentifier()) if front is not None else 0

        if front_pid and front_pid != own_pid:
            for w in windows:
                if int(w.get("kCGWindowOwnerPID") or 0) != front_pid:
                    continue
                if int(w.get("kCGWindowLayer") or 0) != 0:
                    continue
                b = w.get("kCGWindowBounds") or {}
                x, y = float(b.get("X", 0)), float(b.get("Y", 0))
                ww, hh = float(b.get("Width", 0)), float(b.get("Height", 0))
                if _intersects_display((x, y, x + ww, y + hh), disp_x, disp_y, disp_w, disp_h):
                    return front_pid

        for w in windows:
            if int(w.get("kCGWindowLayer") or 0) != 0:
                continue
            pid = int(w.get("kCGWindowOwnerPID") or 0)
            if not pid or pid == own_pid:
                continue
            b = w.get("kCGWindowBounds") or {}
            x, y = float(b.get("X", 0)), float(b.get("Y", 0))
            ww, hh = float(b.get("Width", 0)), float(b.get("Height", 0))
            if _intersects_display((x, y, x + ww, y + hh), disp_x, disp_y, disp_w, disp_h):
                return pid
    except Exception:
        pass
    return 0


class MacOSAXProvider:
    """Thread-safe macOS Accessibility (AXUIElement) extractor matching WindowsUIAProvider."""

    def __init__(self, timeout_s: float = 0.8) -> None:
        self._timeout_s = float(timeout_s)
        self._cache_lock = threading.Lock()
        self._cache_key: tuple[int, int, int] | None = None
        self._cache_t = 0.0
        self._cache_raw: list[dict] | None = None
        self._init_error: str = ""
        try:
            import ApplicationServices  # noqa: F401
        except Exception as exc:
            self._init_error = f"{type(exc).__name__}: {exc}"

    def invalidate(self) -> None:
        with self._cache_lock:
            self._cache_key = None
            self._cache_raw = None
            self._cache_t = 0.0

    def close(self) -> None:
        self.invalidate()

    def query(self, frame: Frame | None, fallback_display: DisplayGeometry | None = None) -> list[dict] | None:
        """Query visible controls on the target window, mapped into `frame` pixel coordinates."""
        if frame is None or self._init_error:
            return None
        disp = frame.display or fallback_display
        if disp is None or disp.width_pt <= 0 or disp.height_pt <= 0:
            return None

        pid = _pick_target_pid(disp.x, disp.y, disp.width_pt, disp.height_pt)
        if not pid:
            return None

        key = (pid, int(frame.width), int(frame.height))
        now = time.monotonic()
        with self._cache_lock:
            if self._cache_key == key and (now - self._cache_t) <= _TTL_S and self._cache_raw is not None:
                return list(self._cache_raw)

        raw_els = self._extract_pid(pid, deadline=time.monotonic() + min(self._timeout_s, 0.45))
        if raw_els is None:
            return None

        sx = float(frame.width) / float(disp.width_pt)
        sy = float(frame.height) / float(disp.height_pt)
        dx = float(disp.x)
        dy = float(disp.y)
        fw, fh = float(frame.width), float(frame.height)

        mapped: list[dict] = []
        low_prio: list[dict] = []
        for item in raw_els:
            l, t, r, b = item["rect"]
            fx = (l - dx) * sx
            fy = (t - dy) * sy
            w = (r - l) * sx
            h = (b - t) * sy
            if w < 4.0 or h < 4.0:
                continue
            if fx + w <= 0.0 or fy + h <= 0.0 or fx >= fw or fy >= fh:
                continue
            cx = max(0, int(round(fx)))
            cy = max(0, int(round(fy)))
            cw = max(1, min(int(round(w)), int(fw) - cx))
            ch = max(1, min(int(round(h)), int(fh) - cy))
            entry = {
                "role": item["role"],
                "title": item["title"],
                "label": item["label"],
                "placeholder": item["placeholder"],
                "id": item["id"],
                "value": item["value"],
                "x": cx,
                "y": cy,
                "w": cw,
                "h": ch,
            }
            if item["role"] in _LOW_PRIORITY_ROLES:
                low_prio.append(entry)
            else:
                mapped.append(entry)

        out = (mapped + low_prio)[:_MAX_ELEMENTS]
        with self._cache_lock:
            self._cache_key = key
            self._cache_t = time.monotonic()
            self._cache_raw = out
        return list(out)

    @staticmethod
    def _extract_pid(pid: int, deadline: float) -> list[dict] | None:
        try:
            import ApplicationServices as AS
        except Exception:
            return None
        try:
            if not AS.AXIsProcessTrusted():
                return None
        except Exception:
            pass

        app_el = AS.AXUIElementCreateApplication(int(pid))
        if app_el is None:
            return None

        # Prefer focused window, fall back to all app windows
        roots: list[Any] = []
        focused_win = _ax_attr(AS, app_el, "AXFocusedWindow")
        if focused_win is not None:
            roots.append(focused_win)
        else:
            wins = _ax_attr(AS, app_el, "AXWindows")
            if wins:
                roots.extend(list(wins)[:2])
        if not roots:
            return None

        out: list[dict] = []
        q: deque[tuple[Any, int]] = deque((r, 0) for r in roots)
        visited = 0

        while q and visited < _MAX_VISITED and time.monotonic() < deadline:
            elem, depth = q.popleft()
            visited += 1

            role = str(_ax_attr(AS, elem, "AXRole") or "")
            if role in _KEEP_ROLES:
                enabled = _ax_attr(AS, elem, "AXEnabled")
                if enabled is not False:
                    pt = _ax_point(AS, _ax_attr(AS, elem, "AXPosition"))
                    sz = _ax_size(AS, _ax_attr(AS, elem, "AXSize"))
                    if pt and sz and sz[0] >= 4.0 and sz[1] >= 4.0:
                        title = str(_ax_attr(AS, elem, "AXTitle") or "").strip()
                        desc = str(_ax_attr(AS, elem, "AXDescription") or "").strip()
                        placeholder = str(_ax_attr(AS, elem, "AXPlaceholderValue") or "").strip()
                        ident = str(_ax_attr(AS, elem, "AXIdentifier") or "").strip()
                        subrole = str(_ax_attr(AS, elem, "AXSubrole") or "")
                        raw_val = ""
                        if subrole != "AXSecureTextField":
                            v = _ax_attr(AS, elem, "AXValue")
                            if isinstance(v, str):
                                raw_val = v.strip()[:120]
                        if title or desc or placeholder or ident or raw_val:
                            out.append(
                                {
                                    "role": "AXButton" if role in ("AXMenuButton", "AXPopUpButton") else role,
                                    "title": (title or desc)[:160],
                                    "label": desc[:120],
                                    "placeholder": placeholder[:120],
                                    "id": ident[:120],
                                    "value": raw_val,
                                    "rect": (pt[0], pt[1], pt[0] + sz[0], pt[1] + sz[1]),
                                }
                            )

            if depth < _MAX_DEPTH:
                children = _ax_attr(AS, elem, "AXChildren")
                if children:
                    for child in children:
                        q.append((child, depth + 1))

        return out
