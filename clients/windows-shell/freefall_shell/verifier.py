"""Task decomposition and screenshot-based completion verification via Gemini."""

from __future__ import annotations

import base64
import json
import re
from io import BytesIO
from typing import Any

import httpx
import mss
from PIL import Image

from freefall.capture.displays import pick_display

from .settings import get_gemini_api_key

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
VERIFY_MODEL = "gemini-3.5-flash-lite"


def capture_display_jpeg(display_index: int = 1, max_width: int = 1280, quality: int = 74) -> bytes:
    """Capture the target display and return a downscaled JPEG byte buffer."""
    disp = pick_display(display_index)
    region = {
        "left": int(disp.x),
        "top": int(disp.y),
        "width": int(disp.width_pt),
        "height": int(disp.height_pt),
    }
    with mss.MSS() as sct:
        shot = sct.grab(region)
    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    if img.width > max_width:
        new_h = max(1, round(img.height * max_width / img.width))
        img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _extract_json(text: str) -> Any:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.S)
    if fence:
        cleaned = fence.group(1).strip()
    return json.loads(cleaned)


def _post_gemini(payload: dict[str, Any], model: str = VERIFY_MODEL, timeout: float = 35.0) -> str:
    api_key = get_gemini_api_key()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is missing from environment")
    url = f"{GEMINI_BASE_URL}/models/{model}:generateContent"
    headers = {"x-goog-api-key": api_key, "content-type": "application/json"}
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, headers=headers, json=payload)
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


def decompose_task(task: str) -> list[str]:
    """Break a user request into 2-6 concrete, visually verifiable checklist steps."""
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


def verify_completion(task: str, checklist: list[str], jpeg_bytes: bytes) -> dict[str, Any]:
    """Inspect a fresh screenshot against the task checklist and report missing steps."""
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    steps_block = "\n".join(f"{i+1}. {s}" for i, s in enumerate(checklist))
    prompt = (
        "You are a strict visual completion verifier for a desktop computer-use agent.\n"
        "Look ONLY at what is actually visible on the screen in this screenshot.\n"
        "Evaluate every step in the checklist against the original task.\n"
        "Be strict: if an image/picture was requested and no image is visibly inserted in the document, "
        "mark that step done=false. If headings were requested, verify visible headings. "
        "If wiping old content was requested, verify old unrelated content is gone.\n\n"
        f"Original task: {task}\n"
        f"Checklist:\n{steps_block}\n\n"
        "Return ONLY valid JSON with this exact schema:\n"
        "{\n"
        '  "complete": true/false,\n'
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
    try:
        raw = _post_gemini(payload)
        data = _extract_json(raw)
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
            "items": norm_items or [{"step": s, "done": complete, "note": ""} for s in checklist],
            "missing": missing,
            "next_instruction": next_instr,
        }
    except Exception as exc:
        return {
            "complete": False,
            "items": [{"step": s, "done": False, "note": "verification error"} for s in checklist],
            "missing": [f"Verification check failed ({exc})"],
            "next_instruction": "",
        }
