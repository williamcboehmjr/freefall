"""Fast native Windows app/folder focuser and launcher for `open "<target>"`."""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import ctypes.wintypes
    import winreg
    import win32con
    import win32gui
    import win32process
    try:
        import win32api
    except Exception:  # pragma: no cover
        win32api = None  # type: ignore[assignment]
else:
    winreg = None  # type: ignore[assignment]
    win32con = None  # type: ignore[assignment]
    win32gui = None  # type: ignore[assignment]
    win32process = None  # type: ignore[assignment]
    win32api = None  # type: ignore[assignment]

from freefall.capture.displays import display_at, list_displays
from freefall.types import DisplayGeometry

_ALIASES: dict[str, tuple[str, ...]] = {
    "chrome": ("chrome", "google chrome"),
    "google chrome": ("chrome", "google chrome"),
    "edge": ("msedge", "microsoft edge", "edge"),
    "microsoft edge": ("msedge", "microsoft edge"),
    "brave": ("brave", "brave browser"),
    "brave browser": ("brave", "brave browser"),
    "firefox": ("firefox", "mozilla firefox"),
    "vscode": ("code", "visual studio code"),
    "vs code": ("code", "visual studio code"),
    "code": ("code", "visual studio code"),
    "notepad": ("notepad",),
    "explorer": ("explorer", "file explorer"),
    "file explorer": ("explorer", "file explorer"),
    "settings": ("systemsettings", "settings"),
    "terminal": ("windowsterminal", "wt", "windows terminal", "powershell"),
    "powershell": ("powershell", "pwsh", "windowsterminal"),
    "calculator": ("calculator", "calc", "calculatorapp"),
    "calc": ("calculator", "calc", "calculatorapp"),
    "spotify": ("spotify",),
    "discord": ("discord",),
    "slack": ("slack",),
    "teams": ("ms-teams", "teams", "microsoft teams"),
    "word": ("winword", "word", "microsoft word"),
    "excel": ("excel", "microsoft excel"),
    "paint": ("mspaint", "paint"),
    "antigravity": ("antigravity",),
}

_EXE_MAP: dict[str, str] = {
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "edge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "brave": "brave.exe",
    "brave browser": "brave.exe",
    "firefox": "firefox.exe",
    "vscode": "Code.exe",
    "vs code": "Code.exe",
    "code": "Code.exe",
    "notepad": "notepad.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "terminal": "wt.exe",
    "powershell": "pwsh.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "spotify": "Spotify.exe",
    "discord": "Discord.exe",
    "slack": "slack.exe",
    "word": "WINWORD.EXE",
    "excel": "EXCEL.EXE",
    "paint": "mspaint.exe",
}

_FOLDER_NAMES = {"downloads", "desktop", "documents", "pictures", "music", "videos"}
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _proc_exe_stem(pid: int) -> str:
    try:
        h = ctypes.windll.kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(520)
            size = ctypes.wintypes.DWORD(len(buf))
            ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
            if ok and buf.value:
                return Path(buf.value).stem.lower()
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        pass
    return ""


def _bring_to_front(hwnd: int) -> None:
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    try:
        win32gui.SetForegroundWindow(hwnd)
        return
    except Exception:
        pass
    # Fallback when another process holds the Windows foreground lock
    try:
        fg = win32gui.GetForegroundWindow()
        fg_tid = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(ctypes.windll.user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
        finally:
            if attached:
                ctypes.windll.user32.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        pass


def display_for_hwnd(hwnd: int) -> DisplayGeometry | None:
    """Return the DisplayGeometry covering the center (or largest overlap) of `hwnd`."""
    if not hwnd:
        return None
    try:
        l, t, r, b = win32gui.GetWindowRect(hwnd)
    except Exception:
        return None
    displays = list_displays()
    if not displays:
        return None
    cx, cy = (l + r) / 2.0, (t + b) / 2.0
    if d := display_at(cx, cy, displays):
        return d
    # Fallback: largest intersection area across monitors (handles maximized borders)
    best_d, best_area = None, 0.0
    for d in displays:
        ix = max(0.0, min(float(r), d.x + d.width_pt) - max(float(l), d.x))
        iy = max(0.0, min(float(b), d.y + d.height_pt) - max(float(t), d.y))
        if ix * iy > best_area:
            best_area = ix * iy
            best_d = d
    return best_d


_IGNORE_WINDOW_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})
_PREFERRED_CALLOUT_STEMS = ("chrome", "msedge", "firefox", "brave", "opera", "code", "cursor")


def foreground_window_rect() -> tuple[int, str, tuple[int, int, int, int] | None, DisplayGeometry | None]:
    """Return (hwnd, title, (l, t, r, b), DisplayGeometry) for the active non-Freefall window."""
    own_pid = os.getpid()
    try:
        fg = int(win32gui.GetForegroundWindow() or 0)
        if fg and win32gui.IsWindowVisible(fg) and not win32gui.IsIconic(fg):
            _, pid = win32process.GetWindowThreadProcessId(fg)
            cls = (win32gui.GetClassName(fg) or "").strip()
            title = (win32gui.GetWindowText(fg) or "").strip()
            if pid != own_pid and title and cls not in _IGNORE_WINDOW_CLASSES:
                ex_style = win32gui.GetWindowLong(fg, win32con.GWL_EXSTYLE)
                if not (ex_style & win32con.WS_EX_TOOLWINDOW):
                    l, t, r, b = win32gui.GetWindowRect(fg)
                    if (r - l) >= 160 and (b - t) >= 120:
                        return fg, title, (l, t, r, b), display_for_hwnd(fg)
    except Exception:
        pass

    # Fallback when Freefall itself is focused: pick top-Z non-Freefall window (preferring browsers/editors)
    candidates: list[tuple[int, int, int, str, tuple[int, int, int, int], DisplayGeometry | None]] = []

    def _enum(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return True
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & win32con.WS_EX_TOOLWINDOW:
            return True
        cls = (win32gui.GetClassName(hwnd) or "").strip()
        if cls in _IGNORE_WINDOW_CLASSES:
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return True
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid == own_pid:
                return True
            l, t, r, b = win32gui.GetWindowRect(hwnd)
        except Exception:
            return True
        if (r - l) < 160 or (b - t) < 120:
            return True
        stem = _proc_exe_stem(pid)
        pref = 0 if stem in _PREFERRED_CALLOUT_STEMS else 1
        candidates.append((pref, len(candidates), hwnd, title, (l, t, r, b), display_for_hwnd(hwnd)))
        return True

    try:
        win32gui.EnumWindows(_enum, None)
    except Exception:
        pass
    if not candidates:
        return 0, "", None, None
    candidates.sort(key=lambda c: (c[0], c[1]))
    _pref, _idx, hwnd, title, rect, disp = candidates[0]
    return hwnd, title, rect, disp


def choose_callout_anchor(
    card_w: int,
    card_h: int,
    target_xy: tuple[float, float] | None = None,
    window_rect: tuple[int, int, int, int] | None = None,
    display: DisplayGeometry | None = None,
) -> tuple[int, int, tuple[float, float] | None]:
    """Compute (card_x, card_y, pointer_xy) on the target monitor, placed right beside target/window."""
    displays = list_displays()
    disp = display
    if disp is None and target_xy is not None and displays:
        disp = display_at(target_xy[0], target_xy[1], displays)
    if disp is None and displays:
        disp = next((d for d in displays if d.is_main), displays[0])
    if disp is None:
        return 60, 72, target_xy

    mon_l = int(round(disp.x))
    mon_t = int(round(disp.y))
    mon_w = int(round(disp.width_pt))
    mon_r = mon_l + mon_w
    mon_b = mon_t + int(round(disp.height_pt))

    def _clamp_x(val: int) -> int:
        hi = max(mon_l + 16, mon_r - card_w - 16)
        return max(mon_l + 16, min(int(val), hi))

    def _clamp_y(val: int) -> int:
        hi = max(mon_t + 16, mon_b - card_h - 54)
        return max(mon_t + 16, min(int(val), hi))

    pointer_xy: tuple[float, float] | None = None
    if target_xy is not None:
        tx, ty = float(target_xy[0]), float(target_xy[1])
        px = int(round(tx + 30.0))
        if px + card_w > mon_r - 12:
            px = int(round(tx - card_w - 30.0))
        py = int(round(ty - 32.0))
        pointer_xy = (tx, ty)
    else:
        # Predictable bottom-center HUD zone above the taskbar/dock (never covers tabs, address bar, or side panel)
        px = mon_l + (mon_w - card_w) // 2
        py = mon_b - card_h - 68
        pointer_xy = None

    return _clamp_x(px), _clamp_y(py), pointer_xy


def _win32_monitor_devices() -> dict[tuple[int, int, int, int], dict[str, str]]:
    """Map monitor rect -> {device_name, monitor_name} via Win32 EnumDisplayMonitors/Devices."""
    out: dict[tuple[int, int, int, int], dict[str, str]] = {}
    if win32api is None:
        return out
    try:
        for hmon, _hdc, _rect in win32api.EnumDisplayMonitors(None, None):
            info = win32api.GetMonitorInfo(hmon)
            mon = tuple(int(v) for v in info.get("Monitor", (0, 0, 0, 0)))
            dev = str(info.get("Device") or "").strip()
            mon_name = ""
            if dev:
                try:
                    d0 = win32api.EnumDisplayDevices(dev, 0)
                    mon_name = str(getattr(d0, "DeviceString", "") or "").strip()
                except Exception:
                    mon_name = ""
            out[mon] = {"device_name": dev, "monitor_name": mon_name}
    except Exception:
        pass
    return out


def get_monitor_layout() -> list[dict[str, Any]]:
    """Return all monitors ordered spatially (left->right or top->bottom) with real-world labels."""
    displays = list_displays()
    if not displays:
        return []
    devs = _win32_monitor_devices()

    xs = [float(d.x) for d in displays]
    ys = [float(d.y) for d in displays]
    x_span = max(xs) - min(xs)
    y_span = max(ys) - min(ys)
    vertical = y_span > x_span

    if vertical:
        ordered = sorted(
            enumerate(displays, 1),
            key=lambda pair: (float(pair[1].y), float(pair[1].x), pair[0]),
        )
    else:
        ordered = sorted(
            enumerate(displays, 1),
            key=lambda pair: (float(pair[1].x), float(pair[1].y), pair[0]),
        )

    n = len(ordered)
    if n == 1:
        positions = ["main"]
    elif vertical:
        if n == 2:
            positions = ["top", "bottom"]
        elif n == 3:
            positions = ["top", "middle", "bottom"]
        else:
            positions = ["top"] + [f"middle-{i}" for i in range(2, n)] + ["bottom"]
    else:
        if n == 2:
            positions = ["left", "right"]
        elif n == 3:
            positions = ["left", "middle", "right"]
        else:
            positions = ["left"] + [f"middle-{i}" for i in range(2, n)] + ["right"]

    layout: list[dict[str, Any]] = []
    for pos, (freefall_idx, d) in zip(positions, ordered):
        x0, y0 = int(round(d.x)), int(round(d.y))
        w0, h0 = int(round(d.width_pt)), int(round(d.height_pt))
        dev_info = devs.get((x0, y0, x0 + w0, y0 + h0), {})
        if not dev_info and devs:
            # Match closest origin if DPI rounding differs slightly
            for (ml, mt, _mr, _mb), dv in devs.items():
                if abs(ml - x0) <= 8 and abs(mt - y0) <= 8:
                    dev_info = dv
                    break
        aliases: set[str] = {
            pos,
            f"{pos} screen",
            f"{pos} monitor",
            f"{pos} display",
            f"display {freefall_idx}",
            f"monitor {freefall_idx}",
            f"screen {freefall_idx}",
        }
        if pos == "middle":
            aliases.update({"center", "centre", "center screen", "centre screen", "center monitor", "center display"})
        if d.is_main:
            aliases.update({"main", "primary", "main screen", "primary screen", "main monitor", "primary monitor"})

        main_tag = "Main, " if d.is_main else ""
        title_pos = f"{pos.replace('-', ' ').title()} screen" if pos != "main" else "Main screen"
        label = f"{title_pos} ({main_tag}Display {freefall_idx}, {w0}x{h0})"
        layout.append(
            {
                "index": freefall_idx,
                "display_id": int(d.display_id),
                "display": d,
                "position": pos,
                "x": x0,
                "y": y0,
                "width_pt": w0,
                "height_pt": h0,
                "scale": float(d.scale),
                "is_main": bool(d.is_main),
                "device_name": dev_info.get("device_name", ""),
                "monitor_name": dev_info.get("monitor_name", ""),
                "label": label,
                "aliases": aliases,
            }
        )
    return layout


_NUM_SCREEN_RE = re.compile(r"\b(?:display|monitor|screen)\s*#?\s*(\d+)\b", re.IGNORECASE)
_POS_SCREEN_RE = re.compile(
    r"\b(leftmost|left|middle|center|centre|rightmost|right|main|primary|top|upper|bottom|lower)\s+"
    r"(?:screen|monitor|display)\b",
    re.IGNORECASE,
)


def resolve_display_by_name(text: str) -> tuple[DisplayGeometry, dict[str, Any]] | None:
    """Resolve natural-language screen references ('left screen', 'middle', 'display 3') to DisplayGeometry."""
    clean = (text or "").strip().lower()
    if not clean:
        return None
    layout = get_monitor_layout()
    if not layout:
        return None

    # 1. Explicit numbered reference: "display 2", "monitor 3", "screen 1"
    if m_num := _NUM_SCREEN_RE.search(clean):
        idx = int(m_num.group(1))
        for item in layout:
            if item["index"] == idx:
                return item["display"], item

    # 2. Explicit spatial phrase: "left screen", "middle monitor", "right display", "main screen"
    if m_pos := _POS_SCREEN_RE.search(clean):
        tok = m_pos.group(1).lower()
        norm = {
            "leftmost": "left",
            "rightmost": "right",
            "center": "middle",
            "centre": "middle",
            "upper": "top",
            "lower": "bottom",
        }.get(tok, tok)
        for item in layout:
            if item["position"] == norm or norm in item["aliases"]:
                return item["display"], item
            if norm in ("main", "primary") and item["is_main"]:
                return item["display"], item

    # 3. Bare single-word spatial command: "left", "middle", "center", "right", "main"
    bare = re.fullmatch(r"\s*(left|middle|center|centre|right|main|primary|top|bottom|1|2|3)\s*", clean)
    if bare:
        tok = {"center": "middle", "centre": "middle", "primary": "main"}.get(bare.group(1), bare.group(1))
        for item in layout:
            if item["position"] == tok or str(item["index"]) == tok or (tok == "main" and item["is_main"]):
                return item["display"], item

    return None


def foreground_display() -> tuple[int, str, DisplayGeometry | None]:
    """Return (hwnd, title, DisplayGeometry) of the active non-Freefall foreground window."""
    try:
        fg = int(win32gui.GetForegroundWindow() or 0)
        if not fg or not win32gui.IsWindowVisible(fg):
            return 0, "", None
        _, pid = win32process.GetWindowThreadProcessId(fg)
        if pid == os.getpid():
            return 0, "", None
        title = (win32gui.GetWindowText(fg) or "").strip()
        return fg, title, display_for_hwnd(fg)
    except Exception:
        return 0, "", None


def describe_open_windows(max_chars: int = 800) -> str:
    """Summarize visible windows across all monitors using real-world spatial monitor names."""
    own_pid = os.getpid()
    layout = get_monitor_layout()
    id_to_tag = {
        int(m["display_id"]): (
            f"{m['position'].title()} screen (Display {m['index']}"
            + (", main)" if m["is_main"] else ")")
        )
        for m in layout
    }
    rows: list[str] = []

    def _enum(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & win32con.WS_EX_TOOLWINDOW:
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return True
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid == own_pid:
                return True
            l, t, r, b = win32gui.GetWindowRect(hwnd)
        except Exception:
            return True
        if win32gui.IsIconic(hwnd):
            rows.append(f"[minimized] {title[:45]}")
            return True
        if (r - l) < 120 or (b - t) < 80:
            return True
        d = display_for_hwnd(hwnd)
        tag = id_to_tag.get(d.display_id, f"Display {d.display_id}") if d else "Screen"
        rows.append(f"{tag}: {title[:55]}")
        return True

    try:
        win32gui.EnumWindows(_enum, None)
    except Exception:
        pass
    out = "Open windows across monitors: " + ("; ".join(rows[:14]) if rows else "(none)")
    return out[:max_chars]


def find_browser_hwnd(terms: tuple[str, ...]) -> tuple[int, str]:
    """Return top-Z visible browser (hwnd, title) matching `terms` without stealing focus."""
    if sys.platform != "win32" or win32gui is None:
        return 0, ""
    own_pid = os.getpid()
    matches: list[tuple[int, int, str]] = []
    norm_terms = tuple(t.lower() for t in terms if t)

    def _enum(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & win32con.WS_EX_TOOLWINDOW:
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return True
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid == own_pid:
                return True
            l, t, r, b = win32gui.GetWindowRect(hwnd)
        except Exception:
            return True
        if (r - l) < 80 or (b - t) < 60:
            return True

        stem = _proc_exe_stem(pid)
        t_low = title.lower()
        is_browser_chrome = "chrome" in norm_terms and "remote desktop" not in " ".join(norm_terms)
        if is_browser_chrome:
            if "google chrome" in t_low:
                matches.append((0, hwnd, title))
            return True
        is_browser_edge = "msedge" in norm_terms
        if is_browser_edge and stem == "msedge" and "edge" not in t_low:
            return True

        for idx, term in enumerate(norm_terms):
            if stem == term:
                matches.append((idx, hwnd, title))
                return True
            if term in t_low:
                matches.append((10 + idx, hwnd, title))
                return True
        return True

    try:
        win32gui.EnumWindows(_enum, None)
    except Exception:
        pass
    if not matches:
        return 0, ""
    matches.sort(key=lambda item: item[0])
    _, hwnd, title = matches[0]
    return int(hwnd), title


def _focus_existing_window(terms: tuple[str, ...]) -> tuple[bool, str, int]:
    own_pid = os.getpid()
    matches: list[tuple[int, int, str]] = []  # (priority, hwnd, title)

    def _enum(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & win32con.WS_EX_TOOLWINDOW:
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return True
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            return True
        if pid == own_pid:
            return True
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
        except Exception:
            return True
        if (r - l) < 80 or (b - t) < 60:
            return True

        stem = _proc_exe_stem(pid)
        t_low = title.lower()
        # Never confuse Chrome/Edge PWAs (e.g. Muse, Chrome Remote Desktop) with the main browser window
        is_browser_chrome = "chrome" in terms and "remote desktop" not in " ".join(terms)
        if is_browser_chrome:
            if "google chrome" in t_low:
                matches.append((0, hwnd, title))
            return True
        is_browser_edge = "msedge" in terms
        if is_browser_edge and stem == "msedge" and "edge" not in t_low:
            return True

        for idx, term in enumerate(terms):
            if stem == term:
                matches.append((idx, hwnd, title))
                return True
            if term in t_low:
                matches.append((10 + idx, hwnd, title))
                return True
        return True

    try:
        win32gui.EnumWindows(_enum, None)
    except Exception:
        pass

    if not matches:
        return False, "", 0
    matches.sort(key=lambda item: item[0])
    _, hwnd, title = matches[0]
    _bring_to_front(hwnd)
    return True, f"focused {title[:60]}", int(hwnd)


def _find_app_path_exe(exe_name: str) -> str:
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        subkey = rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
        try:
            with winreg.OpenKey(root, subkey) as k:
                val, _ = winreg.QueryValueEx(k, None)
                if isinstance(val, str):
                    cleaned = val.strip().strip('"')
                    if cleaned and Path(cleaned).exists():
                        return cleaned
        except OSError:
            continue
    return ""


def _find_start_menu_shortcut(terms: tuple[str, ...]) -> Path | None:
    roots = [
        Path(os.environ.get("ProgramData", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
        Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
    ]
    candidates: list[tuple[int, Path]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for lnk in root.rglob("*.lnk"):
            stem = lnk.stem.lower()
            for idx, term in enumerate(terms):
                if stem == term:
                    return lnk
                if term in stem:
                    candidates.append((idx + len(stem), lnk))
                    break
    if candidates:
        candidates.sort(key=lambda c: c[0])
        return candidates[0][1]
    return None


_WEB_URL_RE = re.compile(
    r"^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/\S*)?$",
    re.I,
)
_WEB_TLDS = {
    "com", "org", "net", "io", "ai", "gov", "edu", "co", "app", "dev",
    "me", "tv", "us", "uk", "ca", "gg", "xyz",
}
_BLOCKED_FILE_EXTS = {
    "exe", "lnk", "py", "pyw", "txt", "md", "json", "toml", "yaml", "yml",
    "ps1", "bat", "cmd", "sh", "dll", "sys", "msi", "zip", "pdf", "png", "jpg",
}


def _normalize_url_target(raw: str) -> str | None:
    """Return an https:// or http:// URL when `raw` looks like a web URL or bare domain."""
    s = str(raw or "").strip().strip('"').strip("'").strip()
    if not s or " " in s or "\\" in s:
        return None
    low = s.lower()
    if low.startswith(("https://", "http://")):
        return s
    if low.startswith("www."):
        return f"https://{s}"
    if not _WEB_URL_RE.match(s):
        return None
    host = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].split(":", 1)[0]
    tld = host.rsplit(".", 1)[-1].lower() if "." in host else ""
    if tld in _BLOCKED_FILE_EXTS or tld not in _WEB_TLDS:
        return None
    return f"https://{s}"


def open_target_with_hwnd(name: str) -> tuple[bool, str, int]:
    """Focus an existing window or launch a URL, app, or folder natively and return (ok, msg, hwnd)."""
    raw = str(name or "").strip().strip('"').strip("'").strip()
    if not raw:
        return False, "empty open target", 0

    def _wait_fg_hwnd(target_terms: tuple[str, ...]) -> int:
        if sys.platform != "win32":
            return 0
        for _ in range(8):
            time.sleep(0.18)
            _, _, _ = foreground_display()
            ok2, _, h2 = _focus_existing_window(target_terms)
            if ok2 and h2:
                return h2
        return int(win32gui.GetForegroundWindow() or 0)

    # 0. Direct URL launch (skips clicking browser address bar under RDP / remote / local VLMs)
    if url := _normalize_url_target(raw):
        if sys.platform == "darwin":
            subprocess.Popen(["open", url], close_fds=True)
            return True, f"opened URL {url}", 0
        os.startfile(url)
        hwnd = _wait_fg_hwnd(("chrome", "edge", "firefox", "brave"))
        return True, f"opened URL {url}", hwnd

    if sys.platform == "darwin":
        subprocess.Popen(["open", "-a", raw], close_fds=True)
        return True, f"launched {raw}", 0

    low = raw.lower()
    terms = _ALIASES.get(low, (low,))

    # 1. Focus already-running window first (<15 ms)
    focused, focus_msg, hwnd = _focus_existing_window(terms)
    if focused:
        return True, focus_msg, hwnd

    # 2. Well-known user folders or direct filesystem path
    if low in _FOLDER_NAMES:
        folder = Path.home() / low.capitalize()
        if folder.is_dir():
            os.startfile(str(folder))
            return True, f"opened folder {folder}", _wait_fg_hwnd(terms)
    if os.path.exists(raw):
        os.startfile(raw)
        return True, f"opened {raw}", _wait_fg_hwnd(terms)

    # 3. Settings URI
    if low in ("settings", "windows settings", "system settings"):
        os.startfile("ms-settings:")
        return True, "opened Windows Settings", _wait_fg_hwnd(terms)

    # 4. Registry App Paths
    exe_candidate = _EXE_MAP.get(low, low if low.endswith(".exe") else f"{low}.exe")
    app_exe = _find_app_path_exe(exe_candidate)
    if app_exe:
        subprocess.Popen([app_exe], close_fds=True)
        return True, f"launched {Path(app_exe).name}", _wait_fg_hwnd(terms)

    # 5. Start Menu shortcut (.lnk)
    lnk = _find_start_menu_shortcut(terms)
    if lnk is not None:
        os.startfile(str(lnk))
        return True, f"launched {lnk.stem}", _wait_fg_hwnd(terms)

    # 6. PATH lookup
    which_exe = shutil.which(exe_candidate) or shutil.which(low)
    if which_exe:
        subprocess.Popen([which_exe], close_fds=True)
        return True, f"launched {Path(which_exe).name}", _wait_fg_hwnd(terms)

    return False, f"could not find app or folder '{raw}'", 0


def open_target(name: str) -> tuple[bool, str]:
    """Focus an existing window or launch a Windows app/folder natively in milliseconds."""
    ok, msg, _ = open_target_with_hwnd(name)
    return ok, msg


if sys.platform == "darwin":
    from .mac_open import (  # type: ignore[assignment]  # noqa: F401,E402
        choose_callout_anchor,
        describe_open_windows,
        display_for_hwnd,
        foreground_display,
        foreground_window_rect,
        get_monitor_layout,
        open_target,
        open_target_with_hwnd,
        resolve_display_by_name,
    )
