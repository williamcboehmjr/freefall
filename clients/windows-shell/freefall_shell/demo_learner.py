"""Show-Me Learning from Demonstration (LfD): watch user actions and save lessons to memory/experience."""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from typing import Any, Callable

import httpx

from .memory import record_experience, remember_fact, sanitize_memory_text
from .settings import get_ollama_base_url, list_ollama_models
from .win_open import foreground_display

_DEMO_TRIGGER_RE = re.compile(
    r"\b(?:watch\s+me|let\s+me\s+show\s+you|i(?:'ll| will)\s+show\s+you|show\s+you\s+how|"
    r"look\s+at\s+this|follow\s+along|watch\s+how\s+i|learn\s+how\s+i)\b",
    re.I,
)
_DEMO_STOP_RE = re.compile(
    r"^\s*(?:done|stop|stop\s+watching|that(?:'s| is)\s+it|finished|all\s+set|got\s+it)[.!]?\s*$",
    re.I,
)

_LESSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "workflow": {"type": "string"},
        "pitfall": {"type": "string"},
        "worked": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title", "workflow", "pitfall", "worked"],
}


def is_demo_request(text: str) -> bool:
    return bool(_DEMO_TRIGGER_RE.search((text or "").strip()))


def is_demo_stop(text: str) -> bool:
    return bool(_DEMO_STOP_RE.match((text or "").strip()))


def _element_under_cursor_mac(gx: float, gy: float) -> str:
    """Return a compact Accessibility role/label under global Quartz point (gx, gy), or ''."""
    if sys.platform != "darwin":
        return ""
    try:
        import ApplicationServices as AS

        sys_el = AS.AXUIElementCreateSystemWide()
        err, el = AS.AXUIElementCopyElementAtPosition(sys_el, float(gx), float(gy), None)
        if err != 0 or el is None:
            return ""
        parts: list[str] = []
        for attr in (AS.kAXRoleAttribute, AS.kAXTitleAttribute, AS.kAXDescriptionAttribute):
            e2, val = AS.AXUIElementCopyAttributeValue(el, attr, None)
            if e2 == 0 and val:
                s = str(val).strip()
                if s and s not in parts:
                    parts.append(s[:60])
        return " ".join(parts)[:100]
    except Exception:
        return ""


def _active_chrome_url_mac() -> str:
    if sys.platform != "darwin":
        return ""
    try:
        import subprocess

        res = subprocess.run(
            ["osascript", "-e", 'tell application "Google Chrome" to return URL of active tab of front window'],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        return (res.stdout or "").strip()[:160] if res.returncode == 0 else ""
    except Exception:
        return ""


def _mouse_buttons_down() -> int:
    """Return bitmask of currently pressed mouse buttons (bit 0 = left, bit 1 = right)."""
    if sys.platform == "darwin":
        try:
            import Quartz as Q

            mask = 0
            if Q.CGEventSourceButtonState(Q.kCGEventSourceStateCombinedSessionState, Q.kCGMouseButtonLeft):
                mask |= 1
            if Q.CGEventSourceButtonState(Q.kCGEventSourceStateCombinedSessionState, Q.kCGMouseButtonRight):
                mask |= 2
            return mask
        except Exception:
            return 0
    if sys.platform == "win32":
        try:
            import win32api

            mask = 0
            if win32api.GetAsyncKeyState(0x01) & 0x8000:
                mask |= 1
            if win32api.GetAsyncKeyState(0x02) & 0x8000:
                mask |= 2
            return mask
        except Exception:
            return 0
    return 0


class DemoRecorder:
    """Non-intrusive polling recorder capturing user clicks, elements, windows, and URLs."""

    def __init__(
        self,
        goal: str,
        *,
        max_events: int = 40,
        max_seconds: float = 180.0,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.goal = sanitize_memory_text((goal or "User demonstration").strip())
        self.max_events = max_events
        self.max_seconds = max_seconds
        self.on_event = on_event
        self.events: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_at = 0.0

    @property
    def is_recording(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def start(self) -> None:
        if self.is_recording:
            return
        self._stop.clear()
        self.events.clear()
        self._started_at = time.monotonic()
        self._thread = threading.Thread(target=self._loop, name="FreefallDemoRecorder", daemon=True)
        self._thread.start()

    def stop(self) -> list[dict[str, Any]]:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        return list(self.events)

    def _loop(self) -> None:
        from freefall.capture.displays import cursor_position, display_at, list_displays

        prev_mask = _mouse_buttons_down()
        last_click_t = 0.0
        while not self._stop.is_set():
            elapsed = time.monotonic() - self._started_at
            if elapsed >= self.max_seconds or len(self.events) >= self.max_events:
                break
            time.sleep(0.04)
            mask = _mouse_buttons_down()
            pressed = mask & ~prev_mask
            prev_mask = mask
            if not pressed:
                continue
            now = time.monotonic()
            if (now - last_click_t) < 0.18:
                continue
            last_click_t = now
            try:
                gx, gy = cursor_position()
            except Exception:
                continue
            displays = list_displays() or []
            disp = display_at(gx, gy, displays) or (displays[0] if displays else None)
            nx = round(((gx - disp.x) / disp.width_pt) * 1000) if disp and disp.width_pt > 0 else int(gx)
            ny = round(((gy - disp.y) / disp.height_pt) * 1000) if disp and disp.height_pt > 0 else int(gy)
            _wid, win_title, _d = foreground_display()
            url = _active_chrome_url_mac() if "chrome" in (win_title or "").lower() else ""
            el_label = _element_under_cursor_mac(gx, gy)
            btn = "right" if (pressed & 2) else "left"
            ev = {
                "step": len(self.events) + 1,
                "t": round(elapsed, 2),
                "action": f"{btn}_click",
                "x": max(0, min(1000, int(nx))),
                "y": max(0, min(1000, int(ny))),
                "window": sanitize_memory_text(str(win_title or "")[:80]),
                "url": sanitize_memory_text(url),
                "element": sanitize_memory_text(el_label),
            }
            self.events.append(ev)
            if self.on_event is not None:
                try:
                    self.on_event(ev)
                except Exception:
                    pass


def summarize_and_save_demo(
    goal: str,
    events: list[dict[str, Any]],
    *,
    provider: str = "ollama:qwen3.5:9b",
    ollama_base_url: str | None = None,
) -> dict[str, Any]:
    """Distill recorded demo clicks into a reusable memory.md workflow + experience.jsonl entry."""
    clean_goal = sanitize_memory_text((goal or "User demonstration").strip())
    if not events:
        return {"ok": False, "summary": "No clicks recorded during demo.", "events": 0}

    base = get_ollama_base_url(ollama_base_url)
    model = provider.split(":", 1)[1].strip() if provider.lower().startswith("ollama:") else ""
    if not model:
        avail = list_ollama_models(base, timeout=2.0)
        model = "qwen3.5:9b" if "qwen3.5:9b" in avail else (avail[0] if avail else "qwen3.5:9b")

    trace_json = json.dumps(events[:30], ensure_ascii=False, indent=2)[:3500]
    system = (
        "You are Freefall's Demo Learner. The user just demonstrated a workflow on their desktop.\n"
        "From the recorded click sequence (window, URL, Accessibility/UIA element, normalized 0..1000 coords), "
        "distill a concise, reusable lesson so you can repeat it reliably next time.\n"
        "Rules:\n"
        "- title: short name for the workflow.\n"
        "- workflow: 1-2 concrete sentences naming the exact site/app, button/element labels, and order of clicks.\n"
        "- pitfall: 1 short sentence on what mistake to avoid (or empty string if none).\n"
        "- worked: 2-4 crisp step strings."
    )
    user = f"User demo goal: {clean_goal}\n\nRecorded actions:\n{trace_json}"

    title = clean_goal[:80]
    workflow = ""
    pitfall = ""
    worked: list[str] = []

    try:
        from .opencode_model import is_opencode_or_openai_provider, openai_chat_as_ollama, resolve_openai_target

        if is_opencode_or_openai_provider(provider) or base.rstrip("/").lower().endswith("/v1"):
            if is_opencode_or_openai_provider(provider):
                b_url, m_id, key = resolve_openai_target(provider)
            else:
                b_url, m_id, key = base, model, None
            o_resp = openai_chat_as_ollama(
                b_url,
                m_id,
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                api_key=key,
                fmt=_LESSON_SCHEMA,
                think=False,
                num_predict=600,
                timeout=60.0,
            )
            raw = str(((o_resp.get("message") or {}).get("content")) or "").strip()
        else:
            payload = {
                "model": model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "stream": False,
                "think": True,
                "format": _LESSON_SCHEMA,
                "keep_alive": "15m",
                "options": {"temperature": 0.0, "num_ctx": 8192, "num_predict": 600},
            }
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(f"{base}/api/chat", json=payload)
            if resp.status_code >= 400:
                raw = ""
            else:
                raw = str(((resp.json().get("message") or {}).get("content")) or "").strip()
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                title = sanitize_memory_text(str(parsed.get("title") or title)[:100])
                workflow = sanitize_memory_text(str(parsed.get("workflow") or "").strip()[:320])
                pitfall = sanitize_memory_text(str(parsed.get("pitfall") or "").strip()[:220])
                worked = [sanitize_memory_text(str(w)[:140]) for w in (parsed.get("worked") or []) if str(w).strip()][:5]
    except Exception:
        pass

    if not workflow:
        steps = [
            f"{e.get('action')} {e.get('element') or ('(' + str(e.get('x')) + ',' + str(e.get('y')) + ')')} in {e.get('window') or 'screen'}"
            for e in events[:6]
        ]
        workflow = f"For '{clean_goal}': " + " -> ".join(steps)
        worked = steps

    remember_fact(f"{title}: {workflow}", category="Proven Workflows")
    if pitfall:
        remember_fact(f"{title}: {pitfall}", category="Known Pitfalls & Avoid")
    record_experience(
        task=clean_goal,
        status="done",
        lesson=workflow,
        turns=len(events),
        commands=len(events),
        duration_s=float(events[-1].get("t") or 0.0),
        worked=worked,
        failed=[pitfall] if pitfall else [],
        source="user-demo",
    )
    return {
        "ok": True,
        "title": title,
        "summary": f"Learned: {workflow}",
        "pitfall": pitfall,
        "events": len(events),
    }
