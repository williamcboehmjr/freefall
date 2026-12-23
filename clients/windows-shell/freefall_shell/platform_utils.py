"""Cross-platform OS helpers for Freefall Desktop Shell (Windows & macOS)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_windows() -> bool:
    return sys.platform == "win32"


def ensure_dpi_aware() -> None:
    """Enable per-monitor DPI awareness on Windows; no-op on macOS/Linux."""
    if sys.platform == "win32":
        try:
            from freefall._win32 import ensure_dpi_aware as _win_dpi

            _win_dpi()
        except Exception:
            pass


def make_live_backend() -> Any:
    """Return the native Freefall input backend (QuartzBackend on macOS, WindowsBackend on Windows)."""
    from freefall.act.backend import live_backend

    return live_backend()


def subprocess_creation_flags() -> int:
    """Return CREATE_NO_WINDOW on Windows, 0 on POSIX."""
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return 0


def open_path_in_os(path: Path | str) -> None:
    """Open a folder or file in the native OS file manager."""
    target = str(path)
    if sys.platform == "win32":
        os.startfile(target)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", target])
    else:
        subprocess.Popen(["xdg-open", target])


def kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Force-terminate a subprocess and its children on Windows or POSIX."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=3.0,
                creationflags=subprocess_creation_flags(),
            )
            return
        except Exception:
            pass
    else:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGKILL)
            return
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def exclude_window_from_capture(widget: Any) -> bool:
    """Hide a floating Qt window/overlay from OS screen captures (Windows 10+ & macOS)."""
    if widget is None:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            hwnd = int(widget.winId())
            user32 = ctypes.windll.user32
            # WDA_EXCLUDEFROMCAPTURE (0x11, Win10 2004+); fallback to WDA_MONITOR (0x01)
            ok = bool(user32.SetWindowDisplayAffinity(hwnd, 0x00000011))
            if not ok:
                ok = bool(user32.SetWindowDisplayAffinity(hwnd, 0x00000001))
            return ok
        except Exception:
            return False
    if sys.platform == "darwin":
        try:
            import objc

            view = objc.objc_object(c_void_p=int(widget.winId()))
            ns_win = view.window() if view is not None else None
            if ns_win is not None:
                # NSWindowSharingNone == 0
                ns_win.setSharingType_(0)
                return True
        except Exception:
            return False
    return False


def check_macos_input_permission(prompt: bool = False) -> bool:
    """Return True if macOS Accessibility & PostEvent access are granted (always True off macOS)."""
    if sys.platform != "darwin":
        return True
    try:
        import ApplicationServices as AS
        import Quartz as Q

        ax_ok = bool(AS.AXIsProcessTrusted())
        post_ok = bool(Q.CGPreflightPostEventAccess())
        if prompt and not (ax_ok and post_ok):
            if not ax_ok:
                try:
                    AS.AXIsProcessTrustedWithOptions({AS.kAXTrustedCheckOptionPrompt: True})
                except Exception:
                    pass
            if not post_ok:
                try:
                    Q.CGRequestPostEventAccess()
                except Exception:
                    pass
            ax_ok = bool(AS.AXIsProcessTrusted())
            post_ok = bool(Q.CGPreflightPostEventAccess())
        return ax_ok and post_ok
    except Exception:
        return True

