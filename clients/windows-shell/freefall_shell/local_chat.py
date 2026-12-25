"""Fast local back-and-forth voice chat router backed by Ollama (e.g. gemma4:12b, zero cloud tokens)."""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.request
from typing import Any

from PySide6.QtCore import QObject, Signal

_PLATFORM_LABEL = "Mac" if sys.platform == "darwin" else "Windows PC"
_SYSTEM_PROMPT = (
    f"You are Freefall, a snappy, warm, concise local voice assistant running on the user's {_PLATFORM_LABEL}.\n"
    "Respond ONLY with a single JSON object (no markdown fences, no extra prose):\n"
    '{"reply": "<1-2 crisp natural spoken sentences>", "action": "<exact desktop task to run or empty string>"}\n'
    "Rules:\n"
    "- If the user asks a general question or chats (no mouse/keyboard/browser/app action needed), "
    'answer directly in "reply" and set "action": "".\n'
    "- If the user wants something done on their computer (open an app/website, click, type, scroll, check a screen, etc.), "
    'give a short natural confirmation in "reply" (e.g. "Opening Outlook in Chrome.") and put the clean instruction in "action".\n'
    '- Never include markdown symbols like ** or backticks inside "reply".'
)


def _extract_json_obj(raw: str) -> dict[str, Any]:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.S).strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = re.search(r"\{.*\}", s, flags=re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {"reply": s[:240], "action": ""}


_CLOUD_PREFIXES = (
    "gemini:",
    "gemini-computer-use:",
    "openai:",
    "anthropic:",
    "deepseek:",
    "openrouter:",
    "vercel:",
    "chatgpt:",
    "codex:",
)


def _clean_model_name(spec: str) -> str:
    clean = (spec or "").strip()
    low = clean.lower()
    if low.startswith("ollama:"):
        name = clean.split(":", 1)[1].strip()
        return name or "gemma4:12b"
    if any(low.startswith(p) for p in _CLOUD_PREFIXES):
        try:
            from .settings import list_ollama_models

            avail = list_ollama_models(timeout=1.0)
            if avail:
                return avail[0]
        except Exception:
            pass
        return "gemma4:12b"
    return clean or "gemma4:12b"


class LocalGemmaChat(QObject):
    """Rolling multi-turn local voice chat using Ollama /api/chat with think=False for low latency."""

    response_ready = Signal(str, str, float)  # reply, action, elapsed_ms
    error = Signal(str)

    def __init__(self, base_url: str | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        from .settings import get_ollama_base_url

        self._base_url = get_ollama_base_url(base_url)
        self._history: list[dict[str, str]] = []
        self._lock = threading.Lock()

    def set_base_url(self, base_url: str | None) -> None:
        from .settings import get_ollama_base_url

        self._base_url = get_ollama_base_url(base_url)

    def reset_history(self) -> None:
        with self._lock:
            self._history.clear()

    def chat_sync(self, user_text: str, model: str = "gemma4:12b", timeout: float = 20.0) -> tuple[str, str, float]:
        clean = (user_text or "").strip()
        if not clean:
            return "", "", 0.0
        from .opencode_model import is_opencode_or_openai_provider, openai_chat_as_ollama, resolve_openai_target

        with self._lock:
            hist = list(self._history[-8:])
        messages = [{"role": "system", "content": _SYSTEM_PROMPT}] + hist + [{"role": "user", "content": clean}]
        t0 = time.perf_counter()
        if is_opencode_or_openai_provider(model) or self._base_url.rstrip("/").lower().endswith("/v1"):
            if is_opencode_or_openai_provider(model):
                b_url, m_id, key = resolve_openai_target(model)
            else:
                b_url, m_id, key = self._base_url, _clean_model_name(model), None
            data = openai_chat_as_ollama(
                b_url,
                m_id,
                messages,
                api_key=key,
                fmt="json",
                think=False,
                num_predict=220,
                timeout=max(float(timeout), 45.0),
            )
        else:
            ollama_model = _clean_model_name(model)
            payload = {
                "model": ollama_model,
                "messages": messages,
                "stream": False,
                "think": False,
                "format": "json",
                "options": {"temperature": 0.3, "num_predict": 220},
            }
            req = urllib.request.Request(
                f"{self._base_url}/api/chat",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        ms = (time.perf_counter() - t0) * 1000.0
        content = str(((data.get("message") or {}).get("content")) or "").strip()
        obj = _extract_json_obj(content)
        reply = re.sub(r"\*\*(.+?)\*\*", r"\1", str(obj.get("reply") or "").strip()).strip()
        action = str(obj.get("action") or "").strip()
        if not reply and action:
            reply = f"On it: {action}."

        with self._lock:
            self._history.append({"role": "user", "content": clean})
            self._history.append({"role": "assistant", "content": reply or content[:160]})
            if len(self._history) > 8:
                self._history = self._history[-8:]
        return reply, action, ms

    def chat_async(self, user_text: str, model: str = "gemma4:12b") -> None:
        def _worker() -> None:
            try:
                reply, action, ms = self.chat_sync(user_text, model=model)
                if reply or action:
                    self.response_ready.emit(reply, action, ms)
            except Exception as exc:
                self.error.emit(f"Local Gemma chat error: {exc}")

        threading.Thread(target=_worker, name="FreefallLocalChat", daemon=True).start()
