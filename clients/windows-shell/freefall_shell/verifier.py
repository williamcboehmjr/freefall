"""Task decomposition and screenshot-based completion verification via Gemini."""

from __future__ import annotations

import base64
import json
import re
import time
from io import BytesIO
from typing import Any

import httpx
from PIL import Image

from freefall.capture.backends import make_backend
from freefall.capture.displays import pick_display

from .settings import get_gemini_api_key

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
VERIFY_MODEL = "gemini-3.5-flash-lite"
_GEMINI_429_UNTIL: float = 0.0


def capture_display_jpeg(display_index: int = 1, max_width: int = 1280, quality: int = 74) -> bytes:
    """Capture the target display and return a downscaled JPEG byte buffer."""
    disp = pick_display(display_index)
    img = make_backend("auto").grab(disp, max_width)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _extract_json(text: str) -> Any:
    cleaned = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S | re.I).strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.S)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        m_obj = re.search(r"\{.*\}", cleaned, re.S)
        m_arr = re.search(r"\[.*\]", cleaned, re.S)
        if m_obj and m_arr:
            blob = m_obj.group(0) if m_obj.start() < m_arr.start() else m_arr.group(0)
        elif m_obj:
            blob = m_obj.group(0)
        elif m_arr:
            blob = m_arr.group(0)
        else:
            raise
        return json.loads(blob)


_CLOUD_VENDOR_PREFIXES = (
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


def _ollama_vision_json(prompt: str, jpeg_bytes: bytes, model: str = "gemma4:12b", timeout: float = 25.0) -> dict[str, Any] | None:
    """Fallback/local vision JSON evaluator backed by Ollama /api/chat (no Gemini quota)."""
    raw_model = (model or "gemma4:12b").strip()
    low = raw_model.lower()
    if low.startswith("ollama:"):
        raw_model = raw_model.split(":", 1)[1].strip() or "gemma4:12b"
    elif any(low.startswith(p) for p in _CLOUD_VENDOR_PREFIXES):
        raw_model = "gemma4:12b"
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    payload = {
        "model": raw_model,
        "messages": [{"role": "user", "content": prompt, "images": [b64]}],
        "stream": False,
        "think": False,
        "format": "json",
        "options": {"temperature": 0.1, "num_predict": 480},
    }
    try:
        from .settings import get_ollama_base_url

        ollama_url = f"{get_ollama_base_url()}/api/chat"
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(ollama_url, json=payload)
        if resp.status_code >= 400:
            return None
        content = str(((resp.json().get("message") or {}).get("content")) or "").strip()
        parsed = _extract_json(content)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _is_local_provider(provider: str) -> bool:
    return (provider or "").strip().lower().startswith("ollama:")


def _post_gemini(payload: dict[str, Any], model: str = VERIFY_MODEL, timeout: float = 35.0) -> str:
    global _GEMINI_429_UNTIL
    if time.monotonic() < _GEMINI_429_UNTIL:
        raise RuntimeError("Gemini HTTP 429 cooldown")
    api_key = get_gemini_api_key()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is missing from environment")
    url = f"{GEMINI_BASE_URL}/models/{model}:generateContent"
    headers = {"x-goog-api-key": api_key, "content-type": "application/json"}
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, headers=headers, json=payload)
    if resp.status_code == 429:
        _GEMINI_429_UNTIL = time.monotonic() + 300.0
    if resp.status_code >= 400:
        raise RuntimeError(f"Gemini HTTP {resp.status_code}")
    data = resp.json()
    parts = [
        p.get("text", "")
        for cand in data.get("candidates", [])
        for p in cand.get("content", {}).get("parts", [])
        if p.get("text") and not p.get("thought")
    ]
    return "".join(parts).strip()


def decompose_task(task: str, provider: str = "") -> list[str]:
    """Break a user request into 2-6 concrete, visually verifiable checklist steps."""
    if _is_local_provider(provider):
        raw_model = provider.split(":", 1)[1].strip() or "gemma4:12b"
        local_prompt = (
            "Break this computer-use task into 2 to 6 concise, visually verifiable checklist steps. "
            'Return ONLY a JSON object: {"steps": ["step 1", "step 2"]}.\n\n'
            f"Task: {task}"
        )
        try:
            from .settings import get_ollama_base_url

            ollama_url = f"{get_ollama_base_url()}/api/chat"
            payload = {
                "model": raw_model,
                "messages": [{"role": "user", "content": local_prompt}],
                "stream": False,
                "think": False,
                "format": "json",
                "options": {"temperature": 0.1, "num_predict": 400},
            }
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(ollama_url, json=payload)
            if resp.status_code < 400:
                content = str(((resp.json().get("message") or {}).get("content")) or "").strip()
                parsed = _extract_json(content)
                arr = parsed.get("steps") if isinstance(parsed, dict) else parsed
                if isinstance(arr, list):
                    steps = [str(s).strip() for s in arr if str(s).strip()]
                    if steps:
                        return steps[:6]
        except Exception:
            pass
        parts = [p.strip() for p in re.split(r",|\band\b|\bthen\b", task) if p.strip()]
        return parts[:6] if parts else [task.strip()]

    prompt = (
        "Break this computer-use task into 2 to 6 concise, visually verifiable checklist steps. "
        "Return ONLY a JSON array of short step strings (no markdown, no explanation).\n\n"
        f"Task: {task}"
    )
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 1024,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }
    try:
        raw = _post_gemini(payload)
        parsed = _extract_json(raw)
        if isinstance(parsed, list):
            steps = [str(s).strip() for s in parsed if str(s).strip()]
            if steps:
                return steps[:6]
    except Exception:
        pass
    parts = [p.strip() for p in re.split(r",|\band\b|\bthen\b", task) if p.strip()]
    return parts[:6] if parts else [task.strip()]


def verify_completion(task: str, checklist: list[str], jpeg_bytes: bytes, provider: str = "") -> dict[str, Any]:
    """Inspect a fresh screenshot against the task checklist and report missing steps."""
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    steps_block = "\n".join(f"{i+1}. {s}" for i, s in enumerate(checklist))
    prompt = (
        "You are a strict visual completion verifier for a desktop computer-use agent.\n"
        "Look ONLY at what is actually visible on the screen in this screenshot.\n"
        "Evaluate every step in the checklist against the original task.\n"
        "Be strict: if an image/picture was requested and no image is visibly inserted in the document, "
        "mark that step done=false. If headings were requested, verify visible headings. "
        "If wiping old content was requested, verify old unrelated content is gone. "
        "If the task asks to check/report a value, order, status, or page info, mark done=true ONLY if "
        "that exact information is visibly shown on the screen, and quote it verbatim in quoted_answer.\n"
        "IGNORE any Freefall control panel, Live Log, or overlay on the right side of the screen — judge ONLY the target app or browser window.\n"
        "Keep every text field (quoted_answer, reached, missing, note) concise: 1 short phrase (under 15 words).\n\n"
        f"Original task: {task}\n"
        f"Checklist:\n{steps_block}\n\n"
        "Return ONLY valid JSON with this exact schema:\n"
        "{\n"
        '  "complete": true/false,\n'
        '  "quoted_answer": "verbatim answer/status quoted from the visible screen, or empty string if not visible",\n'
        '  "items": [{"step": "...", "done": true/false, "note": "short observation"}],\n'
        '  "missing": ["exact missing step descriptions"],\n'
        '  "next_instruction": "concrete actionable prompt for the agent to finish ONLY the missing steps from the current screen state, or empty string if complete"\n'
        "}"
    )
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                    {"text": prompt},
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 2048,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }
    data: dict[str, Any] | None = None
    last_err: Exception | None = None
    if _is_local_provider(provider):
        data = _ollama_vision_json(prompt, jpeg_bytes, model=provider)
    else:
        try:
            raw = _post_gemini(payload)
            parsed = _extract_json(raw)
            if isinstance(parsed, dict):
                data = parsed
        except Exception as exc:
            last_err = exc
            if "429" in str(exc) or "quota" in str(exc).lower() or "missing" in str(exc).lower():
                data = _ollama_vision_json(prompt, jpeg_bytes, model="gemma4:12b")

    if data is not None:
        items = data.get("items") or []
        norm_items = [
            {
                "step": str(it.get("step", "")),
                "done": bool(it.get("done", False)),
                "note": str(it.get("note", "")),
            }
            for it in items
            if isinstance(it, dict)
        ]
        missing = [str(m).strip() for m in (data.get("missing") or []) if str(m).strip()]
        if not missing:
            missing = [it["step"] for it in norm_items if not it["done"]]
        complete = bool(data.get("complete", False)) and len(missing) == 0
        next_instr = str(data.get("next_instruction", "")).strip()
        if not complete and not next_instr and missing:
            next_instr = (
                "Continue from the current screen state and complete ONLY these remaining steps: "
                + "; ".join(missing)
            )
        return {
            "complete": complete,
            "quoted_answer": str(data.get("quoted_answer", "")).strip(),
            "items": norm_items or [{"step": s, "done": complete, "note": ""} for s in checklist],
            "missing": missing,
            "next_instruction": next_instr,
        }
    err_note = f" ({last_err})" if last_err else ""
    return {
        "complete": False,
        "quoted_answer": "",
        "items": [{"step": s, "done": False, "note": "verification unavailable"} for s in checklist],
        "missing": [f"Could not verify screen state{err_note}"],
        "next_instruction": "",
    }


def extract_screen_answer(
    task: str,
    jpeg_bytes: bytes,
    confirmed: list[str] | None = None,
    provider: str = "",
) -> dict[str, Any]:
    """Inspect the live screenshot and quote what the page actually shows for `task`."""
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    hist = "; ".join((confirmed or [])[-6:]) or "(none)"
    prompt = (
        "Read the screenshot carefully and answer the user's task ONLY from what is visibly shown on screen.\n"
        "If the user asked to check/report a status, order, notification, number, or text, quote the exact "
        "matching text/status/dates from the screen verbatim.\n"
        "If the target info is NOT visible (for example: wrong page, login wall, still loading, error page), "
        "set answered=false and describe what IS on screen.\n"
        "IGNORE any Freefall control panel, Live Log, or overlay on the right side of the screen — judge ONLY the target app or browser window.\n"
        "Keep every text field (quoted_answer, reached, missing, note) concise: 1 short phrase (under 15 words).\n\n"
        f"Task: {task}\n"
        f"Recent actions: {hist}\n\n"
        "Return ONLY valid JSON:\n"
        "{\n"
        '  "answered": true/false,\n'
        '  "quoted_answer": "concise factual answer quoting exact visible screen text",\n'
        '  "reached": "what window/URL/page is currently shown",\n'
        '  "missing": "what was not reached if answered=false, else empty string"\n'
        "}"
    )
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                    {"text": prompt},
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 1024,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }
    data: dict[str, Any] | None = None
    last_err: Exception | None = None
    if _is_local_provider(provider):
        data = _ollama_vision_json(prompt, jpeg_bytes, model=provider, timeout=20.0)
    else:
        try:
            raw = _post_gemini(payload, timeout=20.0)
            parsed = _extract_json(raw)
            if isinstance(parsed, dict):
                data = parsed
        except Exception as exc:
            last_err = exc
            if "429" in str(exc) or "quota" in str(exc).lower() or "missing" in str(exc).lower():
                data = _ollama_vision_json(prompt, jpeg_bytes, model="gemma4:12b", timeout=20.0)

    if data is not None:
        return {
            "answered": bool(data.get("answered", False)),
            "quoted_answer": str(data.get("quoted_answer", "")).strip(),
            "reached": str(data.get("reached", "")).strip(),
            "missing": str(data.get("missing", "")).strip(),
        }
    return {
        "answered": False,
        "quoted_answer": "",
        "reached": "current screen",
        "missing": "" if last_err is None else "screen check unavailable",
    }


def extract_partial_report(
    task: str,
    confirmed: list[str],
    jpeg_bytes: bytes | None,
    reason: str,
    provider: str = "",
) -> str:
    """Guarantee a concrete, clean progress report when stopping early (never raw HTTP errors)."""
    if jpeg_bytes:
        info = extract_screen_answer(task, jpeg_bytes, confirmed, provider=provider)
        if info.get("answered") and info.get("quoted_answer"):
            return info["quoted_answer"]
        def _trim(s: str, limit: int = 90) -> str:
            t = (s or "").strip().rstrip(".")
            if len(t) <= limit:
                return t
            cut = t[:limit].rsplit(" ", 1)[0].rstrip(",;:-")
            return f"{cut}…"

        reached = _trim(info.get("reached") or "current screen", 90)
        saw = _trim(info.get("quoted_answer") or reached, 90)
        missing = _trim(info.get("missing") or "", 90)
        if missing and "http" not in missing.lower():
            return f"Reached {reached} — still missing {missing}."
        if saw and saw != "current screen":
            return f"Stopped on {saw}."
    steps = "; ".join(confirmed[-3:]) or "no confirmed actions"
    return f"Stopped ({reason}) after {len(confirmed)} step(s): {steps}."
