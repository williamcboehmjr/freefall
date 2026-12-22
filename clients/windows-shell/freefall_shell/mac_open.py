"""Native macOS window inspection, multi-monitor spatial layout, and app/folder launcher.

Mirrors the public API of `win_open.py` so the rest of `freefall_shell` works
identically on macOS and Windows.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from freefall.capture.displays import display_at, list_displays
from freefall.types import DisplayGeometry

_PREFERRED_CALLOUT_APPS = (
    "google chrome",
    "safari",
    "firefox",
    "arc",
    "brave browser",
    "microsoft edge",
    "visual studio code",
    "code",
    "cursor",
)

_IGNORE_OWNERS = frozenset(
    {
        "Window Server",
        "Dock",
        "Control Center",
        "Notification Center",
        "Spotlight",
        "SystemUIServer",
        "loginwindow",
        "Wallpaper",
    }
)

_APP_ALIASES: dict[str, str] = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "browser": "Google Chrome",
    "safari": "Safari",
    "firefox": "Firefox",
    "arc": "Arc",
    "brave": "Brave Browser",
    "edge": "Microsoft Edge",
    "code": "Visual Studio Code",
    "vscode": "Visual Studio Code",
    "vs code": "Visual Studio Code",
    "cursor": "Cursor",
    "terminal": "Terminal",
    "iterm": "iTerm",
    "iterm2": "iTerm",
    "finder": "Finder",
    "files": "Finder",
    "notes": "Notes",
    "mail": "Mail",
    "messages": "Messages",
    "calendar": "Calendar",
    "reminders": "Reminders",
    "music": "Music",
    "spotify": "Spotify",
    "slack": "Slack",
    "discord": "Discord",
    "zoom": "zoom.us",
    "settings": "System Settings",
    "system settings": "System Settings",
    "preferences": "System Settings",
    "calculator": "Calculator",
    "activity monitor": "Activity Monitor",
    "preview": "Preview",
    "textedit": "TextEdit",
    "notepad": "TextEdit",
    "clock": "Clock",
}

_FOLDER_ALIASES: dict[str, Path] = {
    "downloads": Path.home() / "Downloads",
    "desktop": Path.home() / "Desktop",
    "documents": Path.home() / "Documents",
    "applications": Path("/Applications"),
    "home": Path.home(),
    "pictures": Path.home() / "Pictures",
    "movies": Path.home() / "Movies",
    "music folder": Path.home() / "Music",
}


def _cg_onscreen_windows() -> list[dict[str, Any]]:
    try:
        import Quartz

        opts = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
        raw = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID) or []
        return list(raw)
    except Exception:
        return []


def _window_rect(win: dict[str, Any]) -> tuple[int, int, int, int] | None:
    b = win.get("kCGWindowBounds")
    if not b:
        return None
    try:
        x = int(round(float(b.get("X", 0))))
        y = int(round(float(b.get("Y", 0))))
        w = int(round(float(b.get("Width", 0))))
        h = int(round(float(b.get("Height", 0))))
        if w <= 0 or h <= 0:
            return None
        return (x, y, x + w, y + h)
    except Exception:
        return None


def _display_for_rect(rect: tuple[int, int, int, int]) -> DisplayGeometry | None:
    displays = list_displays()
    if not displays:
        return None
    l, t, r, b = rect
    cx, cy = (l + r) / 2.0, (t + b) / 2.0
    if d := display_at(cx, cy, displays):
        return d
    best_d, best_area = None, 0.0
    for d in displays:
        ix = max(0.0, min(float(r), d.x + d.width_pt) - max(float(l), d.x))
        iy = max(0.0, min(float(b), d.y + d.height_pt) - max(float(t), d.y))
        if ix * iy > best_area:
            best_area = ix * iy
            best_d = d
    return best_d


def display_for_hwnd(hwnd: int) -> DisplayGeometry | None:
    """Return DisplayGeometry for a macOS CGWindowNumber (`hwnd` parameter kept for API parity)."""
    if not hwnd:
        return None
    for win in _cg_onscreen_windows():
        if int(win.get("kCGWindowNumber") or 0) == int(hwnd):
            rect = _window_rect(win)
            if rect:
                return _display_for_rect(rect)
            break
    return None


def foreground_window_rect() -> tuple[int, str, tuple[int, int, int, int] | None, DisplayGeometry | None]:
    """Return (window_id, title, (l, t, r, b), DisplayGeometry) for the active non-Freefall window."""
    own_pid = os.getpid()
    front_pid = 0
    try:
        from AppKit import NSWorkspace

        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        if front is not None:
            front_pid = int(front.processIdentifier())
    except Exception:
        pass

    windows = _cg_onscreen_windows()

    # 1. Frontmost app's main layer-0 window
    if front_pid and front_pid != own_pid:
        for win in windows:
            if int(win.get("kCGWindowOwnerPID") or 0) != front_pid:
                continue
            if int(win.get("kCGWindowLayer") or 0) != 0:
                continue
            owner = str(win.get("kCGWindowOwnerName") or "").strip()
            if owner in _IGNORE_OWNERS:
                continue
            rect = _window_rect(win)
            if not rect or (rect[2] - rect[0]) < 160 or (rect[3] - rect[1]) < 120:
                continue
            name = str(win.get("kCGWindowName") or "").strip()
            title = f"{owner} — {name}" if name else owner
            wid = int(win.get("kCGWindowNumber") or 0)
            return wid, title, rect, _display_for_rect(rect)

    # 2. Fallback when Freefall itself is focused: topmost normal window (preferring browsers/editors)
    candidates: list[tuple[int, int, int, str, tuple[int, int, int, int], DisplayGeometry | None]] = []
    for win in windows:
        if int(win.get("kCGWindowLayer") or 0) != 0:
            continue
        pid = int(win.get("kCGWindowOwnerPID") or 0)
        if pid == own_pid:
            continue
        owner = str(win.get("kCGWindowOwnerName") or "").strip()
        if not owner or owner in _IGNORE_OWNERS:
            continue
        rect = _window_rect(win)
        if not rect or (rect[2] - rect[0]) < 160 or (rect[3] - rect[1]) < 120:
            continue
        name = str(win.get("kCGWindowName") or "").strip()
        title = f"{owner} — {name}" if name else owner
        wid = int(win.get("kCGWindowNumber") or 0)
        pref = 0 if owner.lower() in _PREFERRED_CALLOUT_APPS else 1
        candidates.append((pref, len(candidates), wid, title, rect, _display_for_rect(rect)))

    if not candidates:
        return 0, "", None, None
    candidates.sort(key=lambda c: (c[0], c[1]))
    _pref, _idx, wid, title, rect, disp = candidates[0]
    return wid, title, rect, disp


def foreground_display() -> tuple[int, str, DisplayGeometry | None]:
    wid, title, _rect, disp = foreground_window_rect()
    return wid, title, disp


def _macos_monitor_names() -> dict[int, str]:
    out: dict[int, str] = {}
    try:
        from AppKit import NSScreen

        for screen in NSScreen.screens() or []:
            desc = screen.deviceDescription()
            did = int(desc.get("NSScreenNumber", 0)) if desc else 0
            name = str(screen.localizedName() or "").strip() if hasattr(screen, "localizedName") else ""
            if did and name:
                out[did] = name
    except Exception:
        pass
    return out


def get_monitor_layout() -> list[dict[str, Any]]:
    """Return all monitors ordered spatially (left->right or top->bottom) with real-world labels."""
    displays = list_displays()
    if not displays:
        return []
    names = _macos_monitor_names()

    xs = [float(d.x) for d in displays]
    ys = [float(d.y) for d in displays]
    vertical = (max(ys) - min(ys)) > (max(xs) - min(xs))

    if vertical:
        ordered = sorted(enumerate(displays, 1), key=lambda pair: (float(pair[1].y), float(pair[1].x), pair[0]))
    else:
        ordered = sorted(enumerate(displays, 1), key=lambda pair: (float(pair[1].x), float(pair[1].y), pair[0]))

    n = len(ordered)
    if n == 1:
        positions = ["main"]
    elif vertical:
        positions = ["top", "bottom"] if n == 2 else (["top", "middle", "bottom"] if n == 3 else ["top"] + [f"middle-{i}" for i in range(2, n)] + ["bottom"])
    else:
        positions = ["left", "right"] if n == 2 else (["left", "middle", "right"] if n == 3 else ["left"] + [f"middle-{i}" for i in range(2, n)] + ["right"])

    layout: list[dict[str, Any]] = []
    for pos, (freefall_idx, d) in zip(positions, ordered):
        x0, y0 = int(round(d.x)), int(round(d.y))
        w0, h0 = int(round(d.width_pt)), int(round(d.height_pt))
        mon_name = names.get(int(d.display_id), "")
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
                "device_name": f"CGDisplay-{int(d.display_id)}",
                "monitor_name": mon_name,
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
    """Resolve natural-language screen references ('left screen', 'middle', 'display 2') to DisplayGeometry."""
    clean = (text or "").strip().lower()
    if not clean:
        return None
    layout = get_monitor_layout()
    if not layout:
        return None

    if m_num := _NUM_SCREEN_RE.search(clean):
        idx = int(m_num.group(1))
        for item in layout:
            if item["index"] == idx:
                return item["display"], item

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
            if norm in item["aliases"] or item["position"] == norm:
                return item["display"], item

    for item in layout:
        if clean in item["aliases"]:
            return item["display"], item
        if item["monitor_name"] and clean in item["monitor_name"].lower():
            return item["display"], item
    return None


def describe_open_windows(max_chars: int = 800) -> str:
    """Return a compact, spatially-labeled summary of visible macOS windows."""
    own_pid = os.getpid()
    layout = get_monitor_layout()
    pos_by_id = {item["display_id"]: item["position"] for item in layout}

    seen: set[tuple[str, str]] = set()
    lines: list[str] = []
    for win in _cg_onscreen_windows():
        if int(win.get("kCGWindowLayer") or 0) != 0:
            continue
        pid = int(win.get("kCGWindowOwnerPID") or 0)
        if pid == own_pid:
            continue
        owner = str(win.get("kCGWindowOwnerName") or "").strip()
        if not owner or owner in _IGNORE_OWNERS:
            continue
        rect = _window_rect(win)
        if not rect or (rect[2] - rect[0]) < 120 or (rect[3] - rect[1]) < 80:
            continue
        name = str(win.get("kCGWindowName") or "").strip()
        key = (owner, name[:60])
        if key in seen:
            continue
        seen.add(key)
        disp = _display_for_rect(rect)
        pos = pos_by_id.get(int(disp.display_id), "main") if disp else "main"
        label = f"{owner}: {name[:70]}" if name else owner
        lines.append(f"- [{pos}] {label}")
        if sum(len(s) + 1 for s in lines) >= max_chars:
            break
    return "\n".join(lines)[:max_chars]


def _activate_running_app(target_lower: str) -> tuple[bool, str, int]:
    try:
        from AppKit import NSApplicationActivateIgnoringOtherApps, NSWorkspace

        for app in NSWorkspace.sharedWorkspace().runningApplications() or []:
            name = str(app.localizedName() or "").strip()
            if not name:
                continue
            if name.lower() == target_lower or target_lower in name.lower():
                ok = bool(app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps))
                if ok:
                    time.sleep(0.15)
                    wid, title, _rect, _disp = foreground_window_rect()
                    return True, title or name, wid
    except Exception:
        pass
    return False, "", 0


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
    """Focus or launch a macOS app, folder, or URL; returns (ok, detail, window_id)."""
    raw = (name or "").strip().strip('"').strip("'")
    if not raw:
        return False, "empty target", 0
    low = raw.lower()

    # 1. URLs (including bare domains like outlook.com or www.example.com)
    url = _normalize_url_target(raw)
    if url is not None or low.startswith("x-apple.systempreferences:"):
        target_url = url if url is not None else raw
        try:
            subprocess.Popen(["open", target_url])
            time.sleep(0.3)
            wid, _t, _r, _d = foreground_window_rect()
            return True, f"Opened {target_url}", wid
        except Exception as exc:
            return False, str(exc), 0

    # 2. Known macOS folders or existing filesystem paths
    if low in _FOLDER_ALIASES:
        folder = _FOLDER_ALIASES[low]
        if folder.exists():
            subprocess.Popen(["open", str(folder)])
            time.sleep(0.25)
            wid, _t, _r, _d = foreground_window_rect()
            return True, f"Opened {folder.name}", wid

    expanded = Path(raw).expanduser()
    if expanded.exists():
        subprocess.Popen(["open", str(expanded)])
        time.sleep(0.25)
        wid, _t, _r, _d = foreground_window_rect()
        return True, f"Opened {expanded}", wid

    # 3. Resolve alias & try activating already-running app first
    app_name = _APP_ALIASES.get(low, raw)
    ok, title, wid = _activate_running_app(app_name.lower())
    if ok:
        return True, f"Focused {title}", wid

    # 4. Launch via `open -a`
    res = subprocess.run(["open", "-a", app_name], capture_output=True, text=True)
    if res.returncode == 0:
        time.sleep(0.35)
        wid, _t, _r, _d = foreground_window_rect()
        return True, f"Opened {app_name}", wid

    # Fallback: try raw name if alias differed
    if app_name != raw:
        res2 = subprocess.run(["open", "-a", raw], capture_output=True, text=True)
        if res2.returncode == 0:
            time.sleep(0.35)
            wid, _t, _r, _d = foreground_window_rect()
            return True, f"Opened {raw}", wid

    err = (res.stderr or "").strip() or f"app not found: {app_name}"
    return False, err, 0


def open_target(name: str) -> tuple[bool, str]:
    ok, detail, _wid = open_target_with_hwnd(name)
    return ok, detail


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
        hi = max(mon_t + 16, mon_b - card_h - 116)
        return max(mon_t + 36, min(int(val), hi))

    pointer_xy: tuple[float, float] | None = None
    if target_xy is not None:
        tx, ty = float(target_xy[0]), float(target_xy[1])
        px = int(round(tx + 30.0))
        if px + card_w > mon_r - 12:
            px = int(round(tx - card_w - 30.0))
        py = int(round(ty - 32.0))
        pointer_xy = (tx, ty)
    else:
        # Predictable bottom-center HUD zone above the Dock (never covers tabs, address bar, or side panel)
        px = mon_l + (mon_w - card_w) // 2
        py = mon_b - card_h - 118
        pointer_xy = None

    return _clamp_x(px), _clamp_y(py), pointer_xy

