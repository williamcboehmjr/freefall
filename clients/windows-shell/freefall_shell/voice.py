"""Microphone capture, Gemini STT transcription, and interruptible Gemini Live agent voice."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import queue
import struct
import threading
import wave
from pathlib import Path
from typing import Any

import certifi
import httpx
import sounddevice as sd
import websockets
from PySide6.QtCore import QObject, Signal

from freefall.providers.gemini_live import (
    DEFAULT_BASE_URL,
    LiveSessionConfig,
    build_setup_message,
    build_ws_url,
)

from .settings import get_gemini_api_key

MIC_RATE = 16_000
LIVE_OUT_RATE = 24_000


def pcm_to_wav_bytes(pcm: bytes, rate: int = MIC_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def wav_file_to_pcm16(path: Path, target_rate: int = MIC_RATE) -> bytes:
    """Read a mono/stereo 16-bit WAV file and resample simply if needed."""
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        rate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    if width != 2:
        raise ValueError(f"Expected 16-bit WAV, got {width * 8}-bit")
    samples = list(struct.unpack(f"<{len(frames) // 2}h", frames))
    if channels == 2:
        samples = [(samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples) - 1, 2)]
    elif channels > 2:
        samples = samples[::channels]
    if rate != target_rate and samples:
        ratio = rate / target_rate
        out_len = max(1, int(len(samples) / ratio))
        samples = [samples[min(len(samples) - 1, int(i * ratio))] for i in range(out_len)]
    return struct.pack(f"<{len(samples)}h", *samples)


def transcribe_pcm(pcm: bytes, rate: int = MIC_RATE) -> str:
    """Transcribe PCM16LE audio using Gemini generateContent."""
    api_key = get_gemini_api_key()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY missing")
    wav_b64 = base64.b64encode(pcm_to_wav_bytes(pcm, rate)).decode("ascii")
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"inline_data": {"mime_type": "audio/wav", "data": wav_b64}},
                    {
                        "text": (
                            "Transcribe the spoken user command verbatim as plain text. "
                            "Return only the transcript, or an empty string if there is no speech."
                        )
                    },
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.0,
            "maxOutputTokens": 512,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }
    url = f"{DEFAULT_BASE_URL}/models/gemini-3.5-flash-lite:generateContent"
    headers = {"x-goog-api-key": api_key, "content-type": "application/json"}
    with httpx.Client(timeout=25.0) as client:
        resp = client.post(url, headers=headers, json=payload)
    if resp.status_code >= 400:
        raise RuntimeError(f"STT HTTP {resp.status_code}")
    parts = [
        p.get("text", "")
        for cand in resp.json().get("candidates", [])
        for p in cand.get("content", {}).get("parts", [])
        if p.get("text") and not p.get("thought")
    ]
    return "".join(parts).strip()


def _extract_audio_and_text(msg: dict[str, Any]) -> tuple[list[bytes], str, bool]:
    audio_chunks: list[bytes] = []
    texts: list[str] = []
    turn_complete = False
    sc = msg.get("serverContent") or msg.get("server_content")
    if isinstance(sc, dict):
        if sc.get("turnComplete") or sc.get("turn_complete"):
            turn_complete = True
        out_tx = sc.get("outputTranscription") or sc.get("output_transcription")
        if isinstance(out_tx, dict) and isinstance(out_tx.get("text"), str):
            texts.append(out_tx["text"])
        mt = sc.get("modelTurn") or sc.get("model_turn")
        if isinstance(mt, dict):
            for part in mt.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("thought"):
                    continue
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict):
                    mime = str(inline.get("mimeType") or inline.get("mime_type") or "")
                    data = inline.get("data")
                    if mime.startswith("audio/") and isinstance(data, str):
                        audio_chunks.append(base64.b64decode(data))
                elif isinstance(part.get("text"), str):
                    texts.append(part["text"])
    return audio_chunks, "".join(texts), turn_complete


async def _live_tts_async(
    prompt_text: str,
    model: str = "gemini-4-live",
    system_instruction: str = "",
    cancel_event: threading.Event | None = None,
    on_chunk=None,
) -> tuple[bytes, str]:
    api_key = get_gemini_api_key()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY missing")
    import ssl

    cfg = LiveSessionConfig(
        response_modalities=("AUDIO",),
        output_audio_transcription=True,
        enable_context_compression=False,
        enable_session_resumption=False,
    )
    setup_msg = build_setup_message(
        model,
        cfg,
        system_instruction=system_instruction
        or "You are Freefall, a crisp, helpful desktop assistant. Speak concisely in 1 short sentence.",
        max_tokens=1024,
    )
    url = build_ws_url(DEFAULT_BASE_URL)
    ssl_ctx = ssl.create_default_context(cafile=certifi.where()) if url.startswith("wss://") else None

    all_pcm = bytearray()
    transcript: list[str] = []

    async with websockets.connect(
        url,
        ssl=ssl_ctx,
        additional_headers={"x-goog-api-key": api_key},
    ) as ws:
        await ws.send(json.dumps(setup_msg))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            ev = json.loads(raw)
            if "error" in ev:
                raise RuntimeError(f"Gemini Live setup error: {ev['error']}")
            if "setupComplete" in ev or "setup_complete" in ev:
                break

        await ws.send(
            json.dumps(
                {
                    "clientContent": {
                        "turns": [{"role": "user", "parts": [{"text": prompt_text}]}],
                        "turnComplete": True,
                    }
                }
            )
        )

        while True:
            if cancel_event is not None and cancel_event.is_set():
                break
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            except asyncio.TimeoutError:
                break
            ev = json.loads(raw)
            chunks, txt, done = _extract_audio_and_text(ev)
            if txt:
                transcript.append(txt)
            for c in chunks:
                if cancel_event is not None and cancel_event.is_set():
                    break
                all_pcm.extend(c)
                if on_chunk is not None:
                    on_chunk(c)
            if done:
                break
    return bytes(all_pcm), "".join(transcript).strip()


def synthesize_test_wav(text: str, out_wav: Path, model: str = "gemini-4-live") -> Path:
    """Synthesize a clean 16 kHz spoken WAV via Gemini Live for automated E2E testing."""
    pcm_24k, _ = asyncio.run(
        _live_tts_async(
            f"Say ONLY these exact words clearly and naturally, nothing else: {text}",
            model=model,
            system_instruction="Repeat the user's exact words aloud clearly. Add no preamble or extra words.",
        )
    )
    # Downsample 24 kHz -> 16 kHz (3:2 ratio) cleanly
    samples = struct.unpack(f"<{len(pcm_24k) // 2}h", pcm_24k)
    out_samples: list[int] = []
    for i in range(0, len(samples) - 2, 3):
        out_samples.append(samples[i])
        out_samples.append((samples[i + 1] + samples[i + 2]) // 2)
    pcm_16k = struct.pack(f"<{len(out_samples)}h", *out_samples)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    out_wav.write_bytes(pcm_to_wav_bytes(pcm_16k, MIC_RATE))
    return out_wav


class VoiceController(QObject):
    """Handles mic capture -> Gemini STT and interruptible Gemini Live agent speech."""

    audio_level = Signal(float)  # 0.0..1.0 RMS meter
    listening_started = Signal()
    listening_stopped = Signal()
    transcript_ready = Signal(str)
    voice_error = Signal(str)
    agent_speaking = Signal(bool, str)  # speaking, text

    def __init__(self, live_model: str = "gemini-4-live", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.live_model = live_model
        self.voice_enabled = True
        self._is_listening = False
        self._pcm_chunks: list[bytes] = []
        self._in_stream: sd.RawInputStream | None = None
        self._lock = threading.Lock()

        self._speak_q: queue.Queue[str] = queue.Queue()
        self._speak_cancel = threading.Event()
        self._out_stream: sd.RawOutputStream | None = None
        self._speaker_thread = threading.Thread(target=self._speaker_loop, daemon=True)
        self._speaker_thread.start()

    @property
    def is_listening(self) -> bool:
        return self._is_listening

    def start_listening(self) -> None:
        if self._is_listening:
            return
        self.interrupt_speech()
        with self._lock:
            self._pcm_chunks.clear()
        try:
            self._in_stream = sd.RawInputStream(
                samplerate=MIC_RATE,
                channels=1,
                dtype="int16",
                blocksize=800,
                callback=self._mic_callback,
            )
            self._in_stream.start()
            self._is_listening = True
            self.listening_started.emit()
        except Exception as exc:
            self._is_listening = False
            self.voice_error.emit(f"Microphone error: {exc}")

    def stop_listening(self, injected_wav: Path | None = None) -> None:
        if not self._is_listening:
            return
        self._is_listening = False
        if self._in_stream is not None:
            try:
                self._in_stream.stop()
                self._in_stream.close()
            except Exception:
                pass
            self._in_stream = None
        self.audio_level.emit(0.0)
        self.listening_stopped.emit()

        if injected_wav is not None and injected_wav.is_file():
            pcm = wav_file_to_pcm16(injected_wav, MIC_RATE)
        else:
            with self._lock:
                pcm = b"".join(self._pcm_chunks)
                self._pcm_chunks.clear()

        if len(pcm) < MIC_RATE // 4:  # < 0.125s of 16kHz PCM16
            self.voice_error.emit("No speech captured (too short).")
            return
        threading.Thread(target=self._transcribe_worker, args=(pcm,), daemon=True).start()

    def inject_pcm_for_test(self, wav_path: Path) -> None:
        """Load spoken WAV directly into the active mic buffer for E2E verification."""
        pcm = wav_file_to_pcm16(wav_path, MIC_RATE)
        with self._lock:
            self._pcm_chunks = [pcm]

    def _mic_callback(self, indata, frames, _time_info, _status) -> None:
        raw = bytes(indata)
        with self._lock:
            self._pcm_chunks.append(raw)
        if raw:
            samples = struct.unpack(f"<{len(raw) // 2}h", raw)
            rms = math.sqrt(sum(s * s for s in samples) / max(1, len(samples))) / 32768.0
            self.audio_level.emit(min(1.0, rms * 5.0))

    def _transcribe_worker(self, pcm: bytes) -> None:
        try:
            text = transcribe_pcm(pcm, MIC_RATE)
            if text:
                self.transcript_ready.emit(text)
            else:
                self.voice_error.emit("Could not detect speech in audio.")
        except Exception as exc:
            self.voice_error.emit(f"Transcription failed: {exc}")

    def speak(self, text: str, interrupt_previous: bool = True) -> None:
        if not self.voice_enabled or not text.strip():
            return
        if interrupt_previous:
            self.interrupt_speech()
        self._speak_q.put(text.strip())

    def interrupt_speech(self) -> None:
        """Immediately stop any queued or playing Gemini Live agent voice."""
        self._speak_cancel.set()
        while not self._speak_q.empty():
            try:
                self._speak_q.get_nowait()
            except queue.Empty:
                break
        if self._out_stream is not None:
            try:
                self._out_stream.abort()
                self._out_stream.close()
            except Exception:
                pass
            self._out_stream = None
        self.agent_speaking.emit(False, "")

    def _speaker_loop(self) -> None:
        while True:
            text = self._speak_q.get()
            self._speak_cancel.clear()
            self.agent_speaking.emit(True, text)
            stream = None
            try:
                stream = sd.RawOutputStream(samplerate=LIVE_OUT_RATE, channels=1, dtype="int16")
                stream.start()
                self._out_stream = stream

                def play_chunk(chunk: bytes) -> None:
                    if not self._speak_cancel.is_set() and self._out_stream is stream:
                        stream.write(chunk)

                prompt = f"Speak this update to the user naturally and concisely: {text}"
                asyncio.run(
                    _live_tts_async(
                        prompt,
                        model=self.live_model,
                        cancel_event=self._speak_cancel,
                        on_chunk=play_chunk,
                    )
                )
            except Exception as exc:
                if not self._speak_cancel.is_set():
                    self.voice_error.emit(f"Agent voice: {exc}")
            finally:
                if stream is not None:
                    try:
                        if self._speak_cancel.is_set():
                            stream.abort()
                        else:
                            stream.stop()
                        stream.close()
                    except Exception:
                        pass
                if self._out_stream is stream:
                    self._out_stream = None
                self.agent_speaking.emit(False, "")
