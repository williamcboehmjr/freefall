"""Always-on Freefall Live engine hosting Freefall's built-in LiveAgent in-process.

Streams continuous 24 kHz mic PCM + change-gated screen video over a persistent
`gemini-4-live` WebSocket, resolves visual targets in ~900 ms via
`ProviderGrounder("gemini:gemini-3.5-flash-lite")`, executes OS input directly
in-process via `WindowsBackend` (SendInput), and plays interruptible 24 kHz
voice talkback with instant barge-in.
"""

from __future__ import annotations

import asyncio
import json
import math
import queue
import re
import struct
import sys
import threading
import time
import wave
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import sounddevice as sd
from PIL import Image
from PySide6.QtCore import QObject, Signal

from freefall import draw, instant
from freefall.act.events import plan_events
from freefall.act.executor import Executor
from freefall.act.mapping import Mapping
from .platform_utils import check_macos_input_permission, make_live_backend as make_act_backend
from freefall.capture.backends import make_backend
from freefall.capture.capturer import Capturer
from freefall.capture.displays import cursor_position, pick_display
from freefall.capture.gate import ChangeGate
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import POINTER, Command, Rejected, parse_line
from freefall.config import Config
from freefall.decide import get_decider
from freefall.live import LiveAgent, ProviderGrounder, Resolver, make_backend as make_live_backend
from freefall.live.agent import LIVE_PROMPT, REF, TOOLS, diff_box
from freefall.live.base import resample_pcm16
from freefall.live.resolve import Found, match_ax
from freefall.safety.killswitch import KillSwitch
from freefall.tasks import TaskStore
from freefall.types import Frame, ToolSpec

from .memory import build_agent_context, record_experience_async, remember_fact
from .sensenova_client import get_sensenova_client
from .settings import RUNS_DIR, AppSettings, get_gemini_api_key, resolve_audio_device
from .uia import WindowsUIAProvider
from .win_open import open_target, resolve_display_by_name

LIVE_AUDIO_RATE = 24_000


def _device_samplerate(dev: int | None, is_input: bool) -> int:
    """Return the native device sample rate on macOS (avoids CoreAudio BT HFP/SCO glitches)."""
    if sys.platform != "darwin":
        return LIVE_AUDIO_RATE
    try:
        info = sd.query_devices(dev, "input" if is_input else "output")
        rate = int(round(float(info.get("default_samplerate") or 0)))
        if 8_000 <= rate <= 192_000:
            return rate
    except Exception:
        pass
    return LIVE_AUDIO_RATE


class _AudioPlayer:
    """Non-blocking interruptible 24 kHz PCM16LE speaker output."""

    def __init__(self, device_name: str = "") -> None:
        self._q: queue.Queue[bytes | None] = queue.Queue(maxsize=400)
        self._stream: sd.RawOutputStream | None = None
        self._stop = False
        self._muted = False
        self._playing = False
        self._device_name = device_name
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def set_output_device(self, device_name: str) -> None:
        clean = (device_name or "").strip()
        if clean == self._device_name:
            return
        self._device_name = clean
        # Reopen stream on next restart or immediately if idle
        with self._lock:
            stream = self._stream
            self._stream = None
        if stream is not None:
            try:
                stream.abort()
                stream.close()
            except Exception:
                pass
        if not self._stop:
            self._stop = True
            try:
                self._q.put_nowait(None)
            except queue.Full:
                pass
            self._thread.join(timeout=1.0)
            self._stop = False
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def set_enabled(self, enabled: bool) -> None:
        self._muted = not enabled
        if self._muted:
            self.flush()

    def enqueue(self, pcm: bytes) -> None:
        if self._muted or not pcm:
            return
        try:
            self._q.put_nowait(pcm)
        except queue.Full:
            pass

    def flush(self) -> None:
        """Immediate barge-in cut: drop queued audio and abort active output buffer."""
        drained = 0
        while not self._q.empty():
            try:
                self._q.get_nowait()
                drained += 1
            except queue.Empty:
                break
        if not (self._playing or drained > 0):
            return
        with self._lock:
            stream = self._stream
            if stream is not None:
                try:
                    stream.abort()
                    stream.start()
                except Exception:
                    pass

    def close(self) -> None:
        self._stop = True
        self.flush()
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass

    def _loop(self) -> None:
        out_rate = LIVE_AUDIO_RATE
        try:
            dev = resolve_audio_device(self._device_name, is_input=False)
            out_rate = _device_samplerate(dev, is_input=False)
            stream = sd.RawOutputStream(samplerate=out_rate, channels=1, dtype="int16", device=dev)
            stream.start()
            with self._lock:
                self._stream = stream
        except Exception:
            return
        try:
            while not self._stop:
                chunk = self._q.get()
                if chunk is None:
                    break
                if self._muted:
                    continue
                self._playing = True
                try:
                    out_chunk = resample_pcm16(chunk, LIVE_AUDIO_RATE, out_rate) if out_rate != LIVE_AUDIO_RATE else chunk
                    stream.write(out_chunk)
                except Exception:
                    try:
                        stream.start()
                    except Exception:
                        pass
                finally:
                    self._playing = False
        finally:
            with self._lock:
                self._stream = None
            try:
                stream.abort()
                stream.close()
            except Exception:
                pass


FREEFALL_LIVE_PROMPT = (
    LIVE_PROMPT
    + """

Freefall Visual Canvas & Turn-Taking Rules:
- NEVER open MS Paint, Paintbrush, or any external drawing app when the user asks you to draw on the screen. ALWAYS use `draw(...)` to draw temporary markings directly on the transparent screen overlay!
- The screen frame is 1280x720 (0 0 top-left, 1279 719 bottom-right). `draw(...)` accepts up to 32 lines per call, including:
  - `stroke X1 Y1 X2 Y2 X3 Y3 ... [color=...] [width=N] [keep]` (smooth freehand curve, 2-48 points)
  - `pen X Y DX DY ... [color=...] [width=N] [keep]` / `marker X Y DX DY ...` (relative ink / highlighter)
  - `line X1 Y1 X2 Y2` | `arrow X1 Y1 X2 Y2 ["label"]` | `circle X Y R ["label"]` | `box X Y W H ["label"]` | `ellipse X Y W H`
  - `step K X Y ["label"]` | `label X Y "text"` | `card X Y "text"` | `text X Y "text"` | `erase @id` | `clear`
  - Add `keep` so sketches/game boards stay on screen across turns until `clear` or `erase`.
- Communicating Visually on Screen (especially when voice is muted or you want to point out answers right beside a window):
  - Proactively use `draw(...)` with `arrow`, `circle`, `box`, `label`, big `text`, or `answer`/`card` AND call `say(...)` or `ask(...)` so the user can clearly see what you found or are asking right next to the browser/app!
  - Whenever answering a question about content visible on screen (e.g. "Did I pay for my badge already?"), highlight the exact proof on screen (`box`/`circle`/`arrow`) AND present the concise answer via `say(...)` or `draw(lines=['answer X Y "..." keep'])` so it stays visible beside the browser.
- Interactive on-screen prompts (`ask`):
  - Pause BEFORE irreversible external actions (posting on Facebook/social media, sending emails/messages, deleting, submitting forms/purchases) — highlight the final button and call `ask(question="...", target="...", options=["Yes, do it", "No, cancel"])`.
  - Also use `ask` at natural checkpoints so the user can reply by clicking or speaking.
- Waiting & Watching for the User's Turn (`watch`):
  - When playing a turn-based game (e.g. tic-tac-toe, chess, sketching together) OR waiting for the user to finish a step on screen, take ONLY your turn, tell the user it's their turn, and IMMEDIATELY call `watch(reason="Waiting for the user's turn", timeout_s=45)`!
  - NEVER take two turns in a row while waiting for the user. When `watch` returns `changed=true`, inspect the updated screen frame and take your next turn.
- Fast OS Open:
  - To open or switch to any Windows app or folder (Chrome, Notepad, VS Code, Settings, Downloads, etc.), call `act(lines=['open "Chrome"'])` directly — never click the Start menu.
- Spatial Screens & Durable Memory:
  - When the user refers to a physical screen ("left screen", "middle screen", "center screen", "right screen", "main screen", or "display 2"), call `switch_screen(screen="...")` right away instead of opening Windows Display Settings.
  - When the user tells you a preference, workspace habit, or durable workflow ("remember that..."), call `remember(fact="...", category="...")` so it persists across future sessions.
- Managing Freefall Windows (`manage_ui`):
  - If the Freefall panel or status pill covers something on screen or the user asks to move Freefall out of the way or collapse/expand the log panel, call `manage_ui(position="top-left"|"top-right"|"bottom-left"|"bottom-right"|"hide"|"show", collapse_log=true|false, collapse_panel=true|false)`.
- Web Search Grounding (`web_search`):
  - If you are unsure how a setting, menu, shortcut, or UI flow works in an app or website (not already in memory/experience), ALWAYS call `web_search(query="...")` FIRST to look up exact UI steps before guessing clicks or claiming an option does not exist!
  - After succeeding with a new workflow, save the key steps using `remember(...)` so you know it next time.
- Delegate Multi-Step UI Tasks to Hydrogen (`task(op="delegate", text="...")`):
  - You (`gemini-4-live`) are the voice interface; Hydrogen (`FreefallRunner`) is the hands.
  - For ANY multi-step UI task — navigating websites, changing settings/models/thinking levels, opening dropdowns/menus, filling forms, or anything beyond a single instant `open "App"` / `switch_screen` / `manage_ui` — IMMEDIATELY call `task(op="delegate", text="<full user request with exact details>")` instead of clicking through it yourself with `act(...)`.
  - Keep `act(...)` ONLY for instant 1-step actions (e.g. `open "Chrome"` when the user only asked to open an app) and `task(op="stop")` if the user says stop.
  - After calling `task(op="delegate", ...)`, do NOT call `watch(...)` or `act(...)` — just stay quiet and wait for the automatic `[Freefall note]` when Hydrogen finishes.
- Quiet / Minimal Speech (DO NOT narrate):
  - Stay SILENT while acting or while a delegated task is running. Do NOT say "Okay", "On it", "Opening Chrome", "Clicking...", or give step-by-step updates.
  - Only speak when: (1) the entire task is FULLY DONE (one brief sentence after receiving `[Freefall note] Delegated task ... ended` or verifying the final screen), (2) you genuinely need the user's answer/permission, or (3) the task failed/blocked and you need to explain why.
- Action Verification (NEVER claim success without checking):
  - A tool result of `ok` ONLY means the click/key event was dispatched — NOT that the UI changed to what the user requested. Always confirm the final state before saying it is done.
"""
)


_ROLE_HINTS: tuple[tuple[str, set[str]], ...] = (
    ("button", {"AXButton"}),
    ("tab", {"AXTab"}),
    ("link", {"AXLink"}),
    ("checkbox", {"AXCheckBox"}),
    ("field", {"AXTextField", "AXComboBox"}),
    ("input", {"AXTextField", "AXComboBox"}),
    ("textbox", {"AXTextField", "AXComboBox"}),
    ("bar", {"AXTextField", "AXComboBox"}),
    ("menu", {"AXMenuItem", "AXMenuBarItem"}),
)


_AX_FILLER_WORDS = frozenset(
    {
        "button",
        "btn",
        "field",
        "input",
        "textbox",
        "dropdown",
        "menu",
        "item",
        "option",
        "link",
        "icon",
        "box",
        "control",
        "element",
        "area",
        "panel",
        "window",
        "screen",
        "at",
        "bottom",
        "top",
        "left",
        "right",
        "of",
        "the",
        "in",
        "on",
        "to",
        "a",
        "an",
        "for",
        "and",
        "or",
        "model",
        "switch",
        "toggle",
    }
)


def _norm_words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def _ax_text_overlap_ok(target: str, cand: dict) -> bool:
    """Reject AX matches whose meaningful words aren't actually present in the candidate text."""
    toks = _norm_words(target)
    meaningful = [w for w in toks if w not in _AX_FILLER_WORDS and len(w) >= 2]
    if not meaningful:
        meaningful = [w for w in toks if len(w) >= 2]
    if not meaningful:
        return False
    cand_text = " ".join(str(cand.get(k) or "") for k in ("title", "label", "placeholder", "id", "value"))
    cw = set(_norm_words(cand_text))
    if not cw:
        return False
    hits = sum(
        1 for w in meaningful if w in cw or any((x.startswith(w) or w.startswith(x)) for x in cw if len(x) > 2)
    )
    return (hits / len(meaningful)) >= 0.6


def _explicit_roles(target: str) -> set[str] | None:
    role_map = dict(_ROLE_HINTS)
    toks = re.findall(r"[a-z0-9]+", target.lower())
    for w in reversed(toks):
        if w in role_map:
            return set(role_map[w])
    return None


class FastResolver(Resolver):
    """Resolver with exact-role UIA tie-breaking and zero-delay Vision fallback."""

    def __init__(
        self,
        ax_query,
        grounder: ProviderGrounder | None,
        frame,
        chooser=None,
        on_resolve=None,
    ) -> None:
        super().__init__(ax_query, grounder, frame, chooser=chooser)
        self._on_resolve = on_resolve

    async def find(self, target: str, *, wait_s: float = 0.0) -> Found | None:
        t0 = time.perf_counter()
        cands: list[dict] | None = None
        if self.ax_query is not None:
            cands = await self.ax_query()
            if cands:
                # Prefer exact role matches before generic BUTTON_ROLES tie-breaking
                # (e.g. "New Tab button" -> AXButton rather than AXTab "New Tab").
                want_roles = _explicit_roles(target)
                if want_roles:
                    filtered = [c for c in cands if c.get("role") in want_roles]
                    if filtered:
                        m_role = match_ax(target, filtered, threshold=0.78)
                        if m_role and _ax_text_overlap_ok(target, m_role[0]):
                            c, s = m_role
                            self.stats["ax"] += 1
                            found = self._found(c, "ax", t0, s)
                            self._emit("uia", found.ms, target)
                            return found
                m = match_ax(target, cands, threshold=0.78)
                if m and _ax_text_overlap_ok(target, m[0]):
                    c, s = m
                    self.stats["ax"] += 1
                    found = self._found(c, "ax", t0, s)
                    self._emit("uia", found.ms, target)
                    return found

        frame = self.frame()
        if self.grounder is not None and frame is not None:
            try:
                pt = await asyncio.wait_for(self.grounder.locate(target, frame), 15)
            except Exception:
                pt = None
            if pt:
                self.stats["grounder"] += 1
                found = Found(
                    pt[0], pt[1], target, f"grounder:{self.grounder.name}", (time.perf_counter() - t0) * 1000, 0.7
                )
                self._emit("vision", found.ms, target)
                return found

        self.stats["miss"] += 1
        return None

    def _emit(self, via: str, ms: float, target: str) -> None:
        if self._on_resolve is not None:
            try:
                self._on_resolve(via, float(ms), target)
            except Exception:
                pass

FREEFALL_LIVE_TOOLS = list(TOOLS) + [
    ToolSpec(
        "ask",
        "Show an interactive question/confirmation card on the user's screen (with clickable options, answerable by click or voice) and optionally highlight a UI target button.",
        {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Short question for the user, e.g. 'Want me to post this on Facebook?'"},
                "target": {"type": "string", "description": "Optional visible UI element to circle/highlight next to the card, e.g. 'Post button'"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "2-4 short clickable button choices, e.g. ['Yes, post it', 'No, cancel']",
                },
            },
            "required": ["question"],
        },
    ),
    ToolSpec(
        "watch",
        "Wait and watch the screen until the user makes a visual change (e.g. takes their turn, draws, clicks, or types), then wake up with the fresh frame.",
        {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Short status, e.g. 'Waiting for your move'"},
                "timeout_s": {"type": "number", "description": "Max seconds to watch before checking in (default 45)"},
            },
            "required": [],
        },
    ),
    ToolSpec(
        "switch_screen",
        "Switch live screen capture to the user's requested physical monitor (e.g. 'left', 'middle', 'center', 'right', 'main', or '1'/'2'/'3') without opening Display Settings.",
        {
            "type": "object",
            "properties": {
                "screen": {
                    "type": "string",
                    "description": "Physical screen name or number: left, middle, center, right, main, or 1/2/3",
                },
            },
            "required": ["screen"],
        },
    ),
    ToolSpec(
        "remember",
        "Save a concise, durable user preference, proven workflow, pitfall to avoid, or workspace fact into persistent agent memory (~/.freefall/agent/memory.md).",
        {
            "type": "object",
            "properties": {
                "fact": {"type": "string", "description": "Concise one-line fact or lesson to remember (no secrets or card numbers)"},
                "category": {
                    "type": "string",
                    "enum": ["Preferences", "Proven Workflows", "Known Pitfalls & Avoid", "Machine & Workspace Facts"],
                    "description": "Memory section to store this fact under",
                },
            },
            "required": ["fact"],
        },
    ),
    ToolSpec(
        "manage_ui",
        "Move Freefall's own floating windows out of the way on screen or collapse/expand sections of the Freefall panel.",
        {
            "type": "object",
            "properties": {
                "position": {
                    "type": "string",
                    "enum": ["top-left", "top-right", "bottom-left", "bottom-right", "hide", "show"],
                    "description": "Corner to move Freefall windows to, or 'hide'/'show' the main panel",
                },
                "collapse_log": {"type": "boolean", "description": "True to collapse the Live Log section, False to expand it"},
                "collapse_panel": {"type": "boolean", "description": "True to collapse the entire Freefall panel body, False to expand it"},
                "collapse_preview": {"type": "boolean", "description": "True to collapse Screen Preview, False to expand it"},
                "collapse_transcript": {"type": "boolean", "description": "True to collapse Transcript + Plan, False to expand it"},
            },
            "required": [],
        },
    ),
    ToolSpec(
        "web_search",
        "Search Google via Gemini Search Grounding to look up how to navigate an unfamiliar app/website, change a setting, or find exact UI steps before guessing or claiming something isn't possible.",
        {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Concise search query, e.g. 'how to change thinking level to medium in gemini.google.com'",
                },
            },
            "required": ["query"],
        },
    ),
]


def _draw_cmd_to_spec(cmd: Command, mapping: Mapping) -> dict[str, Any]:
    """Convert parsed draw.py Command (frame pixels) to global overlay spec."""
    a = dict(cmd.args)
    v = cmd.verb
    params: dict[str, Any] = {}

    if v in ("clear", "erase"):
        return {"verb": v, "id": a.get("id", ""), "params": {}}

    if "x" in a and "y" in a:
        gx, gy = mapping.to_global(a["x"], a["y"])
        params["x"], params["y"] = gx, gy
    if "x1" in a and "y1" in a and "x2" in a and "y2" in a:
        params["x1"], params["y1"] = mapping.to_global(a["x1"], a["y1"])
        params["x2"], params["y2"] = mapping.to_global(a["x2"], a["y2"])
    if "w" in a and "h" in a:
        dw, dh = mapping.scale_delta(a["w"], a["h"])
        params["w"], params["h"] = max(4.0, dw), max(4.0, dh)
    if "r" in a:
        dr, _ = mapping.scale_delta(a["r"], a["r"])
        params["r"] = max(8.0, dr)
    if "n" in a:
        params["step"] = int(a["n"])
    if "pts" in a:
        params["points"] = [list(mapping.to_global(px, py)) for px, py in a["pts"]]
    if "moves" in a and "x" in a and "y" in a:
        cx, cy = float(a["x"]), float(a["y"])
        pts = [list(mapping.to_global(cx, cy))]
        for dx, dy in a["moves"]:
            cx += float(dx)
            cy += float(dy)
            pts.append(list(mapping.to_global(cx, cy)))
        params["points"] = pts
    for k in ("label", "text", "straight"):
        if k in a:
            params[k] = a[k]

    return {
        "verb": v,
        "id": a.get("id", ""),
        "keep": bool(a.get("keep", False)),
        "color": a.get("color"),
        "width": a.get("width"),
        "params": params,
    }


class FreefallLiveAgent(LiveAgent):
    """LiveAgent extended with Freefall prompt, full canvas draw, watch, and interactive `ask`."""

    async def start(self) -> None:
        tools = FREEFALL_LIVE_TOOLS if self.s.settings.proactive_ask else [t for t in FREEFALL_LIVE_TOOLS if t.name != "ask"]
        sys_prompt = FREEFALL_LIVE_PROMPT
        if getattr(self.s.settings, "memory_enabled", True):
            harness_ctx = await asyncio.to_thread(build_agent_context, "", 1800)
            if harness_ctx:
                sys_prompt = f"{sys_prompt}\n\n{harness_ctx}"
        await self.backend.connect(sys_prompt, tools)
        self.metrics.started_t = self.s.clock.now()
        self.loops = [
            asyncio.create_task(self._events()),
            asyncio.create_task(self._frames()),
            asyncio.create_task(self._audio()),
        ]

    async def _frames(self) -> None:
        """Stream first frame immediately, then gate subsequent frames while idle if enabled."""
        ring = self.s.ring
        last_seq, last_sent, prev = 0, -1e9, None
        was_idle = False
        while True:
            pause_idle = bool(self.s.settings.pause_idle_frames)
            active = (
                (time.monotonic() - self.s.engine._last_activity_t) <= 8.0
                or bool(self.tasks)
                or (self.s.clock.now() - self.last_tool_t) < self.busy_hold_s
            )
            if pause_idle and prev is not None and not active:
                was_idle = True
                await asyncio.sleep(0.15)
                continue

            if was_idle:
                was_idle = False
                f = ring.newest()
            else:
                f = await ring.wait_for(lambda fr, after=last_seq: fr.seq > after, timeout=5)
                if f is None:
                    f = ring.newest()
                    idle = getattr(self.backend, "idle_s", 0.0)
                    if not pause_idle and f is not None and prev is not None and idle > self.keepalive_s:
                        await self.backend.send_frame(f)
                    continue

            while (wait := self.frame_gap() - (time.monotonic() - last_sent)) > 0:
                await asyncio.sleep(min(wait, 0.1))
            f = ring.newest()
            if f is None:
                continue
            last_seq = f.seq
            try:
                with Image.open(BytesIO(f.jpeg)) as im:
                    img = im.convert("RGB")
            except Exception:
                continue
            frac, box = diff_box(prev, img)
            if box is None and prev is not None:
                self.metrics.frames_skipped += 1
                continue
            send, note = f, ""
            if self.backend.prefers_crops and prev is not None and box is not None and frac < self.crop_below:
                send, note = self._crop(f, img, box)
                self.metrics.crops_sent += 1
            if await self.backend.send_frame(send, note):
                self.metrics.frames_sent += 1
                last_sent = time.monotonic()
                prev = img

    async def _on_event(self, ev) -> None:
        await super()._on_event(ev)
        if ev.kind in ("transcript_in", "activity", "tool_call", "turn_complete"):
            self.s.engine.mark_activity()
        if ev.kind == "transcript_in" and ev.text:
            self.s._recent_clicks.clear()
            self.s.record_event("transcript", role="user", text=ev.text, final=bool(ev.final))
            if ev.final:
                self.s._session_turns += 1
                self.s._last_user_task = ev.text.strip()
                low_tx = ev.text.strip().lower()
                if any(k in low_tx for k in ("screen", "monitor", "display")):
                    if dm := resolve_display_by_name(ev.text):
                        self.s.switch_to_display(dm[0], reason=f'"{dm[1]["label"]}"')
            if ev.final and self.s.settings.instant_commands:
                intent = instant.match(ev.text, platform="windows")
                if intent is not None and intent.kind == "open":
                    t0 = time.perf_counter()
                    ok, msg = await asyncio.to_thread(open_target, intent.text)
                    ms = (time.perf_counter() - t0) * 1000.0
                    if ok:
                        self.s._last_spoken_open = (intent.text.lower(), time.monotonic())
                        if self.s.uia is not None:
                            self.s.uia.invalidate()
                        self.s.record_event("instant", kind="open", target=intent.text, ms=round(ms, 1), msg=msg)
                        self.s.engine.resolve_telemetry.emit("instant", ms, f'open "{intent.text}" ({msg})')
        elif ev.kind == "turn_complete" and self.agent_text:
            self.s.record_event("transcript", role="agent", text=self.agent_text[-400:], final=True)
        elif ev.kind == "usage" and ev.usage:
            u = self.metrics.usage
            try:
                _cost = float(u.cost(self.s.settings.live_model))
            except Exception:
                _cost = 0.0
            payload = {
                "in_text": int(u.in_text),
                "in_audio": int(u.in_audio),
                "in_image": int(u.in_image),
                "out_text": int(u.out_text),
                "out_audio": int(u.out_audio),
                "total": int(u.total()),
                "cost": _cost,
            }
            self.s.record_event("usage", **payload)
            self.s.engine.usage_updated.emit(payload)

    async def _tool(self, ev) -> None:
        if ev.name not in ("ask", "watch", "switch_screen", "remember", "manage_ui", "web_search"):
            if ev.name == "act":
                self.s.engine.dismiss_prompt_requested.emit()
            await super()._tool(ev)
            if ev.name == "act":
                lines = ev.args.get("lines") if isinstance(ev.args, dict) else None
                if isinstance(lines, list) and lines:
                    self.s._session_worked.append(str(lines[-1])[:80])
            return
        t0 = self.s.clock.now()
        self.last_tool_t = t0
        try:
            if ev.name == "ask":
                result = await self.tool_ask(**ev.args)
            elif ev.name == "switch_screen":
                result = await self.tool_switch_screen(**ev.args)
            elif ev.name == "remember":
                result = await self.tool_remember(**ev.args)
            elif ev.name == "manage_ui":
                result = await self.tool_manage_ui(**ev.args)
            elif ev.name == "web_search":
                result = await self.tool_web_search(**ev.args)
            else:
                result = await self.tool_watch(**ev.args)
        except asyncio.CancelledError:
            if ev.call_id in self._cancelled_calls:
                self._cancelled_calls.discard(ev.call_id)
                raise
            result = {"ok": False, "error": "stopped by the user"}
            await self._reply(ev, result)
            raise
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
            self.s._session_failed.append(str(result["error"])[:80])
        self.last_tool_t = self.s.clock.now()
        self.s.record_event(ev.name, args=ev.args, result=result)
        await self._reply(ev, result)

    async def tool_switch_screen(self, screen: str = "") -> dict:
        match = await asyncio.to_thread(resolve_display_by_name, str(screen or ""))
        if match is None:
            return {"ok": False, "error": f"Unknown screen {screen!r}; try left, middle, right, main, or 1/2/3."}
        disp, meta = match
        self.s.switch_to_display(disp, reason=meta["label"])
        await asyncio.sleep(0.35)
        fr = self.s.ring.newest()
        if fr is not None:
            await self.backend.send_frame(fr)
            self.s.engine.screenshot_updated.emit(fr.jpeg)
        self.s._session_worked.append(f"switched to {meta['position']} screen")
        return {"ok": True, "display": meta["index"], "position": meta["position"], "label": meta["label"]}

    async def tool_remember(self, fact: str = "", category: str = "Preferences") -> dict:
        msg = await asyncio.to_thread(remember_fact, str(fact or ""), str(category or "Preferences"))
        self.s.engine.log_entry.emit("done", msg)
        self.s._session_worked.append(msg[:80])
        return {"ok": True, "note": msg}

    async def tool_manage_ui(
        self,
        position: str | None = None,
        collapse_log: bool | None = None,
        collapse_panel: bool | None = None,
        collapse_preview: bool | None = None,
        collapse_transcript: bool | None = None,
    ) -> dict:
        spec: dict[str, Any] = {}
        if position is not None:
            spec["position"] = str(position)
        if collapse_log is not None:
            spec["collapse_log"] = bool(collapse_log)
        if collapse_panel is not None:
            spec["collapse_panel"] = bool(collapse_panel)
        if collapse_preview is not None:
            spec["collapse_preview"] = bool(collapse_preview)
        if collapse_transcript is not None:
            spec["collapse_transcript"] = bool(collapse_transcript)
        self.s.engine.ui_control_requested.emit(spec)
        self.s.engine.log_entry.emit("meta", f"UI adjusted: {spec or 'no-op'}")
        return {"ok": True, "applied": spec}

    async def tool_web_search(self, query: str = "") -> dict:
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "error": "web_search requires a non-empty query"}
        key = get_gemini_api_key()
        if not key:
            return {"ok": False, "error": "GEMINI_API_KEY is not configured"}
        self.s.engine.log_entry.emit("plan", f"Search grounding: {q}")
        url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent"
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "Look up accurate, up-to-date UI instructions for this computer-use query "
                                "and give concise step-by-step clicks/menus:\n"
                                f"{q}"
                            )
                        }
                    ],
                }
            ],
            "tools": [{"google_search": {}}],
            "generationConfig": {"maxOutputTokens": 1024, "thinkingConfig": {"thinkingLevel": "low"}},
        }
        try:
            async with httpx.AsyncClient(timeout=20.0) as cli:
                resp = await cli.post(url, params={"key": key}, json=payload)
            if resp.status_code >= 400:
                return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:180]}"}
            data = resp.json()
            cand = (data.get("candidates") or [{}])[0]
            parts = (cand.get("content") or {}).get("parts") or []
            answer = "\n".join(str(p.get("text") or "") for p in parts if not p.get("thought") and p.get("text")).strip()
            gm = cand.get("groundingMetadata") or {}
            queries = list(gm.get("webSearchQueries") or [])[:4]
            self.s.engine.log_entry.emit("done", f"Search result ({len(answer)} chars)")
            self.s._session_worked.append(f"web_search: {q[:60]}")
            return {"ok": True, "answer": answer[:1800], "queries": queries}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:180]}

    async def tool_draw(self, lines: list[str] | str = ()) -> dict:
        """Allow up to 32 drawing lines per call for freehand sketches and boards."""
        if isinstance(lines, str):
            lines = [l for l in lines.splitlines() if l.strip()]
        if not lines:
            return {"ok": False, "error": "no lines"}
        frame = self.s.ring.newest()
        fw = frame.width if frame else 1280
        fh = frame.height if frame else 720
        ready: list[str] = []
        for raw_line in lines[:32]:
            line = raw_line.strip()
            while m := REF.search(line):
                desc = m.group(1) or m.group(2)
                f = await self.resolver.find(desc) if desc else self.refs.get(m.group(3))
                if f is None:
                    return {"ok": False, "error": f"could not find {desc or m.group(3)!r} on screen"}
                if desc:
                    self._ref(f)
                line = line[: m.start()] + f"{f.x} {f.y}" + line[m.end() :]
            p = parse_line(line, width=fw, height=fh)
            if isinstance(p, Rejected) and ("outside screenshot" in p.reason or "runs outside" in p.reason):
                # Clamp bare coordinate tokens softly into frame bounds so freehand edge points still draw
                tokens = line.split()
                clamped: list[str] = []
                for idx, tok in enumerate(tokens):
                    if idx > 0 and re.fullmatch(r"-?\d+", tok):
                        val = int(tok)
                        lim = fw - 2 if (idx % 2 == 1) else fh - 2
                        tok = str(max(1, min(lim, val)))
                    clamped.append(tok)
                p = parse_line(" ".join(clamped), width=fw, height=fh)
            if not isinstance(p, Command) or p.verb not in draw.ALL_DRAW_VERBS:
                reason = p.reason if isinstance(p, Rejected) else "not a draw line"
                return {"ok": False, "error": f"{line!r}: {reason}"}
            ready.append(p.raw)
        async with self.act_lock:
            out = await self.s.live_act(ready)
        return {"ok": not any("denied" in o or "error" in o or "not drawn" in o for o in out), "done": out}

    async def tool_watch(self, reason: str = "Waiting for your turn", timeout_s: float = 45.0) -> dict:
        """Pause and watch the screen until the user changes it, then push fresh frame."""
        why = str(reason or "Waiting for your turn").strip()
        timeout = max(3.0, min(120.0, float(timeout_s or 45.0)))
        self.s.engine.watch_triggered.emit(why)
        self.s.engine.log_entry.emit("plan", f"Watching: {why}")
        self.s.engine.state_changed.emit("listening")

        # Let our own just-drawn markings or clicks render before capturing baseline
        await asyncio.sleep(0.45)
        base_frame = self.s.ring.newest()
        if base_frame is None:
            return {"ok": False, "error": "no screen frame"}
        try:
            with Image.open(BytesIO(base_frame.jpeg)) as im:
                base_img = im.convert("RGB")
        except Exception:
            return {"ok": False, "error": "could not decode baseline frame"}

        deadline = time.monotonic() + timeout
        last_seq = base_frame.seq
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            cur = self.s.ring.newest()
            if cur is None or cur.seq == last_seq:
                continue
            last_seq = cur.seq
            try:
                with Image.open(BytesIO(cur.jpeg)) as im:
                    cur_img = im.convert("RGB")
                frac, _ = diff_box(base_img, cur_img)
            except Exception:
                continue
            if frac >= 0.004:
                # Settle briefly so user finishes their stroke/click
                await asyncio.sleep(0.75)
                settled = self.s.ring.newest() or cur
                self.s.engine.screenshot_updated.emit(settled.jpeg)
                if getattr(self.backend, "session", None) is not None:
                    await self.backend.session.send_frame(settled, wait=True)
                else:
                    await self.backend.send_frame(settled)
                self.s.engine.log_entry.emit("meta", "Screen changed — resuming turn")
                self.s.engine.state_changed.emit("thinking")
                return {
                    "ok": True,
                    "changed": True,
                    "note": "User made a move on screen; fresh frame sent. Inspect the updated screen and take your next turn.",
                }
        return {
            "ok": True,
            "changed": False,
            "note": "No screen change detected within watch timeout; check in with the user.",
        }

    async def tool_ask(self, question: str = "", target: str = "", options: list[str] | None = None) -> dict:
        q = str(question or "").strip()
        if not q:
            return {"ok": False, "error": "ask needs a question"}
        gx: float | None = None
        gy: float | None = None
        if target:
            f = await self.resolver.find(str(target), wait_s=0.6)
            frame = self.s.ring.newest()
            if f is not None and frame is not None:
                gx, gy = Mapping.for_frame(frame).to_global(f.x, f.y)
                self.s.engine.draw_command.emit(
                    {
                        "verb": "circle",
                        "id": "ask_target",
                        "color": "indigo",
                        "width": 3.0,
                        "duration": 10.0,
                        "params": {"x": gx, "y": gy, "r": 26.0, "label": str(target)[:40]},
                    }
                )
        opts = [str(o).strip() for o in (options or ["Yes", "No"]) if str(o).strip()]
        self.s.engine.ask_prompt_requested.emit(
            {"question": q, "options": opts, "x": gx, "y": gy}
        )
        self.s.engine.log_entry.emit("plan", f'Ask: "{q}"')
        return {
            "ok": True,
            "shown": True,
            "note": "Interactive card is shown on screen; wait for user voice reply or click.",
        }


class _LocalLiveSession:
    """In-process Session adapter for Freefall's LiveAgent."""

    def __init__(self, engine: "LiveSessionEngine", settings: AppSettings) -> None:
        self.engine = engine
        self.settings = settings
        self.clock = SessionClock()
        self.ring = FrameRing(8)
        self.tasks = TaskStore()
        self.killswitch = KillSwitch()
        self.executor = Executor(make_act_backend(), self.clock, self.killswitch, live=True)
        self.uia = WindowsUIAProvider() if settings.use_uia else None
        self.live: LiveAgent | None = None
        self.job: asyncio.Task | None = None
        self._acting = False
        self._acting_owner: asyncio.Task | None = None
        self._delegate_done: asyncio.Event | None = None
        self._delegate_note: str = ""
        self._stopped_ids: set[int] = set()
        self._last_spoken_open: tuple[str, float] | None = None
        self._recent_clicks: list[tuple[int, int, float]] = []
        self._session_start_t = time.monotonic()
        self._session_turns = 0
        self._last_user_task = ""
        self._session_worked: list[str] = []
        self._session_failed: list[str] = []
        self._log_lock = threading.Lock()
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        self.log_path = RUNS_DIR / f"live-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
        self._log_fp = self.log_path.open("a", encoding="utf-8")
        self.record_event("session.start", model=settings.live_model, grounder=settings.grounder, display=settings.display)

        disp = pick_display(settings.display)
        self.display = disp
        self.capturer = self._start_capturer(disp)

    def _start_capturer(self, disp) -> Capturer:
        return Capturer(
            make_backend("auto"),
            disp,
            self.clock,
            self.ring,
            fps=max(1.0, float(self.settings.fps)),
            max_edge=int(self.settings.max_edge),
            jpeg_quality=int(self.settings.jpeg_quality),
            gate=ChangeGate(min(float(self.settings.change_threshold), 0.2), 0.4),
        ).start()

    def switch_to_display(self, cur, reason: str = "") -> None:
        if cur is None or cur.display_id == self.display.display_id:
            return
        old = self.capturer
        self.display = cur
        self.capturer = self._start_capturer(cur)
        try:
            old.stop()
        except Exception:
            pass
        if self.uia is not None:
            self.uia.invalidate()
        self.record_event("display_switch", display_id=cur.display_id, reason=reason)
        tag = reason or f"Display {cur.display_id} ({int(cur.width_pt)}×{int(cur.height_pt)})"
        self.engine.log_entry.emit("meta", f"Capture switched -> {tag}")

    def maybe_follow_cursor_display(self) -> None:
        if int(self.settings.display) != 0:
            return
        try:
            cur = pick_display(0)
        except Exception:
            return
        self.switch_to_display(cur, reason=f"cursor on Display {cur.display_id} ({int(cur.width_pt)}×{int(cur.height_pt)})")

    def record_event(self, kind: str, **payload: Any) -> None:
        entry = {"ts": round(time.time(), 3), "t": round(self.clock.now(), 3), "kind": kind, **payload}
        with self._log_lock:
            if self._log_fp is None:
                return
            try:
                self._log_fp.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._log_fp.flush()
            except Exception:
                pass

    async def ax_query(self) -> list[dict] | None:
        if self.uia is None:
            return None
        frame = self.ring.newest()
        if frame is None:
            return None
        return await asyncio.to_thread(self.uia.query, frame, self.display)

    def close_capture(self) -> None:
        if self._session_turns > 0 and getattr(self.settings, "memory_enabled", True):
            record_experience_async(
                source="live",
                task=self._last_user_task or "Freefall Live voice/screen session",
                status="done" if not self._session_failed else "partial",
                turns=self._session_turns,
                commands=len(self._session_worked),
                duration_s=time.monotonic() - self._session_start_t,
                display=f"Display id={self.display.display_id}",
                worked=list(dict.fromkeys(self._session_worked))[-4:],
                failed=list(dict.fromkeys(self._session_failed))[-4:],
                lesson=(self.live.agent_text[-140:] if self.live and self.live.agent_text else ""),
            )
        self.record_event("session.end")
        with self._log_lock:
            fp, self._log_fp = self._log_fp, None
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
        if self.uia is not None:
            try:
                self.uia.close()
            except Exception:
                pass
        try:
            self.capturer.stop()
        except Exception:
            pass
        try:
            self.tasks.close()
        except Exception:
            pass

    def describe(self, t) -> dict[str, Any]:
        if t is None:
            return {"task_id": 0, "title": "", "state": "done", "notes": []}
        return {
            "task_id": t.id,
            "title": t.title,
            "state": "stopped" if t.id in self._stopped_ids else t.status,
            "notes": self.tasks.notes(t.id),
        }

    async def publish_tasks(self) -> None:
        pass

    async def emit(self, kind: str, **data: Any) -> None:
        e = self.engine
        if kind == "live.transcript":
            role = data.get("role", "")
            text = str(data.get("text") or "").strip()
            final = bool(data.get("final", False))
            if role == "user" and text:
                e.user_transcript.emit(text, final)
            elif role == "agent" and text:
                e.agent_transcript.emit(text, final)
                if final:
                    e.log_entry.emit("plan", f'Agent: "{text}"')
                    if not e._voice_enabled:
                        e.caption_message.emit(text)
                    if e.is_live:
                        e.state_changed.emit("listening")
        elif kind == "live.activity":
            who = data.get("who")
            active = bool(data.get("active", False))
            if data.get("interrupted"):
                e.interrupt_audio()
                e.log_entry.emit("meta", "Barge-in: interrupted previous reply")
            elif who == "user":
                if active:
                    e.interrupt_audio()
                    e.state_changed.emit("listening")
                else:
                    e.state_changed.emit("thinking")
        elif kind == "ink.draw":
            params = data.get("params") or {}
            frame = self.ring.newest()
            if frame is not None and "x" in params and "y" in params:
                cx = float(params["x"]) + float(params.get("w", 0)) / 2.0
                cy = float(params["y"]) + float(params.get("h", 0)) / 2.0
                gx, gy = Mapping.for_frame(frame).to_global(cx, cy)
                e.command_executed.emit({"x": gx, "y": gy, "label": str(data.get("shape") or "target")})
        elif kind == "say":
            txt = str(data.get("text") or "").strip()
            if txt:
                e.log_entry.emit("plan", f'Say: "{txt}"')
                e.caption_message.emit(txt)
        elif kind == "live.state":
            e.live_state_changed.emit(bool(data.get("on", False)), str(data.get("error") or ""))

    async def emit_media(self, kind: int, payload: bytes) -> None:
        if kind == 3 and payload:
            self.engine.play_audio(payload)

    @contextmanager
    def live_turn(self):
        """Hold the acting turn for an entire Live `act` / `draw` batch."""
        owner = asyncio.current_task()
        if self._acting and self._acting_owner is owner:
            yield True
            return
        if self._acting or (self.job is not None and not self.job.done()):
            yield False
            return
        self._acting, self._acting_owner = True, owner
        try:
            yield True
        finally:
            self._acting, self._acting_owner = False, None

    async def live_act(self, lines: list[str]) -> list[str]:
        if self.killswitch.stopped:
            return ["stopped by kill switch"]
        frame = self.ring.newest() or await self.ring.wait_first(timeout=2.0)
        if frame is None:
            return ["error: no screen frame"]

        self.engine.state_changed.emit("acting")
        self.engine.screenshot_updated.emit(frame.jpeg)
        mapping = Mapping.for_frame(frame)
        results: list[str] = []
        did_ui_action = False

        for raw in lines:
            if self.killswitch.stopped:
                results.append(f"{raw} (stopped)")
                break
            cmd = parse_line(raw, width=frame.width, height=frame.height)
            if isinstance(cmd, Rejected):
                results.append(f"{raw} (error: {cmd.reason})")
                self.engine.log_entry.emit("warn", f"Rejected: {raw} ({cmd.reason})")
                break
            if not isinstance(cmd, Command):
                results.append(f"{raw} (error: invalid command)")
                break

            # Handle screen drawing lines directly on our Freefall visual canvas
            if cmd.verb in draw.ALL_DRAW_VERBS:
                spec = _draw_cmd_to_spec(cmd, mapping)
                self.engine.draw_command.emit(spec)
                results.append(f"{cmd.raw} (ok)")
                self.engine.log_entry.emit("cmd", f"draw {cmd.raw}")
                continue

            # Handle native Windows app/folder focus & launch directly (<20 ms)
            if cmd.verb == "open":
                app_name = str(cmd.args.get("text") or "").strip()
                spoken = self._last_spoken_open
                if spoken is not None and spoken[0] == app_name.lower() and (time.monotonic() - spoken[1]) <= 2.5:
                    results.append(f"{cmd.raw} (ok: already focused)")
                    self.record_event("act", raw=cmd.raw, ok=True, deduplicated=True)
                    continue
                t0 = time.perf_counter()
                ok, msg = await asyncio.to_thread(open_target, app_name)
                ms = (time.perf_counter() - t0) * 1000.0
                if self.uia is not None:
                    self.uia.invalidate()
                self.record_event("act", raw=cmd.raw, ok=ok, ms=round(ms, 1), msg=msg)
                if ok:
                    results.append(f"{cmd.raw} (ok: {msg})")
                    self.engine.resolve_telemetry.emit("open", ms, f'open "{app_name}" · {msg}')
                else:
                    results.append(f"{cmd.raw} (error: {msg})")
                    self.engine.log_entry.emit("warn", f"{cmd.raw} failed: {msg}")
                    break
                continue

            if cmd.verb not in {"open", "wait", "say", "note", "done"} and not check_macos_input_permission(prompt=False):
                msg = (
                    "macOS Accessibility / Post Events permission not granted to Freefall.app "
                    "(remove and re-add Freefall in System Settings > Privacy & Security > Accessibility)"
                )
                results.append(f"{cmd.raw} (error: {msg})")
                self.record_event("act", raw=cmd.raw, ok=False, error=msg)
                self.engine.log_entry.emit("warn", msg)
                break

            if cmd.verb == "click" and "x" in cmd.args and "y" in cmd.args:
                cx, cy = int(cmd.args["x"]), int(cmd.args["y"])
                now_t = time.monotonic()
                self._recent_clicks = [(rx, ry, rt) for rx, ry, rt in self._recent_clicks if now_t - rt <= 25.0][-6:]
                recent_same = [1 for rx, ry, _ in self._recent_clicks[-2:] if abs(cx - rx) <= 18 and abs(cy - ry) <= 18]
                if len(recent_same) >= 2:
                    msg = (
                        f"skipped duplicate click near ({cx}, {cy}) — inspect the fresh screen frame and "
                        "click a different menu item or coordinate"
                    )
                    results.append(f"{cmd.raw} ({msg})")
                    self.record_event("act", raw=cmd.raw, ok=False, error="duplicate_click_blocked")
                    self.engine.log_entry.emit("warn", f"{cmd.raw}: {msg}")
                    break
                self._recent_clicks.append((cx, cy, now_t))
            elif cmd.verb in {"type", "press", "open", "scroll", "double", "drag"}:
                self._recent_clicks.clear()

            # Flash target ring on overlay right before clicking/moving
            if cmd.verb in POINTER:
                px = cmd.args.get("x", cmd.args.get("x1"))
                py = cmd.args.get("y", cmd.args.get("y1"))
                if px is not None and py is not None:
                    gx, gy = mapping.to_global(px, py)
                    self.engine.command_executed.emit({"x": gx, "y": gy, "label": cmd.raw[:48]})

            self.engine.log_entry.emit("cmd", cmd.raw)
            res = await self.executor.execute(cmd, frame)
            self.record_event("act", raw=cmd.raw, ok=not bool(res.error), error=res.error or "")
            if self.uia is not None and cmd.verb != "wait":
                self.uia.invalidate()
            if res.error:
                results.append(f"{cmd.raw} (error: {res.error})")
                self.engine.log_entry.emit("warn", f"{cmd.raw} failed: {res.error}")
                break
            results.append(f"{cmd.raw} (ok)")
            if cmd.verb in {"click", "double", "press", "type", "scroll"}:
                did_ui_action = True

        if did_ui_action and self.live is not None:
            await asyncio.sleep(0.30)
            fresh = self.ring.newest()
            if fresh is not None:
                await self.live.backend.send_frame(fresh)
                self.engine.screenshot_updated.emit(fresh.jpeg)
            self.live.refs.clear()

        if self.engine.is_live:
            self.engine.state_changed.emit("listening")
        return results

    async def start(self, text: str, user: bool = False) -> dict[str, Any]:
        """Delegate a complex multi-step task to FreefallRunner while Live stays warm."""
        t = self.tasks.add(text, activate=True)
        self._stopped_ids.discard(t.id)
        self._delegate_done = asyncio.Event()
        self._delegate_note = ""
        self.engine.delegate_requested.emit(text)

        async def _wait_delegate() -> None:
            assert self._delegate_done is not None
            await self._delegate_done.wait()
            if self._delegate_note:
                self.tasks.note(self._delegate_note, t.id)
            self.tasks.done(t.id)

        self.job = asyncio.create_task(_wait_delegate())
        return self.describe(t)

    def notify_delegate_finished(self, summary: str) -> None:
        self._delegate_note = summary
        if self._delegate_done is not None:
            self._delegate_done.set()

    async def stop(self) -> None:
        self.killswitch.trigger("stopped by user")
        if self.live is not None:
            self.live.cancel_tools()
        self.engine.stop_delegate_requested.emit()
        if self._delegate_done is not None:
            self._delegate_done.set()
        self.killswitch = KillSwitch()
        self.executor.killswitch = self.killswitch

    async def live_stop(self, notify: bool = True, *, disconnected: bool = False) -> None:
        agent, self.live = self.live, None
        if agent is not None:
            try:
                await agent.close()
            except Exception:
                pass
        if notify:
            err = "live session closed" if disconnected else ""
            await self.emit("live.state", on=False, error=err)


class LiveSessionEngine(QObject):
    """Qt-friendly manager for the persistent Freefall Live session."""

    live_state_changed = Signal(bool, str)  # on, error
    state_changed = Signal(str)  # idle | listening | thinking | acting
    user_transcript = Signal(str, bool)  # text, final
    agent_transcript = Signal(str, bool)  # text, final
    audio_level = Signal(float)  # 0..1
    command_executed = Signal(dict)  # {x, y, label}
    draw_command = Signal(dict)  # full draw.py spec in global coordinates
    ask_prompt_requested = Signal(dict)  # {question, options, x, y}
    dismiss_prompt_requested = Signal()
    caption_message = Signal(str)
    watch_triggered = Signal(str)
    log_entry = Signal(str, str)  # kind, text
    resolve_telemetry = Signal(str, float, str)  # via (uia|vision|instant|open), ms, label
    usage_updated = Signal(dict)  # {in_text, in_audio, in_image, out_text, out_audio, total, cost}
    screenshot_updated = Signal(bytes)
    delegate_requested = Signal(str)
    stop_delegate_requested = Signal()
    ui_control_requested = Signal(dict)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._player = _AudioPlayer()
        self._voice_enabled = True
        self._input_device = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._session: _LocalLiveSession | None = None
        self._in_stream: sd.RawInputStream | None = None
        self._is_live = False
        self._mic_muted = False
        self._lock = threading.Lock()
        self._last_scroll: tuple[float, int, int] | None = None
        self._instant_backend = make_act_backend()
        self._instant_clock = SessionClock()
        self._last_activity_t = time.monotonic()
        self._last_speech_t = 0.0
        self._silence_gate = True
        self._vad_threshold = 0.004
        self._in_rate = LIVE_AUDIO_RATE
        self._idle_timeout_s = 300.0
        self._sent_chunks = 0
        self._gated_chunks = 0
        self._last_log_path = ""

    @property
    def is_live(self) -> bool:
        return self._is_live

    def set_voice_enabled(self, enabled: bool) -> None:
        self._voice_enabled = bool(enabled)
        self._player.set_enabled(enabled)

    def set_audio_devices(self, input_device: str, output_device: str) -> None:
        self._input_device = (input_device or "").strip()
        self._player.set_output_device(output_device)

    def play_audio(self, pcm_24k: bytes) -> None:
        self._player.enqueue(pcm_24k)

    def interrupt_audio(self) -> None:
        self._player.flush()

    def set_mic_muted(self, muted: bool) -> None:
        self._mic_muted = muted
        if muted:
            self.audio_level.emit(0.0)

    def mark_activity(self) -> None:
        self._last_activity_t = time.monotonic()

    def set_guardrails(self, idle_timeout_min: int, silence_gate: bool) -> None:
        self._idle_timeout_s = max(0, int(idle_timeout_min)) * 60.0
        self._silence_gate = bool(silence_gate)

    def audio_gate_stats(self) -> dict[str, int]:
        return {"sent_chunks": self._sent_chunks, "gated_chunks": self._gated_chunks}

    def start_live(self, settings: AppSettings) -> None:
        with self._lock:
            if self._is_live:
                return
            self._is_live = True
            self._mic_muted = False
        self._last_activity_t = time.monotonic()
        self._last_speech_t = 0.0
        self._sent_chunks = 0
        self._gated_chunks = 0
        self._last_log_path = ""
        self.set_guardrails(settings.live_idle_timeout_min, settings.mic_silence_gate)
        self.usage_updated.emit({"total": 0, "cost": 0.0})
        self._player.set_enabled(settings.voice_enabled)
        self.state_changed.emit("thinking")
        self.log_entry.emit("meta", f"Connecting Live ({settings.live_model} + {settings.grounder})…")
        self._thread = threading.Thread(target=self._run_thread, args=(settings,), daemon=True)
        self._thread.start()

    def stop_live(self) -> None:
        self._player.flush()
        self._stop_mic()
        loop = self._loop
        sess = self._session
        self._is_live = False
        if loop is not None and loop.is_running() and sess is not None:
            fut = asyncio.run_coroutine_threadsafe(self._shutdown_async(sess), loop)
            try:
                fut.result(timeout=3.0)
            except Exception:
                pass
        self.audio_level.emit(0.0)
        self.state_changed.emit("idle")

    def kill(self) -> None:
        """Esc x2 immediate stop."""
        self._player.flush()
        sess = self._session
        if sess is not None:
            sess.killswitch.trigger("Esc x2 kill switch")
        self.stop_live()
        self.log_entry.emit("warn", "Kill switch: Live session stopped.")

    def send_text(self, text: str) -> bool:
        """Send a typed instruction directly into the warm Live session."""
        loop = self._loop
        sess = self._session
        if not self._is_live or loop is None or sess is None or sess.live is None:
            return False
        self.mark_activity()
        self._player.flush()
        self.state_changed.emit("thinking")
        self.log_entry.emit("task", f'Live text: "{text}"')
        asyncio.run_coroutine_threadsafe(sess.live.backend.send_text(text), loop)
        return True

    def try_instant(self, text: str, settings: AppSettings) -> tuple[bool, str]:
        """Run a matching English instant command locally (<25 ms, zero LLM)."""
        now = time.monotonic()
        intent = instant.match(text, last_scroll=self._last_scroll, now=now, platform="windows")
        if intent is None:
            return False, ""

        t0 = time.perf_counter()
        if intent.kind == "open":
            ok, msg = open_target(intent.text)
            if self._session is not None and self._session.uia is not None:
                self._session.uia.invalidate()
            if not ok:
                return False, ""
            ms = (time.perf_counter() - t0) * 1000.0
            self.resolve_telemetry.emit("instant", ms, f'open "{intent.text}" ({msg})')
            return True, msg

        try:
            sess = self._session
            frame = sess.ring.newest() if sess is not None else None
            if frame is None:
                disp = pick_display(settings.display)
                max_edge = max(640, int(settings.max_edge))
                if disp.width_pt >= disp.height_pt:
                    fw = min(max_edge, int(disp.width_pt))
                    fh = max(1, int(round(fw * disp.height_pt / disp.width_pt)))
                else:
                    fh = min(max_edge, int(disp.height_pt))
                    fw = max(1, int(round(fh * disp.width_pt / disp.height_pt)))
                frame = Frame(jpeg=b"", width=fw, height=fh, t=self._instant_clock.now(), display=disp)

            mapping = Mapping.for_frame(frame)
            gx, gy = cursor_position()
            pointer = mapping.to_shot(gx, gy)
            lines = instant.plan(intent, frame.width, frame.height, pointer)
            for raw in lines:
                cmd = parse_line(raw, width=frame.width, height=frame.height)
                if not isinstance(cmd, Command):
                    return False, ""
                if cmd.verb in POINTER:
                    px = cmd.args.get("x", cmd.args.get("x1"))
                    py = cmd.args.get("y", cmd.args.get("y1"))
                    if px is not None and py is not None:
                        tx, ty = mapping.to_global(px, py)
                        self.command_executed.emit({"x": tx, "y": ty, "label": cmd.raw[:48]})
                for ev in plan_events(cmd, mapping):
                    if ev.kind == "sleep":
                        time.sleep(ev.ms / 1000.0)
                    else:
                        self._instant_backend.post(ev)
                if cmd.verb == "scroll":
                    self._last_scroll = (time.monotonic(), int(cmd.args.get("dx", 0)), int(cmd.args.get("dy", 0)))
            if sess is not None and sess.uia is not None:
                sess.uia.invalidate()
            ms = (time.perf_counter() - t0) * 1000.0
            label = " ; ".join(lines)
            self.resolve_telemetry.emit("instant", ms, label)
            return True, label
        except instant.InstantError:
            return False, ""
        except Exception as exc:
            self.log_entry.emit("warn", f"Instant command failed: {exc}")
            return False, ""

    def notify_delegate_finished(self, summary: str) -> None:
        loop = self._loop
        sess = self._session
        if loop is not None and loop.is_running() and sess is not None:
            loop.call_soon_threadsafe(sess.notify_delegate_finished, summary)

    def feed_test_wav(self, wav_path: Path) -> bool:
        """Stream a WAV file into the live session in realtime 40ms chunks for E2E verification."""
        if not self._is_live or self._session is None or self._session.live is None:
            return False

        def _streamer() -> None:
            try:
                with wave.open(str(wav_path), "rb") as wf:
                    ch = wf.getnchannels()
                    rate = wf.getframerate()
                    raw = wf.readframes(wf.getnframes())
                samples = list(struct.unpack(f"<{len(raw) // 2}h", raw))
                if ch > 1:
                    samples = samples[::ch]
                if rate != LIVE_AUDIO_RATE and samples:
                    ratio = rate / LIVE_AUDIO_RATE
                    n_out = max(1, int(len(samples) / ratio))
                    samples = [samples[min(len(samples) - 1, int(i * ratio))] for i in range(n_out)]
                pcm = struct.pack(f"<{len(samples)}h", *samples)
                chunk_bytes = int(LIVE_AUDIO_RATE * 0.04) * 2
                # Pause live mic while injecting test WAV so ambient noise doesn't mix
                was_muted = self._mic_muted
                self._mic_muted = True
                try:
                    for off in range(0, len(pcm), chunk_bytes):
                        if not self._is_live or self._session is None or self._session.live is None:
                            return
                        chunk = pcm[off : off + chunk_bytes]
                        self._feed_audio_threadsafe(self._session, chunk)
                        time.sleep(0.035)
                    # Trailing 600 ms silence to trigger Gemini Live VAD end-of-speech
                    silence = b"\x00" * chunk_bytes
                    for _ in range(15):
                        if not self._is_live or self._session is None or self._session.live is None:
                            return
                        self._feed_audio_threadsafe(self._session, silence)
                        time.sleep(0.035)
                finally:
                    self._mic_muted = was_muted
            except Exception as exc:
                self.log_entry.emit("warn", f"Test WAV feed error: {exc}")

        threading.Thread(target=_streamer, daemon=True).start()
        return True

    def _start_mic(self) -> None:
        self._stop_mic()
        try:
            dev = resolve_audio_device(self._input_device, is_input=True)
            self._in_rate = _device_samplerate(dev, is_input=True)
            block = max(256, int(round(self._in_rate * 0.04)))
            self._in_stream = sd.RawInputStream(
                samplerate=self._in_rate,
                channels=1,
                dtype="int16",
                blocksize=block,  # 40 ms @ native device rate
                device=dev,
                callback=self._mic_callback,
            )
            self._in_stream.start()
        except Exception as exc:
            self.log_entry.emit("warn", f"Mic open error: {exc}")

    def _stop_mic(self) -> None:
        stream = self._in_stream
        self._in_stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def _feed_audio_threadsafe(self, sess: _LocalLiveSession, raw: bytes) -> None:
        live = sess.live
        if live is None:
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(live.feed_audio, raw)
                return
            except RuntimeError:
                return
        live.feed_audio(raw)

    def process_mic_pcm(self, raw: bytes, now: float | None = None) -> bool:
        """Compute level and apply local silence gate; returns True if forwarded."""
        if not raw or len(raw) < 2:
            return False
        samples = struct.unpack(f"<{len(raw) // 2}h", raw)
        sub = samples[::4]
        rms = math.sqrt(sum(s * s for s in sub) / max(1, len(sub))) / 32768.0
        self.audio_level.emit(min(1.0, rms * 5.0))

        t_now = time.monotonic() if now is None else float(now)
        if self._silence_gate:
            if rms >= self._vad_threshold:
                self._last_speech_t = t_now
                self._last_activity_t = t_now
            elif (t_now - self._last_speech_t) > 1.5:
                self._gated_chunks += 1
                return False

        sess = self._session
        if sess is not None and sess.live is not None:
            pcm_24k = resample_pcm16(raw, self._in_rate, LIVE_AUDIO_RATE) if self._in_rate != LIVE_AUDIO_RATE else raw
            self._feed_audio_threadsafe(sess, pcm_24k)
        self._sent_chunks += 1
        return True

    def _mic_callback(self, indata, _frames, _time_info, _status) -> None:
        if not self._is_live or self._mic_muted:
            return
        sess = self._session
        if sess is None or sess.live is None:
            return
        self.process_mic_pcm(bytes(indata))

    async def _shutdown_async(self, sess: _LocalLiveSession) -> None:
        await sess.live_stop(notify=False)
        sess.close_capture()

    def _run_thread(self, settings: AppSettings) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._live_main(settings))
        except Exception as exc:
            self.log_entry.emit("error", f"Live session error: {exc}")
            self.live_state_changed.emit(False, str(exc))
        finally:
            self._stop_mic()
            self._is_live = False
            self._session = None
            self._loop = None
            try:
                loop.close()
            except Exception:
                pass
            self.audio_level.emit(0.0)
            self.state_changed.emit("idle")

    async def _live_main(self, settings: AppSettings) -> None:
        get_gemini_api_key()
        cfg = Config()
        cfg.display = settings.display
        cfg.live_provider = f"gemini-live:{settings.live_model}"
        cfg.grounder = settings.grounder
        cfg.live_silence_ms = int(settings.live_silence_ms)
        cfg.stt_language = settings.stt_language
        cfg.decider = "local"

        sess = _LocalLiveSession(self, settings)
        self._session = sess
        self._last_log_path = str(sess.log_path)
        self.mark_activity()

        def _on_resolve(via: str, ms: float, lbl: str) -> None:
            sess.record_event("resolve", via=via, ms=round(ms, 1), target=lbl)
            self.resolve_telemetry.emit(via, ms, lbl)

        try:
            first_frame = await sess.ring.wait_first(timeout=4.0)
            if first_frame is not None:
                self.screenshot_updated.emit(first_frame.jpeg)

            backend = make_live_backend(cfg.live_provider, cfg, silence_ms=int(settings.live_silence_ms))
            if cfg.grounder.strip().lower().startswith("sensenova"):
                sn_client = get_sensenova_client(settings)
                fallback_spec = settings.provider if str(settings.provider).startswith("ollama:") else "ollama:qwen3.5:9b"
                fb_grounder = ProviderGrounder(fallback_spec, cfg)

                class _SenseNovaGrounder:
                    def __init__(self) -> None:
                        self.name = "sensenova:decision-4b"
                        self.calls = 0
                        self.input_tokens = 0
                        self.output_tokens = 0

                    async def locate(self, target: str, frame: Frame) -> tuple[int, int] | None:
                        self.calls += 1
                        if sn_client.is_available() and getattr(frame, "jpeg", None):
                            box = await asyncio.to_thread(sn_client.locate_bbox, target, frame.jpeg)
                            if box is not None:
                                px = max(0, min(frame.width - 1, round(box["cx"] * frame.width)))
                                py = max(0, min(frame.height - 1, round(box["cy"] * frame.height)))
                                return px, py
                        return await fb_grounder.locate(target, frame)

                grounder = _SenseNovaGrounder()
            else:
                grounder = ProviderGrounder(cfg.grounder, cfg)
            decider = get_decider("local", cfg)
            resolver = FastResolver(
                sess.ax_query if settings.use_uia else None,
                grounder,
                sess.ring.newest,
                chooser=decider,
                on_resolve=_on_resolve,
            )
            agent = FreefallLiveAgent(sess, backend, resolver, decider, speak=settings.voice_enabled)
            sess.live = agent
            await agent.start()

            self._start_mic()
            self.live_state_changed.emit(True, "")
            self.state_changed.emit("listening")
            uia_tag = "UIA ON" if settings.use_uia else "UIA OFF"
            gate_tag = "MicGate ON" if settings.mic_silence_gate else "MicGate OFF"
            self.log_entry.emit(
                "done",
                f"Live connected ({settings.live_model} + {settings.grounder} · {uia_tag} · {gate_tag} · log {sess.log_path.name})",
            )

            # Keep alive until agent closes, stop_live() sets _is_live = False, or idle timeout expires
            while self._is_live and sess.live is agent:
                sess.maybe_follow_cursor_display()
                frame = sess.ring.newest()
                if frame is not None:
                    self.screenshot_updated.emit(frame.jpeg)
                if self._idle_timeout_s > 0 and (time.monotonic() - self._last_activity_t) >= self._idle_timeout_s:
                    mins = max(1, round(self._idle_timeout_s / 60.0)) if self._idle_timeout_s >= 60 else 0
                    label = f"{mins} min" if mins else f"{int(self._idle_timeout_s)}s"
                    self.log_entry.emit("meta", f"Auto-idle: Live paused after {label} of inactivity (saving tokens)")
                    self.caption_message.emit(f"Live paused ({label} idle) — press {settings.hotkey} to resume")
                    self._is_live = False
                    break
                await asyncio.sleep(0.6)
        finally:
            await self._shutdown_async(sess)
            self.live_state_changed.emit(False, "")

    def close(self) -> None:
        self.stop_live()
        self._player.close()
