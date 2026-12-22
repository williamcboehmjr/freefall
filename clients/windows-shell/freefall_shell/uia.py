"""Fast local Windows UI Automation (UIA) element extraction for zero-latency grounding."""

from __future__ import annotations

import concurrent.futures
import ctypes
import os
import queue
import sys
import threading
import time
from typing import Any

if sys.platform == "win32":
    import ctypes.wintypes
    import win32con
    import win32gui
    import win32process
else:
    win32con = None  # type: ignore[assignment]
    win32gui = None  # type: ignore[assignment]
    win32process = None  # type: ignore[assignment]

from freefall.types import DisplayGeometry, Frame

# Freefall AXRole strings recognized by freefall.live.resolve (TEXT_ROLES, BUTTON_ROLES, ROLE_WORDS, INTERACTIVE)
_CONTROL_TYPE_TO_AX: dict[int, str] = {
    50000: "AXButton",  # UIA_ButtonControlTypeId
    50002: "AXCheckBox",  # UIA_CheckBoxControlTypeId
    50003: "AXComboBox",  # UIA_ComboBoxControlTypeId
    50004: "AXTextField",  # UIA_EditControlTypeId
    50005: "AXLink",  # UIA_HyperlinkControlTypeId
    50006: "AXImage",  # UIA_ImageControlTypeId
    50007: "AXRow",  # UIA_ListItemControlTypeId
    50008: "AXList",  # UIA_ListControlTypeId
    50009: "AXMenu",  # UIA_MenuControlTypeId
    50010: "AXMenuBarItem",  # UIA_MenuBarControlTypeId
    50011: "AXMenuItem",  # UIA_MenuItemControlTypeId
    50013: "AXRadioButton",  # UIA_RadioButtonControlTypeId
    50015: "AXSlider",  # UIA_SliderControlTypeId
    50018: "AXTabGroup",  # UIA_TabControlTypeId
    50019: "AXTab",  # UIA_TabItemControlTypeId
    50020: "AXStaticText",  # UIA_TextControlTypeId
    50021: "AXToolbar",  # UIA_ToolBarControlTypeId
    50024: "AXOutlineRow",  # UIA_TreeItemControlTypeId
    50029: "AXRow",  # UIA_DataItemControlTypeId
    50031: "AXButton",  # UIA_SplitButtonControlTypeId
}

_LOW_PRIORITY_ROLES = {"AXStaticText", "AXImage", "AXList", "AXToolbar", "AXTabGroup"}
_DWMWA_CLOAKED = 14
_MAX_ELEMENTS = 300
_TTL_S = 0.25


def _is_cloaked(hwnd: int) -> bool:
    try:
        cloaked = ctypes.c_int(0)
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.wintypes.HWND(hwnd),
            ctypes.c_uint(_DWMWA_CLOAKED),
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def _intersects_display(rect: tuple[int, int, int, int], dx: float, dy: float, dw: float, dh: float) -> bool:
    l, t, r, b = rect
    if r - l < 40 or b - t < 40:
        return False
    ix = max(0.0, min(float(r), dx + dw) - max(float(l), dx))
    iy = max(0.0, min(float(b), dy + dh) - max(float(t), dy))
    return ix > 40.0 and iy > 40.0


def _pick_target_hwnd(disp_x: float, disp_y: float, disp_w: float, disp_h: float) -> int:
    """Return the active foreground or topmost visible non-Freefall window on the target display."""
    own_pid = os.getpid()

    def _valid(hwnd: int) -> bool:
        if not hwnd or not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return False
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            return False
        if pid == own_pid:
            return False
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & win32con.WS_EX_TOOLWINDOW:
            return False
        if _is_cloaked(hwnd):
            return False
        try:
            rect = win32gui.GetWindowRect(hwnd)
        except Exception:
            return False
        return _intersects_display(rect, disp_x, disp_y, disp_w, disp_h)

    fg = win32gui.GetForegroundWindow()
    if _valid(fg):
        return int(fg)

    found = 0

    def _enum_cb(hwnd: int, _extra: Any) -> bool:
        nonlocal found
        if _valid(hwnd):
            found = int(hwnd)
            return False
        return True

    try:
        win32gui.EnumWindows(_enum_cb, None)
    except Exception:
        pass
    return found


class WindowsUIAProvider:
    """Thread-safe COM STA worker extracting visible UIA elements in ~10–40 ms per window."""

    def __init__(self, timeout_s: float = 0.8) -> None:
        self._timeout_s = float(timeout_s)
        self._jobs: queue.Queue[tuple[int, concurrent.futures.Future[list[dict] | None]] | None] = queue.Queue()
        self._cache_lock = threading.Lock()
        self._cache_key: tuple[int, int, int] | None = None
        self._cache_t = 0.0
        self._cache_raw: list[dict] | None = None
        self._ready = threading.Event()
        self._init_error: str = ""
        self._thread = threading.Thread(target=self._sta_loop, name="FreefallUIA", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def invalidate(self) -> None:
        with self._cache_lock:
            self._cache_key = None
            self._cache_raw = None
            self._cache_t = 0.0

    def close(self) -> None:
        try:
            self._jobs.put_nowait(None)
        except queue.Full:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def query(self, frame: Frame | None, fallback_display: DisplayGeometry | None = None) -> list[dict] | None:
        """Query visible controls on the target window, mapped into `frame` pixel coordinates."""
        if frame is None or self._init_error:
            return None
        disp = frame.display or fallback_display
        if disp is None or disp.width_pt <= 0 or disp.height_pt <= 0:
            return None

        hwnd = _pick_target_hwnd(disp.x, disp.y, disp.width_pt, disp.height_pt)
        if not hwnd:
            return None

        key = (hwnd, int(frame.width), int(frame.height))
        now = time.monotonic()
        with self._cache_lock:
            if self._cache_key == key and (now - self._cache_t) <= _TTL_S and self._cache_raw is not None:
                return list(self._cache_raw)

        fut: concurrent.futures.Future[list[dict] | None] = concurrent.futures.Future()
        self._jobs.put((hwnd, fut))
        try:
            raw_els = fut.result(timeout=self._timeout_s)
        except Exception:
            return None
        if raw_els is None:
            return None

        sx = float(frame.width) / float(disp.width_pt)
        sy = float(frame.height) / float(disp.height_pt)
        dx = float(disp.x)
        dy = float(disp.y)

        mapped: list[dict] = []
        low_prio: list[dict] = []
        fw, fh = float(frame.width), float(frame.height)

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
                "label": "",
                "placeholder": "",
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

        # Keep interactive controls first so high-element documents never evict toolbar/buttons.
        out = (mapped + low_prio)[:_MAX_ELEMENTS]
        with self._cache_lock:
            self._cache_key = key
            self._cache_t = time.monotonic()
            self._cache_raw = out
        return list(out)

    def _sta_loop(self) -> None:
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        uia = None
        cache_req = None
        cond = None
        mod = None
        try:
            mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(mod.CUIAutomation, interface=mod.IUIAutomation)
            cache_req = uia.CreateCacheRequest()
            cache_req.TreeScope = mod.TreeScope_Element
            for prop in (
                mod.UIA_NamePropertyId,
                mod.UIA_ControlTypePropertyId,
                mod.UIA_BoundingRectanglePropertyId,
                mod.UIA_AutomationIdPropertyId,
                mod.UIA_IsOffscreenPropertyId,
                mod.UIA_IsEnabledPropertyId,
                mod.UIA_ValueValuePropertyId,
            ):
                cache_req.AddProperty(prop)
            cond = uia.CreateAndCondition(
                uia.CreatePropertyCondition(mod.UIA_IsControlElementPropertyId, True),
                uia.CreatePropertyCondition(mod.UIA_IsOffscreenPropertyId, False),
            )
        except Exception as exc:
            self._init_error = f"{type(exc).__name__}: {exc}"
        finally:
            self._ready.set()

        try:
            while True:
                job = self._jobs.get()
                if job is None:
                    break
                hwnd, fut = job
                if fut.cancelled():
                    continue
                try:
                    if self._init_error or uia is None or mod is None:
                        fut.set_result(None)
                        continue
                    raw = self._extract_hwnd(uia, mod, cond, cache_req, hwnd)
                    fut.set_result(raw)
                except Exception:
                    if not fut.done():
                        fut.set_result(None)
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass

    @staticmethod
    def _extract_hwnd(uia: Any, mod: Any, cond: Any, cache_req: Any, hwnd: int) -> list[dict] | None:
        root = uia.ElementFromHandle(hwnd)
        if root is None:
            return None
        arr = root.FindAllBuildCache(mod.TreeScope_Subtree, cond, cache_req)
        if arr is None:
            return None
        count = int(arr.Length)
        val_prop = mod.UIA_ValueValuePropertyId
        out: list[dict] = []
        # Scan a generous upper bound in single COM loop (~0.02 ms/item)
        limit = min(count, 1200)
        for i in range(limit):
            el = arr.GetElement(i)
            try:
                ctype = int(el.CachedControlType)
                role = _CONTROL_TYPE_TO_AX.get(ctype)
                if role is None:
                    continue
                if not el.CachedIsEnabled:
                    continue
                rect = el.CachedBoundingRectangle
                l, t, r, b = float(rect.left), float(rect.top), float(rect.right), float(rect.bottom)
                if r - l < 4.0 or b - t < 4.0:
                    continue
                title = str(el.CachedName or "").strip()
                auto_id = str(el.CachedAutomationId or "").strip()
                raw_val = ""
                try:
                    v = el.GetCachedPropertyValue(val_prop)
                    if isinstance(v, str):
                        raw_val = v.strip()[:120]
                except Exception:
                    pass
                if not title and not auto_id and not raw_val:
                    continue
                out.append(
                    {
                        "role": role,
                        "title": title[:160],
                        "id": auto_id[:120],
                        "value": raw_val,
                        "rect": (l, t, r, b),
                    }
                )
            except Exception:
                continue
        return out


if sys.platform == "darwin":
    from .mac_ax import MacOSAXProvider as WindowsUIAProvider  # type: ignore[assignment]  # noqa: F401,E402
