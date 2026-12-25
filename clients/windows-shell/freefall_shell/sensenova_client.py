"""Local/LAN SenseNova-Decision-4B client powered by custom llama.cpp worker or HTTP API.

Provides:
- Persistent two-file `sensenova-decision-infer MODEL.gguf MMPROJ.gguf --worker` subprocess
  (CUDA on Windows/Linux, Metal on Apple Silicon macOS) with zero flashing console windows.
- Optional remote HTTP endpoint (`POST {url}/v1/decisions`) so macOS can share a Windows GPU.
- Single-forward-pass `locate_bbox()` for fast GUI click grounding and `decide_sync()` /
  `decide_async()` for local safety checks, turn-budgeting, and completion verification.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from .platform_utils import subprocess_creation_flags

_DEFAULT_HOME = Path.home() / ".freefall"
_BINARY_NAME = "sensenova-decision-infer.exe" if sys.platform == "win32" else "sensenova-decision-infer"
_DEFAULT_MAX_CTX = "8192"


def find_sensenova_binary(override: str = "") -> Path | None:
    """Locate the compiled `sensenova-decision-infer` binary on Windows, macOS, or Linux."""
    candidates: list[Path] = []
    ov = (override or "").strip()
    if ov:
        candidates.append(Path(ov).expanduser())
    env_bin = os.environ.get("SENSENOVA_DECISION_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin).expanduser())
    base = _DEFAULT_HOME / "sensenova-decision" / "build"
    for sub in ("windows", "macos", "cuda", "release"):
        candidates.append(base / sub / "bin" / _BINARY_NAME)
        candidates.append(base / sub / "bin" / "Release" / _BINARY_NAME)
    for c in candidates:
        if c.is_file():
            return c.resolve()
    which = shutil.which(_BINARY_NAME) or shutil.which("sensenova-decision-infer")
    return Path(which).resolve() if which else None


def find_sensenova_weights(
    model_override: str = "",
    mmproj_override: str = "",
) -> tuple[Path | None, Path | None]:
    """Locate SenseNova-Decision-4B GGUF weights and optional shared F16 mmproj projector."""
    model_path: Path | None = None
    mmproj_path: Path | None = None

    m_ov = (model_override or os.environ.get("SENSENOVA_DECISION_MODEL", "")).strip()
    if m_ov and Path(m_ov).expanduser().is_file():
        model_path = Path(m_ov).expanduser().resolve()

    p_ov = (mmproj_override or os.environ.get("SENSENOVA_DECISION_MMPROJ", "")).strip()
    if p_ov and Path(p_ov).expanduser().is_file():
        mmproj_path = Path(p_ov).expanduser().resolve()

    search_dirs = [
        _DEFAULT_HOME / "models" / "sensenova-decision-4b-q4",
        _DEFAULT_HOME / "models" / "sensenova-decision-4b-q8",
        _DEFAULT_HOME / "models" / "sensenova-decision-4b",
        _DEFAULT_HOME / "sensenova-decision" / "model_gguf",
    ]
    if model_path is None:
        for d in search_dirs:
            for name in (
                "SenseNova-Decision-4B-Q4_K_M.gguf",
                "SenseNova-Decision-4B-Q8_0.gguf",
                "model.gguf",
            ):
                cand = d / name
                if cand.is_file():
                    model_path = cand.resolve()
                    break
            if model_path is not None:
                break

    if mmproj_path is None and model_path is not None:
        for d in (model_path.parent, *search_dirs):
            cand = d / "mmproj-SenseNova-Decision-4B-F16.gguf"
            if cand.is_file():
                mmproj_path = cand.resolve()
                break

    return model_path, mmproj_path


def _normalize_url(raw: str) -> str:
    s = (raw or "").strip().rstrip("/")
    if not s:
        return ""
    if "://" not in s:
        s = f"http://{s}"
    return s


def _worker_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("SENSENOVA_DECISION_MAX_CTX", _DEFAULT_MAX_CTX)
    if sys.platform == "win32":
        cuda_roots = [
            os.environ.get("CUDA_PATH", ""),
            os.environ.get("CUDA_HOME", ""),
            r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.6",
            r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.4",
            r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.8",
        ]
        extra = [str(Path(r) / "bin") for r in cuda_roots if r and (Path(r) / "bin").is_dir()]
        if extra:
            env["PATH"] = ";".join(extra) + ";" + env.get("PATH", "")
    return env


def _parse_bbox_answer(ans: dict[str, Any]) -> tuple[float, float, float, float, float] | None:
    """Extract normalized (x1, y1, x2, y2, conf) in 0..1 space from a SenseNova bbox answer."""
    if not isinstance(ans, dict):
        return None
    raw_box = ans.get("bbox") if isinstance(ans.get("bbox"), dict) else ans.get("box")
    if isinstance(raw_box, dict):
        x1 = raw_box.get("x1", raw_box.get("left"))
        y1 = raw_box.get("y1", raw_box.get("top"))
        x2 = raw_box.get("x2", raw_box.get("right"))
        y2 = raw_box.get("y2", raw_box.get("bottom"))
    elif isinstance(raw_box, (list, tuple)) and len(raw_box) >= 4:
        x1, y1, x2, y2 = raw_box[0], raw_box[1], raw_box[2], raw_box[3]
    else:
        return None
    try:
        fx1, fy1, fx2, fy2 = float(x1), float(y1), float(x2), float(y2)
    except (TypeError, ValueError):
        return None
    scale = 1000.0 if max(abs(fx1), abs(fy1), abs(fx2), abs(fy2)) > 1.5 else 1.0
    nx1 = max(0.0, min(1.0, fx1 / scale))
    ny1 = max(0.0, min(1.0, fy1 / scale))
    nx2 = max(0.0, min(1.0, fx2 / scale))
    ny2 = max(0.0, min(1.0, fy2 / scale))
    if nx2 < nx1:
        nx1, nx2 = nx2, nx1
    if ny2 < ny1:
        ny1, ny2 = ny2, ny1
    conf = float(ans.get("confidence") if ans.get("confidence") is not None else 0.0)
    return nx1, ny1, nx2, ny2, conf


class SenseNovaClient:
    """Thread-safe client for SenseNova-Decision-4B (local `--worker` or remote HTTP API)."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        http_url: str = "",
        binary_path: str = "",
        model_path: str = "",
        mmproj_path: str = "",
    ) -> None:
        self.enabled = bool(enabled)
        self.http_url = _normalize_url(http_url)
        self._bin_override = binary_path
        self._model_override = model_path
        self._mmproj_override = mmproj_path
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._last_error: str = ""

    def status(self) -> dict[str, Any]:
        bin_p = find_sensenova_binary(self._bin_override)
        mod_p, mm_p = find_sensenova_weights(self._model_override, self._mmproj_override)
        if self.http_url:
            mode = "http"
            ready = self.enabled
        elif bin_p is not None and mod_p is not None:
            mode = "local-worker"
            ready = self.enabled
        else:
            mode = "missing"
            ready = False
        return {
            "enabled": self.enabled,
            "mode": mode,
            "ready": ready,
            "running": self._proc is not None and self._proc.poll() is None,
            "url": self.http_url,
            "binary": str(bin_p) if bin_p else "",
            "model": str(mod_p) if mod_p else "",
            "mmproj": str(mm_p) if mm_p else "",
            "error": self._last_error,
        }

    def is_available(self) -> bool:
        if not self.enabled:
            return False
        if self.http_url:
            return True
        bin_p = find_sensenova_binary(self._bin_override)
        mod_p, _ = find_sensenova_weights(self._model_override, self._mmproj_override)
        return bin_p is not None and mod_p is not None

    def _ensure_worker_locked(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        bin_p = find_sensenova_binary(self._bin_override)
        mod_p, mm_p = find_sensenova_weights(self._model_override, self._mmproj_override)
        if bin_p is None or mod_p is None:
            raise RuntimeError("SenseNova binary or GGUF weights not found")
        cmd = [str(bin_p), str(mod_p)]
        if mm_p is not None and mm_p != mod_p:
            cmd.append(str(mm_p))
        cmd.append("--worker")
        proc = subprocess.Popen(
            cmd,
            cwd=str(bin_p.parent),
            env=_worker_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            creationflags=subprocess_creation_flags(),
        )
        line = proc.stdout.readline() if proc.stdout else ""
        if not line:
            err = ""
            try:
                err = (proc.stderr.read() if proc.stderr else "").strip()[:400]
            except Exception:
                pass
            proc.kill()
            raise RuntimeError(f"SenseNova worker failed to start: {err or 'no ready signal'}")
        ready_obj = json.loads(line)
        if not ready_obj.get("ready"):
            proc.kill()
            raise RuntimeError(f"SenseNova worker did not signal ready: {ready_obj}")
        self._proc = proc
        self._last_error = ""
        return proc

    def _build_request(
        self,
        state_text: str,
        questions: dict[str, dict[str, Any]],
        jpeg_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            "state": state_text or "",
            "questions": questions,
        }
        if jpeg_bytes:
            b64 = base64.b64encode(jpeg_bytes).decode("ascii")
            req["images"] = [f"data:image/jpeg;base64,{b64}"]
        return req

    def decide_sync(
        self,
        state_text: str,
        questions: dict[str, dict[str, Any]],
        *,
        jpeg_bytes: bytes | None = None,
        timeout: float = 25.0,
    ) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("SenseNova is disabled")
        if self.http_url:
            payload = self._build_request(state_text, questions, jpeg_bytes)
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(f"{self.http_url}/v1/decisions", json=payload)
            if resp.status_code >= 400:
                self._last_error = f"HTTP {resp.status_code}"
                raise RuntimeError(f"SenseNova HTTP {resp.status_code}")
            self._last_error = ""
            return resp.json()

        payload = self._build_request(state_text, questions, jpeg_bytes)
        line = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with self._lock:
            proc = self._ensure_worker_locked()
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
            except Exception as exc:
                self._kill_locked()
                self._last_error = str(exc)
                raise RuntimeError(f"SenseNova write failed: {exc}") from exc
            resp_line = proc.stdout.readline()
            if not resp_line:
                self._kill_locked()
                self._last_error = "worker exited unexpectedly"
                raise RuntimeError("SenseNova worker exited unexpectedly")
            data = json.loads(resp_line)
            if isinstance(data, dict) and "error" in data:
                self._last_error = str(data.get("error"))
                raise RuntimeError(f"SenseNova error: {data.get('error')}")
            self._last_error = ""
            return data

    async def decide_async(
        self,
        state_text: str,
        questions: dict[str, dict[str, Any]],
        *,
        jpeg_bytes: bytes | None = None,
        timeout: float = 25.0,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.decide_sync,
            state_text,
            questions,
            jpeg_bytes=jpeg_bytes,
            timeout=timeout,
        )

    def locate_bbox(
        self,
        target: str,
        jpeg_bytes: bytes,
        *,
        timeout: float = 15.0,
        min_confidence: float = 0.05,
    ) -> dict[str, Any] | None:
        """Locate a UI element in a screenshot in a single forward pass; returns normalized 0..1 & 0..1000 center."""
        clean = (target or "").strip()
        if not clean or not jpeg_bytes or not self.is_available():
            return None
        t0 = time.perf_counter()
        questions = {
            "target": {
                "type": "bbox",
                "image": 0,
                "instructions": clean,
            }
        }
        try:
            data = self.decide_sync(
                f"Locate this UI element on the desktop screenshot: {clean}",
                questions,
                jpeg_bytes=jpeg_bytes,
                timeout=timeout,
            )
        except Exception:
            return None
        ms = (time.perf_counter() - t0) * 1000.0
        ans = (data.get("answers") or {}).get("target") or {}
        parsed = _parse_bbox_answer(ans)
        if parsed is None:
            return None
        x1, y1, x2, y2, conf = parsed
        if conf and conf < min_confidence:
            return None
        cx = (x1 + x2) * 0.5
        cy = (y1 + y2) * 0.5
        return {
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "cx": cx,
            "cy": cy,
            "cx_1000": max(0, min(1000, round(cx * 1000.0))),
            "cy_1000": max(0, min(1000, round(cy * 1000.0))),
            "confidence": conf,
            "ms": round(ms, 1),
        }

    def _kill_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._kill_locked()


_SINGLETON_LOCK = threading.Lock()
_SINGLETON: SenseNovaClient | None = None
_SINGLETON_SIG: tuple[bool, str, str, str, str] | None = None


def get_sensenova_client(settings: Any = None) -> SenseNovaClient:
    """Return a shared SenseNovaClient synchronized with current settings."""
    global _SINGLETON, _SINGLETON_SIG
    if settings is None:
        from .settings import load_settings

        settings = load_settings()
    sig = (
        bool(getattr(settings, "sensenova_enabled", True)),
        str(getattr(settings, "sensenova_url", "") or "").strip(),
        str(getattr(settings, "sensenova_bin", "") or "").strip(),
        str(getattr(settings, "sensenova_model", "") or "").strip(),
        str(getattr(settings, "sensenova_mmproj", "") or "").strip(),
    )
    with _SINGLETON_LOCK:
        if _SINGLETON is None or _SINGLETON_SIG != sig:
            if _SINGLETON is not None:
                _SINGLETON.close()
            _SINGLETON = SenseNovaClient(
                enabled=sig[0],
                http_url=sig[1],
                binary_path=sig[2],
                model_path=sig[3],
                mmproj_path=sig[4],
            )
            _SINGLETON_SIG = sig
        return _SINGLETON


def reset_sensenova_client() -> None:
    global _SINGLETON, _SINGLETON_SIG
    with _SINGLETON_LOCK:
        if _SINGLETON is not None:
            _SINGLETON.close()
        _SINGLETON = None
        _SINGLETON_SIG = None
