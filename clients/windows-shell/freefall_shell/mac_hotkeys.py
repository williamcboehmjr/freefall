"""Global macOS hotkey (Ctrl+Option+Space / Ctrl+Alt+Space) and Esc x2 / PTT listener via CGEventTap.

Mirrors the exact public API and Qt signals of `hotkeys.HotkeyManager`.
"""

from __future__ import annotations

import threading
import time
from PySide6.QtCore import QObject, Signal

# macOS virtual keycodes (Carbon HIToolbox Events.h)
_KEYCODES: dict[str, int] = {
    "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05, "z": 0x06,
    "x": 0x07, "c": 0x08, "v": 0x09, "b": 0x0B, "q": 0x0C, "w": 0x0D, "e": 0x0E,
    "r": 0x0F, "y": 0x10, "t": 0x11, "1": 0x12, "2": 0x13, "3": 0x14, "4": 0x15,
    "6": 0x16, "5": 0x17, "9": 0x19, "7": 0x1A, "8": 0x1C, "0": 0x1D, "o": 0x1F,
    "u": 0x20, "i": 0x22, "p": 0x23, "l": 0x25, "j": 0x26, "k": 0x28, "n": 0x2D,
    "m": 0x2E,
    "return": 0x24, "enter": 0x24, "tab": 0x30, "space": 0x31, "backspace": 0x33,
    "escape": 0x35, "esc": 0x35,
    "f1": 0x7A, "f2": 0x78, "f3": 0x63, "f4": 0x76, "f5": 0x60, "f6": 0x61,
    "f7": 0x62, "f8": 0x64, "f9": 0x65, "f10": 0x6D, "f11": 0x67, "f12": 0x6F,
    "home": 0x73, "pageup": 0x74, "delete": 0x75, "end": 0x77, "pagedown": 0x79,
    "left": 0x7B, "right": 0x7C, "down": 0x7D, "up": 0x7E,
}

_KC_ESCAPE = 0x35
_KC_SPACE = 0x31

_MOD_CTRL = 1 << 0
_MOD_ALT = 1 << 1
_MOD_SHIFT = 1 << 2
_MOD_CMD = 1 << 3


def parse_hotkey(spec: str) -> tuple[int, int]:
    """Parse e.g. 'Ctrl+Alt+Space' or 'Ctrl+Option+Space' into (modifier mask, macOS keycode)."""
    mods = 0
    kc = _KC_SPACE
    for raw in spec.split("+"):
        tok = raw.strip().lower()
        if not tok:
            continue
        if tok in ("ctrl", "control"):
            mods |= _MOD_CTRL
        elif tok in ("alt", "option", "opt"):
            mods |= _MOD_ALT
        elif tok == "shift":
            mods |= _MOD_SHIFT
        elif tok in ("cmd", "command", "win", "super", "meta"):
            mods |= _MOD_CMD
        elif tok in _KEYCODES:
            kc = _KEYCODES[tok]
    return mods, kc


class HotkeyManager(QObject):
    """Registers global toggle hotkey and monitors Esc x2 kill switch + PTT release on macOS."""

    hotkey_pressed = Signal()
    hotkey_released = Signal()
    kill_switch_triggered = Signal()
    registration_failed = Signal(str)

    def __init__(self, hotkey: str = "Ctrl+Alt+Space", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._hotkey = hotkey
        self._mods, self._kc = parse_hotkey(hotkey)
        self._push_to_talk = False
        self._listening = False
        self._thread: threading.Thread | None = None
        self._run_loop = None
        self._stop_flag = False
        self._last_esc_t = 0.0
        self._hotkey_down = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_flag = False
        self._thread = threading.Thread(target=self._run, name="FreefallMacHotkeys", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_flag = True
        rl = self._run_loop
        if rl is not None:
            try:
                import Quartz

                Quartz.CFRunLoopStop(rl)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def set_hotkey(self, spec: str) -> None:
        self._hotkey = spec
        self._mods, self._kc = parse_hotkey(spec)

    def set_listening_state(self, listening: bool, push_to_talk: bool) -> None:
        self._listening = listening
        self._push_to_talk = push_to_talk

    def _mods_match(self, flags: int, Quartz: object) -> bool:
        need_ctrl = bool(self._mods & _MOD_CTRL)
        need_alt = bool(self._mods & _MOD_ALT)
        need_shift = bool(self._mods & _MOD_SHIFT)
        need_cmd = bool(self._mods & _MOD_CMD)
        has_ctrl = bool(flags & getattr(Quartz, "kCGEventFlagMaskControl"))
        has_alt = bool(flags & getattr(Quartz, "kCGEventFlagMaskAlternate"))
        has_shift = bool(flags & getattr(Quartz, "kCGEventFlagMaskShift"))
        has_cmd = bool(flags & getattr(Quartz, "kCGEventFlagMaskCommand"))
        return (
            has_ctrl == need_ctrl
            and has_alt == need_alt
            and has_shift == need_shift
            and has_cmd == need_cmd
        )

    def _run(self) -> None:
        try:
            import Quartz
        except Exception as exc:
            self.registration_failed.emit(f"macOS Quartz unavailable for global hotkeys: {exc}")
            return

        mask = (1 << Quartz.kCGEventKeyDown) | (1 << Quartz.kCGEventKeyUp)

        def callback(_proxy, event_type, event, _refcon):
            if self._stop_flag:
                return event
            if event_type == Quartz.kCGEventTapDisabledByTimeout:
                try:
                    Quartz.CGEventTapEnable(tap, True)
                except Exception:
                    pass
                return event
            try:
                kc = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                flags = int(Quartz.CGEventGetFlags(event))
                if event_type == Quartz.kCGEventKeyDown:
                    is_repeat = bool(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventAutorepeat))
                    if kc == _KC_ESCAPE and not is_repeat:
                        now = time.monotonic()
                        if now - self._last_esc_t <= 0.8:
                            self._last_esc_t = 0.0
                            self.kill_switch_triggered.emit()
                        else:
                            self._last_esc_t = now
                    elif kc == self._kc and not is_repeat and not self._hotkey_down and self._mods_match(flags, Quartz):
                        self._hotkey_down = True
                        self.hotkey_pressed.emit()
                elif event_type == Quartz.kCGEventKeyUp:
                    if kc == self._kc:
                        self._hotkey_down = False
                        if self._push_to_talk and self._listening:
                            self.hotkey_released.emit()
            except Exception:
                pass
            return event

        tap = Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionListenOnly,
            mask,
            callback,
            None,
        )
        if tap is None:
            self.registration_failed.emit(
                f"Global hotkey {self._hotkey} needs Accessibility / Input Monitoring permission in System Settings"
            )
            return

        source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
        rl = Quartz.CFRunLoopGetCurrent()
        self._run_loop = rl
        Quartz.CFRunLoopAddSource(rl, source, Quartz.kCFRunLoopCommonModes)
        Quartz.CGEventTapEnable(tap, True)
        try:
            while not self._stop_flag:
                Quartz.CFRunLoopRunInMode(Quartz.kCFRunLoopDefaultMode, 0.25, False)
        finally:
            try:
                Quartz.CGEventTapEnable(tap, False)
                Quartz.CFRunLoopRemoveSource(rl, source, Quartz.kCFRunLoopCommonModes)
            except Exception:
                pass
            self._run_loop = None
