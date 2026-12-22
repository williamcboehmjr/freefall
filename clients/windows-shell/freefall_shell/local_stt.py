"""Ultra-fast local voice listener (STT only, zero talkback) using faster-whisper on CUDA."""

from __future__ import annotations

import collections
import math
import os
import queue
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional for local faster-whisper STT
    np = None  # type: ignore[assignment]
import sounddevice as sd
from PySide6.QtCore import QObject, Signal

from .settings import AppSettings, resolve_audio_device

MIC_RATE = 16_000
BLOCK_SAMPLES = 512  # 32 ms per chunk

_HALLUCINATIONS = frozenset(
    {
        "",
        ".",
        "...",
        "you",
        "you.",
        "thank you",
        "thank you.",
        "thanks for watching",
        "thanks for watching.",
        "thank you for watching",
        "thank you for watching.",
        "[blank_audio]",
        "(blank audio)",
        "bye",
        "bye.",
        "subtitles by the amara.org community",
    }
)


def _add_nvidia_dll_dirs() -> None:
    """Expose pip-installed nvidia-cublas-cu12 / nvidia-cudnn-cu12 DLLs to CTranslate2 on Windows."""
    if sys.platform != "win32":
        return
    for root in sys.path:
        nv = Path(root) / "nvidia"
        if not nv.is_dir():
            continue
        for sub in nv.iterdir():
            bin_dir = sub / "bin"
            if bin_dir.is_dir():
                try:
                    os.add_dll_directory(str(bin_dir))
                except Exception:
                    pass
                bin_str = str(bin_dir)
                if bin_str not in os.environ.get("PATH", ""):
                    os.environ["PATH"] = bin_str + os.pathsep + os.environ.get("PATH", "")


def _chunk_rms(pcm: bytes) -> float:
    count = len(pcm) // 2
    if count <= 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", pcm[: count * 2])
    acc = sum(s * s for s in samples)
    return math.sqrt(acc / count) / 32768.0


class LocalWhisperListener(QObject):
    """Fast local speech-to-text listener backed by faster-whisper (no audio talkback)."""

    live_state_changed = Signal(bool, str)  # on, error
    state_changed = Signal(str)  # idle | listening | thinking
    audio_level = Signal(float)  # 0..1
    speech_started = Signal()  # emitted on speech onset for instant TTS barge-in
    transcript_final = Signal(str)
    log_entry = Signal(str, str)  # kind, text

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._model: Any = None
        self._model_name = ""
        self._device_label = ""
        self._model_lock = threading.Lock()
        self._running = False
        self._muted = False
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._settings = AppSettings()
        self._stream: sd.RawInputStream | None = None

    @property
    def is_listening(self) -> bool:
        return self._running

    def set_mic_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self._muted:
            self.audio_level.emit(0.0)

    def _ensure_model(self, model_name: str) -> Any:
        want = (model_name or "large-v3-turbo").strip()
        with self._model_lock:
            if self._model is not None and self._model_name == want:
                return self._model
            _add_nvidia_dll_dirs()
            from faster_whisper import WhisperModel

            t0 = time.perf_counter()
            self.log_entry.emit("meta", f"Loading local Whisper '{want}' (first load downloads/warms model)…")
            try:
                model = WhisperModel(want, device="cuda", compute_type="int8_float16")
                dev = "CUDA int8_float16"
            except Exception as exc:
                self.log_entry.emit("warn", f"CUDA Whisper fallback to CPU ({exc})")
                model = WhisperModel(want, device="cpu", compute_type="int8")
                dev = "CPU int8"
            self._model = model
            self._model_name = want
            self._device_label = dev
            dt = (time.perf_counter() - t0) * 1000.0
            self.log_entry.emit("done", f"Local Whisper '{want}' ready on {dev} ({dt:.0f} ms)")
            return model

    def preload_async(self, model_name: str = "large-v3-turbo") -> None:
        if np is None:
            return
        def _run() -> None:
            try:
                self._ensure_model(model_name)
            except Exception as exc:
                self.log_entry.emit("warn", f"Whisper preload error: {exc}")

        threading.Thread(target=_run, name="FreefallWhisperPreload", daemon=True).start()

    def start(self, settings: AppSettings) -> None:
        if self._running:
            return
        if np is None:
            self.log_entry.emit("warn", "Local Whisper requires numpy & faster-whisper (not installed in this runtime).")
            return
        self._settings = settings
        self._running = True
        self._muted = False
        self._stop_ev.clear()
        self.live_state_changed.emit(True, "")
        self.state_changed.emit("listening")
        self._thread = threading.Thread(
            target=self._loop,
            name="FreefallLocalWhisper",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._stop_ev.set()
        self.audio_level.emit(0.0)
        self.live_state_changed.emit(False, "")
        self.state_changed.emit("idle")

    def close(self) -> None:
        self.stop()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _loop(self) -> None:
        q: queue.Queue[bytes] = queue.Queue(maxsize=300)
        model_name = getattr(self._settings, "stt_model", "large-v3-turbo") or "large-v3-turbo"
        lang = (getattr(self._settings, "stt_language", "") or "").strip() or None
        silence_s = max(0.35, min(2.0, float(getattr(self._settings, "live_silence_ms", 450)) / 1000.0))
        if silence_s < 0.45:
            silence_s = 0.45

        try:
            model = self._ensure_model(model_name)
        except Exception as exc:
            self._running = False
            self.live_state_changed.emit(False, f"Whisper load failed: {exc}")
            self.state_changed.emit("idle")
            return

        if self._stop_ev.is_set():
            return

        dev = resolve_audio_device(getattr(self._settings, "input_device", ""), is_input=True)

        def _cb(indata, _frames, _time_info, _status) -> None:
            if not self._stop_ev.is_set() and not self._muted:
                try:
                    q.put_nowait(bytes(indata))
                except queue.Full:
                    pass

        try:
            stream = sd.RawInputStream(
                samplerate=MIC_RATE,
                blocksize=BLOCK_SAMPLES,
                channels=1,
                dtype="int16",
                device=dev,
                callback=_cb,
            )
            stream.start()
            self._stream = stream
        except Exception as exc:
            self._running = False
            self.live_state_changed.emit(False, f"Microphone open failed: {exc}")
            self.state_changed.emit("idle")
            return

        self.log_entry.emit("done", f"Local voice listener active ({model_name}, {self._device_label}, no talkback)")

        pre_roll: collections.deque[bytes] = collections.deque(maxlen=10)  # ~320 ms
        speech_buf: list[bytes] = []
        in_speech = False
        last_voice_t = 0.0
        speech_start_t = 0.0
        vad_thr = 0.015

        try:
            while not self._stop_ev.is_set():
                try:
                    chunk = q.get(timeout=0.1)
                except queue.Empty:
                    if in_speech and (time.monotonic() - last_voice_t) >= silence_s:
                        self._flush_utterance(model, speech_buf, lang)
                        speech_buf = []
                        in_speech = False
                    continue

                if self._muted:
                    if speech_buf:
                        self._flush_utterance(model, speech_buf, lang)
                        speech_buf = []
                        in_speech = False
                    continue

                rms = _chunk_rms(chunk)
                level = min(1.0, rms * 18.0)
                self.audio_level.emit(level)
                now = time.monotonic()

                if rms >= vad_thr:
                    if not in_speech:
                        in_speech = True
                        speech_start_t = now
                        speech_buf = list(pre_roll)
                        self.speech_started.emit()
                    speech_buf.append(chunk)
                    last_voice_t = now
                    if (now - speech_start_t) >= 15.0:
                        self._flush_utterance(model, speech_buf, lang)
                        speech_buf = []
                        in_speech = False
                elif in_speech:
                    speech_buf.append(chunk)
                    if (now - last_voice_t) >= silence_s:
                        self._flush_utterance(model, speech_buf, lang)
                        speech_buf = []
                        in_speech = False
                else:
                    pre_roll.append(chunk)
        finally:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
            self._stream = None
            self.audio_level.emit(0.0)

    def _flush_utterance(self, model: Any, chunks: list[bytes], lang: str | None) -> None:
        raw = b"".join(chunks)
        dur_s = len(raw) / (MIC_RATE * 2)
        if dur_s < 0.25:
            return
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        t0 = time.perf_counter()
        self.state_changed.emit("thinking")
        try:
            segs, _info = model.transcribe(
                audio,
                language=lang,
                beam_size=1,
                vad_filter=True,
                condition_on_previous_text=False,
                without_timestamps=True,
            )
            text = " ".join(s.text.strip() for s in segs if s.text and s.text.strip()).strip()
        except Exception as exc:
            self.log_entry.emit("warn", f"Whisper transcribe error: {exc}")
            if self._running:
                self.state_changed.emit("listening")
            return

        ms = (time.perf_counter() - t0) * 1000.0
        if text.lower().strip() in _HALLUCINATIONS or len(text) < 2:
            if self._running:
                self.state_changed.emit("listening")
            return

        self.log_entry.emit("done", f'[Whisper {ms:.0f} ms] "{text}"')
        self.transcript_final.emit(text)
        if self._running:
            self.state_changed.emit("listening")
