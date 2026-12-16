"""Fast native Windows app/folder focuser and launcher for `open "<target>"`."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import shutil
import subprocess
import winreg
from pathlib import Path
from typing import Any

import win32con
import win32gui
import win32process

_ALIASES: dict[str, tuple[str, ...]] = {
    "chrome": ("chrome", "google chrome"),
    "google chrome": ("chrome", "google chrome"),
    "edge": ("msedge", "microsoft edge", "edge"),
    "microsoft edge": ("msedge", "microsoft edge"),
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


def _focus_existing_window(terms: tuple[str, ...]) -> tuple[bool, str]:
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
        for idx, term in enumerate(terms):
            if stem == term:
                matches.append((idx, hwnd, title))
                return False
            if term in t_low:
                matches.append((10 + idx, hwnd, title))
                return True
        return True

    try:
        win32gui.EnumWindows(_enum, None)
    except Exception:
        pass

    if not matches:
        return False, ""
    matches.sort(key=lambda item: item[0])
    _, hwnd, title = matches[0]
    _bring_to_front(hwnd)
    return True, f"focused {title[:60]}"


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


def open_target(name: str) -> tuple[bool, str]:
    """Focus an existing window or launch a Windows app/folder natively in milliseconds."""
    raw = str(name or "").strip().strip('"').strip("'").strip()
    if not raw:
        return False, "empty open target"
    low = raw.lower()
    terms = _ALIASES.get(low, (low,))

    # 1. Focus already-running window first (<15 ms)
    focused, focus_msg = _focus_existing_window(terms)
    if focused:
        return True, focus_msg

    # 2. Well-known user folders or direct filesystem path
    if low in _FOLDER_NAMES:
        folder = Path.home() / low.capitalize()
        if folder.is_dir():
            os.startfile(str(folder))
            return True, f"opened folder {folder}"
    if os.path.exists(raw):
        os.startfile(raw)
        return True, f"opened {raw}"

    # 3. Settings URI
    if low in ("settings", "windows settings", "system settings"):
        os.startfile("ms-settings:")
        return True, "opened Windows Settings"

    # 4. Registry App Paths
    exe_candidate = _EXE_MAP.get(low, low if low.endswith(".exe") else f"{low}.exe")
    app_exe = _find_app_path_exe(exe_candidate)
    if app_exe:
        subprocess.Popen([app_exe], close_fds=True)
        return True, f"launched {Path(app_exe).name}"

    # 5. Start Menu shortcut (.lnk)
    lnk = _find_start_menu_shortcut(terms)
    if lnk is not None:
        os.startfile(str(lnk))
        return True, f"launched {lnk.stem}"

    # 6. PATH lookup
    which_exe = shutil.which(exe_candidate) or shutil.which(low)
    if which_exe:
        subprocess.Popen([which_exe], close_fds=True)
        return True, f"launched {Path(which_exe).name}"

    return False, f"could not find app or folder '{raw}'"
