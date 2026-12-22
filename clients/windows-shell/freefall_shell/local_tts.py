"""Fast local neural text-to-speech (kokoro-onnx, 0 GB VRAM on CPU) with instant barge-in interrupt."""

from __future__ import annotations

import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional for local Kokoro TTS
    np = None  # type: ignore[assignment]
import sounddevice as sd
from PySide6.QtCore import QObject, Signal

from .settings import resolve_audio_device

TTS_DIR = Path.home() / ".freefall" / "tts"
MODEL_PATH = TTS_DIR / "kokoro-v1.0.onnx"
VOICES_PATH = TTS_DIR / "voices-v1.0.bin"

_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _clean_for_speech(text: str) -> str:
    s = re.sub(r"`([^`]+)`", r"\1", str(text or ""))
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


class LocalTTS(QObject):
    """Non-blocking, interruptible local neural TTS backed by kokoro-onnx (with Windows SAPI fallback)."""

    speaking_changed = Signal(bool)
    log_entry = Signal(str, str)  # kind, text

    def __init__(self, voice: str = "af_heart", output_device: str = "", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.voice = voice or "af_heart"
        self.output_device = output_device or ""
        self.enabled = True
        self._kokoro: Any = None
        self._load_lock = threading.Lock()
        self._load_failed = False
        self._q: queue.Queue[str | None] = queue.Queue(maxsize=16)
        self._cancel = threading.Event()
        self._stop = False
        self._active_stream: sd.OutputStream | None = None
        self._sapi_proc: subprocess.Popen | None = None
        self._worker = threading.Thread(target=self._loop, name="FreefallLocalTTS", daemon=True)
        self._worker.start()

    def set_voice(self, voice: str) -> None:
        if voice and voice.strip():
            self.voice = voice.strip()

    def set_output_device(self, output_device: str) -> None:
        self.output_device = (output_device or "").strip()

    def _ensure_kokoro(self) -> Any:
        if self._kokoro is not None:
            return self._kokoro
        if self._load_failed or np is None:
            return None
        with self._load_lock:
            if self._kokoro is not None:
                return self._kokoro
            if not MODEL_PATH.is_file() or not VOICES_PATH.is_file():
                self._load_failed = True
                return None
            try:
                from kokoro_onnx import Kokoro

                t0 = time.perf_counter()
                k = Kokoro(str(MODEL_PATH), str(VOICES_PATH))
                self._kokoro = k
                dt = (time.perf_counter() - t0) * 1000.0
                self.log_entry.emit("done", f"Kokoro local TTS ready ({self.voice}, CPU ONNX, {dt:.0f} ms)")
                return k
            except Exception as exc:
                self._load_failed = True
                self.log_entry.emit("warn", f"Kokoro TTS fallback to Windows SAPI ({exc})")
                return None

    def preload_async(self) -> None:
        threading.Thread(target=self._ensure_kokoro, name="FreefallKokoroPreload", daemon=True).start()

    def synthesize_samples(self, text: str) -> tuple[np.ndarray, int] | None:
        clean = _clean_for_speech(text)
        if not clean:
            return None
        k = self._ensure_kokoro()
        if k is None:
            return None
        samples, sr = k.create(clean, voice=self.voice, speed=1.05, lang="en-us")
        return np.asarray(samples, dtype=np.float32), int(sr)

    def speak(self, text: str) -> None:
        if not self.enabled:
            return
        clean = _clean_for_speech(text)
        if not clean:
            return
        self.interrupt()
        self._cancel.clear()
        try:
            self._q.put_nowait(clean)
        except queue.Full:
            pass

    def interrupt(self) -> None:
        """Instant barge-in cut: cancel playback within ~30 ms."""
        self._cancel.set()
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        st = self._active_stream
        if st is not None:
            try:
                st.abort()
            except Exception:
                pass
        proc = self._sapi_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def close(self) -> None:
        self._stop = True
        self.interrupt()
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass

    def _loop(self) -> None:
        while not self._stop:
            text = self._q.get()
            if text is None:
                break
            if not self.enabled or self._cancel.is_set():
                continue
            self.speaking_changed.emit(True)
            try:
                k = self._ensure_kokoro()
                if k is not None:
                    self._play_kokoro(k, text)
                else:
                    self._play_sapi(text)
            except Exception as exc:
                self.log_entry.emit("warn", f"TTS playback error: {exc}")
            finally:
                self.speaking_changed.emit(False)

    def _play_kokoro(self, k: Any, text: str) -> None:
        dev = resolve_audio_device(self.output_device, is_input=False)
        sentences = [s.strip() for s in _SENT_SPLIT_RE.split(text) if s.strip()] or [text]
        for sent in sentences:
            if self._cancel.is_set() or self._stop:
                return
            samples, sr = k.create(sent, voice=self.voice, speed=1.05, lang="en-us")
            arr = np.asarray(samples, dtype=np.float32)
            if arr.ndim == 1:
                arr = arr.reshape(-1, 1)
            block = max(512, int(sr * 0.04))  # ~40 ms chunks for crisp barge-in
            with sd.OutputStream(samplerate=int(sr), channels=1, dtype="float32", device=dev) as stream:
                self._active_stream = stream
                try:
                    for i in range(0, len(arr), block):
                        if self._cancel.is_set() or self._stop:
                            return
                        stream.write(arr[i : i + block])
                finally:
                    self._active_stream = None

    def _play_sapi(self, text: str) -> None:
        if sys.platform == "darwin":
            try:
                proc = subprocess.Popen(
                    ["say", text],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._sapi_proc = proc
                proc.wait()
            finally:
                self._sapi_proc = None
            return
        safe = text.replace("'", "''")
        cmd = [
            "powershell",
            "-NoProfile",
            "-Command",
            f"Add-Type -AssemblyName System.Speech; (New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak('{safe}')",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._sapi_proc = proc
            proc.wait()
        finally:
            self._sapi_proc = None
