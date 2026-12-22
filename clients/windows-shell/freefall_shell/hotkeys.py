"""Global Windows hotkey (Ctrl+Alt+Space) and low-level Esc x2 / PTT hook."""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from PySide6.QtCore import QObject, Signal

if sys.platform == "win32":
    from ctypes import wintypes
    from freefall._win32 import OUR_TAG

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
else:
    wintypes = None  # type: ignore[assignment]
    OUR_TAG = 0
    user32 = None  # type: ignore[assignment]
    kernel32 = None  # type: ignore[assignment]

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
WM_REBIND = 0x8001

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_SHIFT = 0x10
VK_LWIN = 0x5B
VK_RWIN = 0x5C

_SPECIAL_VKS = {
    "space": VK_SPACE,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "backspace": 0x08,
    "insert": 0x2D,
    "delete": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
}


if sys.platform == "win32":
    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wintypes.DWORD),
            ("scanCode", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]


    HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    user32.SetWindowsHookExW.restype = ctypes.c_void_p
    user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    user32.CallNextHookEx.restype = ctypes.c_ssize_t
    user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
    user32.UnhookWindowsHookEx.restype = wintypes.BOOL


def parse_hotkey(spec: str) -> tuple[int, int]:
    """Parse e.g. 'Ctrl+Alt+Space' into (Win32 modifiers, virtual key code)."""
    mods = 0
    vk = VK_SPACE
    for raw in spec.split("+"):
        tok = raw.strip().lower()
        if not tok:
            continue
        if tok in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif tok in ("alt", "option"):
            mods |= MOD_ALT
        elif tok == "shift":
            mods |= MOD_SHIFT
        elif tok in ("win", "super", "cmd"):
            mods |= MOD_WIN
        elif tok in _SPECIAL_VKS:
            vk = _SPECIAL_VKS[tok]
        elif len(tok) == 1 and tok.isalnum():
            vk = ord(tok.upper())
    return mods, vk


class HotkeyManager(QObject):
    """Registers global toggle hotkey and monitors Esc x2 kill switch + PTT release."""

    hotkey_pressed = Signal()
    hotkey_released = Signal()
    kill_switch_triggered = Signal()
    registration_failed = Signal(str)

    def __init__(self, hotkey: str = "Ctrl+Alt+Space", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._hotkey = hotkey
        self._mods, self._vk = parse_hotkey(hotkey)
        self._push_to_talk = False
        self._listening = False
        self._tid: int = 0
        self._thread: threading.Thread | None = None
        self._hook_handle = None
        self._hook_proc = None
        self._last_esc_t = 0.0
        self._stop_flag = False
        self._use_ll_fallback = False
        self._hotkey_down = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_flag = False
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_flag = True
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def set_hotkey(self, spec: str) -> None:
        self._hotkey = spec
        self._mods, self._vk = parse_hotkey(spec)
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_REBIND, 0, 0)

    def set_listening_state(self, listening: bool, push_to_talk: bool) -> None:
        self._listening = listening
        self._push_to_talk = push_to_talk

    def _register(self) -> None:
        user32.UnregisterHotKey(None, 1)
        ok = user32.RegisterHotKey(None, 1, self._mods | MOD_NOREPEAT, self._vk)
        if not ok:
            err = ctypes.get_last_error()
            self._use_ll_fallback = True
            self.registration_failed.emit(
                f"RegisterHotKey {self._hotkey} busy (err {err}); using low-level hook fallback"
            )
        else:
            self._use_ll_fallback = False

    def _mods_match(self) -> bool:
        def down(vk: int) -> bool:
            return bool(user32.GetAsyncKeyState(vk) & 0x8000)

        need_ctrl = bool(self._mods & MOD_CONTROL)
        need_alt = bool(self._mods & MOD_ALT)
        need_shift = bool(self._mods & MOD_SHIFT)
        need_win = bool(self._mods & MOD_WIN)
        if down(VK_CONTROL) != need_ctrl:
            return False
        if down(VK_MENU) != need_alt:
            return False
        if down(VK_SHIFT) != need_shift:
            return False
        if (down(VK_LWIN) or down(VK_RWIN)) != need_win:
            return False
        return True

    def _run_loop(self) -> None:
        self._tid = kernel32.GetCurrentThreadId()
        self._register()

        def ll_proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                info = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if int(info.dwExtraInfo) == OUR_TAG:
                    return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)
                vk = int(info.vkCode)
                if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    if vk == VK_ESCAPE:
                        now = time.monotonic()
                        if now - self._last_esc_t <= 0.8:
                            self._last_esc_t = 0.0
                            self.kill_switch_triggered.emit()
                        else:
                            self._last_esc_t = now
                    elif self._use_ll_fallback and vk == self._vk and not self._hotkey_down and self._mods_match():
                        self._hotkey_down = True
                        self.hotkey_pressed.emit()
                elif w_param in (WM_KEYUP, WM_SYSKEYUP):
                    if vk == self._vk:
                        self._hotkey_down = False
                    if self._push_to_talk and self._listening and vk == self._vk:
                        self.hotkey_released.emit()
            return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

        self._hook_proc = HOOKPROC(ll_proc)
        self._hook_handle = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc, None, 0)

        msg = wintypes.MSG()
        while not self._stop_flag:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            if msg.message == WM_HOTKEY and msg.wParam == 1:
                self.hotkey_pressed.emit()
            elif msg.message == WM_REBIND:
                self._register()
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        user32.UnregisterHotKey(None, 1)
        if self._hook_handle:
            user32.UnhookWindowsHookEx(self._hook_handle)
            self._hook_handle = None


if sys.platform == "darwin":
    from .mac_hotkeys import HotkeyManager, parse_hotkey  # type: ignore[assignment]  # noqa: F401,E402
