"""Hardened planner loop: command repair, zero-cmd retry, no duplicate clicks, and Decisions-API dynamic budget."""

from __future__ import annotations

import asyncio
import io
import re
import sys
import time
from typing import Any

from PIL import Image

import freefall.brain.loop as _loop_mod
from freefall.act.executor import ExecResult, Executor
from freefall.brain.loop import Brain, RunResult
from freefall.commands import POINTER, Command, LineParser, Parsed, quote
from freefall.live.agent import diff_box
from freefall.safety.gate import Verdict
from freefall.server.dispatch import SessionBrain
from freefall.types import DisplayGeometry, Frame

from .decisions import estimate_initial_budget, evaluate_progress
from .memory import build_agent_context, record_experience_async
from .settings import load_settings
from .verifier import extract_partial_report, extract_screen_answer
from .win_open import (
    _normalize_url_target,
    describe_open_windows,
    display_for_hwnd,
    foreground_display,
    open_target_with_hwnd,
    resolve_display_by_name,
)

_HARD_MAX_TURNS = 36
_CLICK_TWO_NUMS = re.compile(r"^click\s+(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)$|^click\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)$", re.I)
_CLICK_PARENS = re.compile(r"^(?:left_)?click\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)$", re.I)
_CLICK_KW = re.compile(r"^(?:left_)?click\(\s*x\s*=\s*(-?\d+(?:\.\d+)?)\s*,\s*y\s*=\s*(-?\d+(?:\.\d+)?)\s*\)$", re.I)
_CLICK_POINT_KW = re.compile(
    r"^(?:left_)?click\(\s*(?:point|coordinate|start_box)\s*=\s*[\[\(]\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*[\]\)]\s*\)$",
    re.I,
)
_CLICK_BBOX = re.compile(
    r"^click\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]$"
    r"|^click\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)$",
    re.I,
)
_THINK_INLINE_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_OPEN_UNQUOTED = re.compile(r"^open\s+(?![\"'#])(.+)$", re.I)
_QUERY_TASK_RE = re.compile(
    r"\b(check|report|status|what|which|who|when|where|how\s+much|how\s+many|order|notifications?|find|tell\s+me|quote|verify)\b|\?",
    re.I,
)


def normalize_local_pointer_args(
    args: dict[str, Any],
    display: DisplayGeometry | None,
    frame: Frame | None = None,
) -> tuple[dict[str, Any], bool]:
    """Scale 0..1000 normalized coordinates from local VLMs (MAI-UI / Qwen-VL / Qwen3.5) to screenshot pixel space.

    Freefall's Executor expects screenshot pixels (`frame.width` x `frame.height`) and applies
    `Mapping.for_frame(frame)` once to convert to global display points. Scaling to `display.width_pt`
    would double-scale on Retina/downscaled screenshots.
    """
    if frame is not None and getattr(frame, "width", 0) > 0 and getattr(frame, "height", 0) > 0:
        w = float(frame.width)
        h = float(frame.height)
    elif display is not None:
        w = float(getattr(display, "width_pt", 0) or 0)
        h = float(getattr(display, "height_pt", 0) or 0)
    else:
        return dict(args), False
    if w <= 0 or h <= 0:
        return dict(args), False
    max_x = max(0, int(w) - 1)
    max_y = max(0, int(h) - 1)
    out = dict(args)
    changed = False
    for kx, ky in (("x", "y"), ("x1", "y1"), ("x2", "y2")):
        if kx not in out or ky not in out:
            continue
        try:
            vx = float(out[kx])
            vy = float(out[ky])
        except (TypeError, ValueError):
            continue
        if 0.0 <= vx <= 1000.0 and 0.0 <= vy <= 1000.0:
            nx = max(0, min(max_x, round((vx / 1000.0) * w)))
            ny = max(0, min(max_y, round((vy / 1000.0) * h)))
            out[kx] = nx
            out[ky] = ny
            changed = changed or (nx != vx or ny != vy)
        else:
            cx = max(0, min(max_x, round(vx)))
            cy = max(0, min(max_y, round(vy)))
            out[kx] = cx
            out[ky] = cy
            changed = changed or (cx != vx or cy != vy)
    return out, changed


def repair_line(line: str) -> tuple[str, bool]:
    """Repair common truncated/omitted syntax from fast planners before LineParser runs."""
    s = line.strip()
    if not s or s.startswith("```"):
        return line, False

    # Strip XML/tool wrapper tags emitted by local VLMs (e.g. <action>wait 3000</action>, <tool>click 313 508</tool>)
    stripped_tags = re.sub(r"</?(?:action|tool_code|tool|command|cmd)\s*>", "", s, flags=re.I).strip()
    tags_changed = stripped_tags != s
    if not stripped_tags:
        return line, False

    # Preserve leading bullet/numbering/backtick gently when matching
    clean = re.sub(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+|`+)", "", stripped_tags).rstrip("`").strip()
    low = clean.lower()

    if m := _CLICK_BBOX.match(clean):
        vals = [float(g) for g in m.groups() if g is not None]
        cx = round((vals[0] + vals[2]) / 2.0)
        cy = round((vals[1] + vals[3]) / 2.0)
        return f"click {cx} {cy} left", True

    if m := _CLICK_POINT_KW.match(clean):
        return f"click {m.group(1)} {m.group(2)} left", True

    if m := _CLICK_KW.match(clean):
        return f"click {m.group(1)} {m.group(2)} left", True

    if m := _CLICK_PARENS.match(clean):
        return f"click {m.group(1)} {m.group(2)} left", True

    if m := _CLICK_TWO_NUMS.match(clean):
        x = m.group(1) or m.group(3)
        y = m.group(2) or m.group(4)
        return f"click {x} {y} left", True

    if low == "wait":
        return "wait 1000", True

    if m := _OPEN_UNQUOTED.match(clean):
        app = m.group(1).strip().rstrip(".,;")
        if app:
            return f"open {quote(app)}", True

    # Auto-close an unterminated trailing quote on string commands (e.g. truncated `done "Could not...`)
    verb, sep, tail = clean.partition(" ")
    if sep and verb.lower() in {"done", "say", "type", "note", "open"}:
        t = tail.strip()
        if t.startswith('"') and not _has_closing_quote(t):
            return f"{verb.lower()} {t}\"", True

    if tags_changed:
        return clean, True

    return line, False


def _has_closing_quote(text: str) -> bool:
    i = 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == '"':
            return i == len(text) - 1 or text[i + 1 :].strip() == ""
        i += 1
    return False


class RepairingLineParser(LineParser):
    """LineParser that repairs trivial omissions and strips <think> blocks before validation."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._in_think = False

    def _line(self, line: str) -> list[Parsed]:
        cleaned = _THINK_INLINE_RE.sub("", line)
        low = cleaned.lower()
        if self._in_think:
            if "</think>" in low:
                self._in_think = False
                cleaned = re.split(r"</think>", cleaned, maxsplit=1, flags=re.I)[1]
                if not cleaned.strip():
                    return []
                low = cleaned.lower()
            else:
                return []
        elif "</think>" in low:
            # Handle prefilled <think>\n where the model emits closing </think> without opening <think>
            cleaned = re.split(r"</think>", cleaned, maxsplit=1, flags=re.I)[1]
            if not cleaned.strip():
                return []
            low = cleaned.lower()
        if "<think>" in low:
            before, _after = re.split(r"<think>", cleaned, maxsplit=1, flags=re.I)
            self._in_think = True
            cleaned = before
            if not cleaned.strip():
                return []
            low = cleaned.lower()
        stripped = low.strip()
        if (
            (re.match(r"^wait\b", stripped) and not re.match(r"^wait(?:\s+\d+)?$", stripped))
            or re.match(r"^(?:click|move|double|drag|scroll)[,;:—–-]\s", stripped)
            or re.match(r"^(?:click|move|double|drag|scroll)\s+[a-z]", stripped)
        ):
            self.prose.append(cleaned)
            return []
        repaired, changed = repair_line(cleaned)
        return super()._line(repaired if changed else cleaned)


# Upgrade Brain's module-level parser cleanly in memory (install dir remains untouched).
_loop_mod.LineParser = RepairingLineParser


class OllamaPointer:
    """Fast local/remote vision clicker lane backed by ProviderGrounder for 2-model Planner -> Clicker split."""

    def __init__(self, spec: str, config: Any) -> None:
        from freefall.live.resolve import ProviderGrounder

        self.name = spec
        self._grounder = ProviderGrounder(spec, config)

    async def point(
        self,
        instruction: str,
        *,
        frames: Any,
        dispatch: Any,
        should_stop: Any = lambda: False,
        stop_after_press: bool = False,
    ) -> Any:
        from freefall.point.dexter import PointResult

        if should_stop():
            return PointResult("stopped")
        frame = frames.newest()
        if frame is None:
            return PointResult("error", detail="no frame available")
        t0 = time.perf_counter()
        try:
            pt = await self._grounder.locate(instruction, frame)
        except Exception as exc:
            return PointResult("error", detail=str(exc)[:160])
        ms = (time.perf_counter() - t0) * 1000.0
        if pt is None:
            return PointResult("impossible", detail=f"target not visible: {instruction[:60]}", steps=1, step_ms=[ms])
        x, y = int(pt[0]), int(pt[1])
        low = instruction.lower()
        if "double" in low:
            line = f"double {x} {y}"
        elif "right" in low or "context" in low:
            line = f"click {x} {y} right"
        else:
            line = f"click {x} {y} left"
        if should_stop():
            return PointResult("stopped", steps=1, step_ms=[ms])
        ok = await dispatch(line)
        return PointResult(
            status="pressed" if (ok and stop_after_press) else ("done" if ok else "error"),
            steps=1,
            step_ms=[ms],
            inference_ms=[ms],
            lines=[line],
            first_press_ms=ms,
        )


class SmartExecutor(Executor):
    """Executor supporting native Windows `open "<target>"` and multi-monitor follow."""

    def __init__(self, backend, clock, killswitch=None, live: bool = False, switch_display_cb=None) -> None:
        super().__init__(backend, clock, killswitch, live=live)
        self._switch_display_cb = switch_display_cb
        self._last_agent_mouse_t: float = 0.0
        self._last_agent_pos: tuple[float, float] | None = None

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        if cmd.verb == "open":
            app = str(cmd.args.get("text") or "").strip()
            ok, msg, hwnd = await asyncio.to_thread(open_target_with_hwnd, app)
            if ok and hwnd and self._switch_display_cb is not None:
                disp = await asyncio.to_thread(display_for_hwnd, hwnd)
                if disp is not None and (frame is None or frame.display is None or disp.display_id != frame.display.display_id):
                    self._switch_display_cb(disp)
            res = ExecResult(cmd, posted_t=self.clock.now(), injected=self.live and ok)
            if not ok:
                res.error = msg
            return res
        is_ptr = cmd.verb in POINTER
        if is_ptr:
            self._last_agent_mouse_t = time.monotonic()
        try:
            return await super().execute(cmd, frame)
        finally:
            if is_ptr:
                self._last_agent_mouse_t = time.monotonic()
                px = cmd.args.get("x", cmd.args.get("x1"))
                py = cmd.args.get("y", cmd.args.get("y1"))
                if px is not None and py is not None:
                    self._last_agent_pos = (float(px), float(py))


def _frames_similar(jpeg_a: bytes | None, jpeg_b: bytes | None, thresh: float = 0.015) -> bool:
    if not jpeg_a or not jpeg_b:
        return False
    if jpeg_a == jpeg_b:
        return True
    try:
        with Image.open(io.BytesIO(jpeg_a)) as ia, Image.open(io.BytesIO(jpeg_b)) as ib:
            frac, _ = diff_box(ia.convert("RGB"), ib.convert("RGB"))
            return frac < thresh
    except Exception:
        return False


class SmartBrainMixin:
    """Hardened loop mixin providing command repair, retry on zero cmds, duplicate-click guard, and dynamic budgets."""

    def _init_smart_state(self) -> None:
        if getattr(self, "_smart_ready", False):
            return
        self._smart_ready = True
        self._last_click_xy: tuple[int, int] | None = None
        self._last_click_jpeg: bytes | None = None
        self._dup_click_streak = 0
        self._last_opened_app: str = ""
        self._force_stuck_reason = ""
        self._retried_zero = False
        self._last_turn_sig: tuple[str, ...] = ()
        self._turn_repeat_streak = 0
        self._navigated_url = False
        self._turn_fg_wid: int = 0
        self._turn_fg_title: str = ""
        self._turn_reobserve: bool = False
        self._omnibox_armed: bool = False
        if not hasattr(self, "_pause_file"):
            self._pause_file = None

    async def _wait_if_paused(self) -> None:
        pf = getattr(self, "_pause_file", None)
        if pf is None:
            return
        paused_logged = False
        while pf.exists() and not self.killswitch.stopped:
            if not paused_logged:
                self.print("PAUSED by user")
                self._log("paused")
                paused_logged = True
            await asyncio.sleep(0.15)
        if paused_logged and not self.killswitch.stopped:
            self.print("RESUMED by user")
            self._log("resumed")

    def _is_duplicate_click(self, cmd: Command, frame: Frame) -> bool:
        self._init_smart_state()
        if cmd.verb != "click" or "x" not in cmd.args or "y" not in cmd.args:
            return False
        if self._last_click_xy is None or self._last_click_jpeg is None:
            return False
        lx, ly = self._last_click_xy
        x, y = int(cmd.args["x"]), int(cmd.args["y"])
        if abs(x - lx) > 14 or abs(y - ly) > 14:
            return False
        return _frames_similar(self._last_click_jpeg, frame.jpeg)

    async def _dispatch(self, cmd: Command, timing, frame: Frame, assessment=None, plan=None) -> None:
        self._init_smart_state()
        await self._wait_if_paused()
        if self.killswitch.stopped:
            self._not_run(cmd)
            if assessment is not None:
                assessment.cancel()
            await self.gate.finalize(cmd, Verdict("deny", "stopped"))
            timing.extra["verdict"] = "deny"
            timing.extra.setdefault("cmd_id", "stopped")
            self._finish_timing(timing)
            return
        if (
            not self.cfg.dry_run
            and not self._releasing
            and str(getattr(self.provider, "vendor", "")).lower() == "ollama"
            and getattr(self, "space", "") != "norm1000"
            and cmd.verb in POINTER
            and frame is not None
        ):
            raw_coords = {k: cmd.args[k] for k in ("x", "y", "x1", "y1", "x2", "y2") if k in cmd.args}
            norm_args, norm_changed = normalize_local_pointer_args(cmd.args, frame.display, frame=frame)
            if norm_changed:
                cmd.args.update(norm_args)
                mapped_coords = {k: cmd.args[k] for k in raw_coords}
                self._log(
                    "coord_normalized",
                    verb=cmd.verb,
                    raw=raw_coords,
                    mapped=mapped_coords,
                    shot_w=int(frame.width),
                    shot_h=int(frame.height),
                )

        # NOCA observation-bound TOCTOU guard: reject stale clicks if active window changed since frame capture
        if (
            not self.cfg.dry_run
            and not self._releasing
            and cmd.verb in {"click", "double", "drag"}
            and frame is not None
            and getattr(self, "_turn_fg_wid", 0)
        ):
            newest = self.ring.newest()
            if newest is not None and newest.seq > frame.seq + 1:
                cur_wid, cur_title, _ = foreground_display()
                if cur_wid and cur_wid != self._turn_fg_wid:
                    self._not_run(cmd)
                    if assessment is not None:
                        assessment.cancel()
                    await self.gate.finalize(cmd, Verdict("deny", "stale_observation_toctou"))
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "deny"
                    timing.extra["repeat_skipped"] = True
                    timing.extra.setdefault("cmd_id", "stale_toctou")
                    self.confirmed.append(f"{cmd.as_written} (blocked: active window changed)")
                    self.feedback.append(
                        "Stale click blocked (TOCTOU): active window changed before click fired. Re-observe the current screen first."
                    )
                    self._log(
                        "toctou_blocked",
                        line=cmd.raw,
                        frame_seq=frame.seq,
                        newest_seq=newest.seq,
                        old_wid=self._turn_fg_wid,
                        new_wid=cur_wid,
                        new_title=cur_title[:80],
                    )
                    self._finish_timing(timing)
                    return

        if not self.cfg.dry_run and not self._releasing and self._is_duplicate_click(cmd, frame):
            x, y = int(cmd.args["x"]), int(cmd.args["y"])
            self._dup_click_streak += 1
            self._not_run(cmd)
            if assessment is not None:
                assessment.cancel()
            await self.gate.finalize(cmd, Verdict("deny", "duplicate click on unchanged screen"))
            timing.dispatched_t = self.clock.now()
            timing.extra["verdict"] = "deny"
            timing.extra["repeat_skipped"] = True
            timing.extra.setdefault("cmd_id", "skipped")
            self.confirmed.append(f"{cmd.as_written} (skipped: duplicate click; screen unchanged)")
            self.feedback.append(
                f"Duplicate click at {x} {y} blocked because the screen did not change after the previous click there. "
                "Inspect, scroll, use a shortcut/address bar, or target a different element."
            )
            self.print(f"  BLOCKED duplicate {cmd.raw} (screen unchanged)")
            self._log("duplicate_click_blocked", line=cmd.raw, x=x, y=y, streak=self._dup_click_streak)
            self._finish_timing(timing)
            if self._dup_click_streak >= 2:
                self._force_stuck_reason = f"repeated click at ({x}, {y}) produced no screen change"
            return

        if not self.cfg.dry_run and not self._releasing and cmd.verb == "open":
            app_raw = str(cmd.args.get("text") or "").strip()
            app_low = app_raw.lower()
            is_url = _normalize_url_target(app_raw) is not None
            if not is_url and app_low and app_low == self._last_opened_app:
                self._not_run(cmd)
                if assessment is not None:
                    assessment.cancel()
                await self.gate.finalize(cmd, Verdict("deny", "app already focused"))
                timing.dispatched_t = self.clock.now()
                timing.extra["verdict"] = "deny"
                timing.extra["repeat_skipped"] = True
                self.confirmed.append(f"{cmd.as_written} (skipped: {app_low} already focused)")
                self.feedback.append(
                    f'"{cmd.args.get("text")}" is ALREADY focused in front on this display. Do NOT call open again — act inside the current window now (e.g. ctrl+l to type a URL, or click what you need).'
                )
                self._finish_timing(timing)
                return

        # Per-action fresh-screenshot guard for local VLMs: never chain blind click/type/return bursts
        is_ollama_vendor = str(getattr(self.provider, "vendor", "")).lower() == "ollama"
        if (
            not self.cfg.dry_run
            and not self._releasing
            and is_ollama_vendor
            and getattr(self, "_turn_reobserve", False)
            and cmd.verb not in {"wait", "done", "say", "answer", "note"}
        ):
            self._not_run(cmd)
            if assessment is not None:
                assessment.cancel()
            await self.gate.finalize(cmd, Verdict("deny", "reobserve_before_next_action"))
            timing.dispatched_t = self.clock.now()
            timing.extra["verdict"] = "deny"
            timing.extra["repeat_skipped"] = True
            timing.extra.setdefault("cmd_id", "reobserve_pause")
            self.feedback.append(
                "Paused after previous action to capture a fresh screenshot first. Inspect the updated screen before your next action."
            )
            self._log("reobserve_pause", skipped=cmd.raw)
            self._finish_timing(timing)
            return

        # Chrome/browser omnibox URL bypass: intercept typing a URL after cmd+l / cmd+t so autosuggest cannot hijack it
        if (
            not self.cfg.dry_run
            and not self._releasing
            and cmd.verb == "type"
            and getattr(self, "_omnibox_armed", False)
        ):
            typed_url = _normalize_url_target(str(cmd.args.get("text") or ""))
            if typed_url is not None:
                fg_title = str(getattr(self, "_turn_fg_title", "") or "")
                if not fg_title:
                    try:
                        _, fg_title, _ = await asyncio.to_thread(foreground_display)
                    except Exception:
                        fg_title = ""
                fg_low = fg_title.lower()
                browser_map = (
                    ("google chrome", "Google Chrome"),
                    ("chrome", "Google Chrome"),
                    ("safari", "Safari"),
                    ("brave", "Brave Browser"),
                    ("arc", "Arc"),
                    ("edge", "Microsoft Edge"),
                )
                fg_browser = next((name for key, name in browser_map if key in fg_low), None)
                if fg_browser:
                    from .noca_hybrid import BrowserController

                    self._not_run(cmd)
                    if assessment is not None:
                        assessment.cancel()
                    ev = await asyncio.to_thread(BrowserController().open_url, 0, typed_url, fg_browser)
                    await self.gate.finalize(cmd, Verdict("allow", "omnibox_bypass"))
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "allow"
                    timing.extra.setdefault("cmd_id", "omnibox_bypass")
                    self._omnibox_armed = False
                    self._turn_reobserve = True
                    self._navigated_url = False
                    self.confirmed.append(f'open "{typed_url}" (via browser controller, bypassed omnibox autosuggest)')
                    self.feedback.append(
                        f"Bypassed browser autosuggest and opened {ev.summary}. Look at the updated screen before your next action."
                    )
                    self._log("omnibox_bypass", url=typed_url, browser=fg_browser, ok=ev.ok)
                    self._finish_timing(timing)
                    return

        await super()._dispatch(cmd, timing, frame, assessment, plan)
        if timing.extra.get("verdict") == "allow" and not timing.extra.get("error"):
            if cmd.verb in {"click", "double", "type", "open"} and is_ollama_vendor:
                self._turn_reobserve = True
            if cmd.verb == "open":
                app_raw = str(cmd.args.get("text") or "").strip()
                is_open_url = _normalize_url_target(app_raw) is not None
                self._last_opened_app = "" if is_open_url else app_raw.lower()
                self._last_click_xy = None
                self._last_click_jpeg = None
                self._dup_click_streak = 0
                if is_open_url:
                    await asyncio.sleep(1.5)
                    self._navigated_url = False
                    self.feedback.append(
                        'Page navigated. Look at the loaded page now — if the requested website is visibly open, output `done "Opened <site>"` immediately; do NOT click randomly.'
                    )
            elif cmd.verb == "click" and "x" in cmd.args:
                self._last_click_xy = (int(cmd.args["x"]), int(cmd.args["y"]))
                self._last_click_jpeg = frame.jpeg
                self._dup_click_streak = 0
            elif cmd.verb == "type":
                typed = str(cmd.args.get("text") or "").strip()
                if _normalize_url_target(typed) is not None:
                    self._navigated_url = True
                self._last_opened_app = ""
                self._last_click_xy = None
                self._last_click_jpeg = None
                self._dup_click_streak = 0
            elif cmd.verb == "press":
                keys_raw = str(cmd.args.get("key") or " ".join(cmd.args.get("keys") or [])).lower()
                if any(combo in keys_raw for combo in ("cmd+l", "ctrl+l", "cmd+t", "ctrl+t")):
                    self._omnibox_armed = True
                if self._navigated_url and ("return" in keys_raw or "enter" in keys_raw):
                    await asyncio.sleep(1.5)
                    self._navigated_url = False
                    self.feedback.append(
                        'Page navigated. Look at the loaded page now — if the requested website is visibly open, output `done "Opened <site>"` immediately; do NOT click randomly.'
                    )
                self._last_opened_app = ""
                self._last_click_xy = None
                self._last_click_jpeg = None
                self._dup_click_streak = 0
            elif cmd.verb in {"double", "drag", "scroll"}:
                self._last_opened_app = ""
                self._last_click_xy = None
                self._last_click_jpeg = None
                self._dup_click_streak = 0

    async def _turn(self, turn: int) -> tuple[int, bool]:
        self._init_smart_state()
        self._turn_reobserve = False
        self._omnibox_armed = False
        try:
            wid, title, _ = await asyncio.to_thread(foreground_display)
            self._turn_fg_wid = int(wid or 0)
            self._turn_fg_title = str(title or "")
        except Exception:
            self._turn_fg_wid = 0
            self._turn_fg_title = ""
        n, stopped = await super()._turn(turn)
        if n == 0 and not stopped and not self.killswitch.stopped and not self._retried_zero:
            self._retried_zero = True
            self.feedback.append(
                "IMMEDIATE RETRY (no turn used): Your last reply produced 0 valid commands (empty or truncated syntax). "
                "Reply ONLY with valid command lines (`click X Y left`, `type \"...\"`, `press enter`, `open \"...\"`, or `done \"...\"`)."
            )
            self.print(f"turn {turn}: 0 valid commands — retrying immediately without counting turn")
            self._log("empty_retry", turn=turn)
            n, stopped = await super()._turn(turn)
        self._retried_zero = False
        return n, stopped

    async def _verify_or_quote_done(self, task: str, summary: str, cur: Frame | None) -> tuple[bool, str]:
        """Verify completion visually and quote page details when the task asks a question."""
        if cur is None or self.cfg.dry_run:
            return True, summary
        if not _QUERY_TASK_RE.search(task):
            return True, summary
        prov_spec = f"{getattr(self.provider, 'vendor', '')}:{getattr(self.provider, 'model', '')}".strip(":")
        info = await asyncio.to_thread(extract_screen_answer, task, cur.jpeg, self.confirmed, prov_spec)
        self._log("answer_check", **info)
        if info.get("answered") and info.get("quoted_answer"):
            quoted = info["quoted_answer"]
            if len(quoted) > len(summary) or quoted.lower() not in summary.lower():
                return True, quoted if len(summary) < 20 else f"{summary} — {quoted}"
            return True, summary
        if info.get("reached"):
            self.feedback.append(
                f"Screen verification: you are currently at {info['reached']}. "
                f"Still missing: {info.get('missing') or 'the requested information visible on screen'}. "
                "Do not call done until the target info is visible and quoted."
            )
            return False, summary
        return True, summary

    async def _run(self, task: str) -> RunResult:
        self._init_smart_state()
        self.task = task
        start = self.clock.now()
        if self.tasks.active() is None:
            self.tasks.add(task, activate=True)
        first = await self.ring.wait_first(timeout=5.0)
        if first is None:
            return RunResult("error", error="no frames captured")

        target_disp_label = ""
        if disp_match := await asyncio.to_thread(resolve_display_by_name, task):
            target_disp, disp_meta = disp_match
            target_disp_label = str(disp_meta.get("label") or "")
            cb_init = getattr(self, "_switch_display_cb", None) or getattr(self.executor, "_switch_display_cb", None)
            if cb_init is not None:
                cb_init(target_disp)
                await asyncio.sleep(0.35)
                first = self.ring.newest() or first
                self.print(f"switched capture -> {target_disp_label} per user screen reference")
                self._log("spatial_display_route", display=target_disp_label, display_id=target_disp.display_id)
                self.hints.append(
                    f"Screen capture is ALREADY focused on the user's requested {target_disp_label}. Look at this frame directly; do not open Display Settings."
                )

        if self.transcript:
            await self.ground_target(self.transcript[-1], first)
        else:
            await self.ground_target(task, first)

        # Inject durable agent harness + multi-monitor inventory + native `open` guidance
        # Keep local 8B VLM prompts lean (skip full memory/traceback dump so they stay fast & focused)
        is_ollama = str(getattr(self.provider, "vendor", "")).lower() == "ollama"
        try:
            mem_on = bool(load_settings().memory_enabled) and not is_ollama
        except Exception:
            mem_on = not is_ollama
        if mem_on:
            harness_ctx = await asyncio.to_thread(build_agent_context, task, 2100)
            if harness_ctx:
                self.hints.append(harness_ctx)
        win_summary = await asyncio.to_thread(describe_open_windows)
        self.hints.append(
            f'{win_summary}\nIMPORTANT: To switch to or open an app, ALWAYS write `open "Chrome"` (etc.) — never press win or click taskbar icons. Screen capture automatically switches to whichever monitor holds the target app.'
        )
        if str(getattr(self.provider, "vendor", "")).lower() == "ollama":
            mod = "cmd" if sys.platform == "darwin" else "ctrl"
            if getattr(self, "pointer", None) is not None:
                self.hints.append(
                    'LOCAL 2-MODEL FAST MODE (Planner -> Clicker): Output ONLY ONE command line per turn. '
                    'ZERO prose, ZERO thoughts, ZERO mid-task `say`/`note` chatter — stay silent until `done "<brief result>"` or a genuine blocker question. '
                    'For EVERY mouse click, use `point "Click <exact visible element>"` (or `point "Right click <element>"` / `point "Double click <element>"`) — NEVER guess raw X Y coordinates. '
                    f'Use `open "https://..."` for URLs, `type "..."` and `press ...` for keyboard. '
                    'Once the requested result is visibly complete on screen, IMMEDIATELY output `done "<brief result>"`.'
                )
            else:
                self.hints.append(
                    'LOCAL FAST MODE: Output ONLY ONE command line per turn. '
                    'ZERO prose, ZERO thoughts, ZERO mid-task `say`/`note` chatter — stay silent until `done "<brief result>"` or a genuine blocker question. '
                    'Use 0..1000 coordinates (0 0 top-left, 1000 1000 bottom-right). '
                    f'Use `open "https://..."` for URLs (never click address bar). '
                    'If the requested app, site, or clicked article is already visibly open (even on another domain), output `done "<brief result>"` immediately.'
                )

        # Dynamic initial budget via Gemini Decisions API (skip when running local Ollama)
        prov_spec = f"{getattr(self.provider, 'vendor', '')}:{getattr(self.provider, 'model', '')}".strip(":")
        init_budget, complexity = await asyncio.to_thread(
            estimate_initial_budget, task, first.jpeg, skip_cloud=is_ollama
        )
        self.cfg.max_turns = max(int(self.cfg.max_turns), init_budget, 16)
        self._log("budget_init", budget=self.cfg.max_turns, complexity=complexity)
        self.print(f"budget: {self.cfg.max_turns} turns ({complexity})")

        result = RunResult("max_turns")
        turn = 0
        while True:
            if turn >= self.cfg.max_turns:
                cur = self.ring.newest()
                if cur is not None and not self.cfg.dry_run:
                    prog = await evaluate_progress(
                        task, self.confirmed, turn, self.cfg.max_turns, cur.jpeg, skip_cloud=is_ollama
                    )
                    self._log("decision", backend=prog.get("source", "local"), turn=turn, **prog)
                    if prog["task_complete"] >= 0.75:
                        ans = await asyncio.to_thread(extract_screen_answer, task, cur.jpeg, self.confirmed, prov_spec)
                        if ans.get("answered") and ans.get("quoted_answer"):
                            result.status = "done"
                            result.summary = ans["quoted_answer"]
                            break
                    if (
                        prog["budget_action"] == "extend"
                        and prog["making_progress"] >= 0.50
                        and self.cfg.max_turns < _HARD_MAX_TURNS
                    ):
                        self.cfg.max_turns = min(_HARD_MAX_TURNS, self.cfg.max_turns + 6)
                        self._log("budget_extend", turn=turn, new_budget=self.cfg.max_turns, **prog)
                        self.print(f"budget extended to {self.cfg.max_turns} turns (gemini-decision-1)")
                        self.feedback.append(
                            f"Turn budget dynamically extended to {self.cfg.max_turns} turns because you are making progress. "
                            "Complete the remaining steps and quote what you see."
                        )
                        continue
                    if prog["budget_action"] == "stuck":
                        result.status = "stuck"
                        result.error = "gemini-decision-1 detected lack of forward progress"
                        break
                result.status = "max_turns"
                break

            if self.killswitch.stopped:
                result.status = "stopped"
                result.summary = self.killswitch.reason or "stopped"
                break
            await self._wait_if_paused()
            if self.killswitch.stopped:
                result.status = "stopped"
                result.summary = self.killswitch.reason or "stopped"
                break
            if self.clock.now() - start > self.cfg.max_seconds:
                result.status = "timeout"
                break
            if self.interrupted.is_set():
                await self._let_go_before_exit("interrupted")
                released = self.executor.release_all()
                if released:
                    self.print(f"released held input: {' '.join(e.describe() for e in released)}")
                self.print("interrupted: waiting for the user to be idle for 1.5 s")
                while self.user_idle and self.user_idle() < 1.5 and not self.killswitch.stopped:
                    await asyncio.sleep(0.1)
                self.interrupted.clear()
                self.feedback.append("Re-check the screen before acting.")

            turn += 1
            early = None
            if (
                self._turn_mutated
                and not self._refused_turn
                and self.cfg.early_done_threshold is not None
                and self.decider is not None
                and not self.cfg.dry_run
            ):
                self._hold = asyncio.Event()
                early = asyncio.create_task(self._early_done())

            self._turn_mutated = False
            self._inspected = self._showed = self._refused_turn = False
            self._turn_verbs = set()
            self._turn_actions, self._repeat_blocked = [], []
            self._force_stuck_reason = ""
            changes0 = getattr(self.ring, "changes", None)
            turn_task = asyncio.create_task(self._turn(turn))

            if early is not None:
                try:
                    p = await early
                except BaseException:
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    raise
                if p is not None and p >= self.cfg.early_done_threshold:
                    cur = self.ring.newest()
                    ok_q, quoted = await self._verify_or_quote_done(task, "", cur)
                    if ok_q:
                        turn_task.cancel()
                        await asyncio.gather(turn_task, return_exceptions=True)
                        self._hold = None
                        self._log("early_done", turn=turn, p=p)
                        result.status, result.verified_p = "done", p
                        result.summary = quoted or f"verified complete by step_done (p={p:.2f})"
                        turn -= 1
                        break
                self._hold.set()
                self._hold = None

            try:
                n, _stopped = await turn_task
            except Exception as exc:
                result.status, result.error = "error", f"{type(exc).__name__}: {str(exc)[:300]}"
                break

            result.commands += n
            if self.killswitch.stopped:
                result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                break
            if self._force_stuck_reason:
                result.status = "stuck"
                result.error = self._force_stuck_reason
                break
            if self.cfg.guide and self._showed and (self._done_summary is not None or not self._inspected):
                result.status = "done"
                result.summary = self._done_summary or " ".join(self.said[-2:]) or "answered"
                break
            if self._done_summary is None and self._asked():
                result.status, result.summary = "asked", self.said[-1]
                self._log("asked", turn=turn, said=self.said[-1])
                break
            if self._done_summary is not None:
                summary = self._done_summary
                p = await self._verify_done(summary) if self.cfg.verify_done else None
                result.verified_p = p
                if self.cfg.verify_done and not self.cfg.dry_run and p is None:
                    result.status, result.summary = "unverified", summary
                    result.error = "model said done but step_done returned no verdict"
                    break
                if p is not None and p < self.cfg.done_threshold:
                    if not self.cfg.dry_run and self._after_repeat(changes0, result):
                        break
                    if not self.cfg.dry_run and turn < self.cfg.max_turns:
                        self.print(f"not done yet: step_done p={p:.2f} < {self.cfg.done_threshold}, continuing")
                        self.feedback.append(
                            f"Verifier thinks the task is not done yet (p={p:.2f}). Check the screen and continue."
                        )
                        self._done_summary = None
                        continue
                    result.status = "unverified"
                    result.summary = summary
                    result.error = f"step_done p={p:.2f} < {self.cfg.done_threshold}"
                    break
                cur = self.ring.newest()
                ok_q, enriched = await self._verify_or_quote_done(task, summary, cur)
                if not ok_q and turn < self.cfg.max_turns:
                    self._done_summary = None
                    continue
                result.status, result.summary = "done", enriched
                break

            await self._settle()
            # Give browser/app UI clicks ~1s to finish navigating & painting before the next screenshot
            if not self.cfg.dry_run and (self._turn_verbs & {"click", "double"}):
                await asyncio.sleep(1.0)
            # Turn-level loop breaker: catch identical repeated command sequences (e.g. local VLMs looping ctrl+t / type)
            turn_sig = tuple(
                str(c).strip().lower()
                for c in getattr(self, "_turn_actions", [])
                if not str(c).strip().lower().startswith("wait")
            )
            if turn_sig and not self.cfg.dry_run:
                if turn_sig == self._last_turn_sig:
                    self._turn_repeat_streak += 1
                    if self._turn_repeat_streak >= 2:
                        cur = self.ring.newest()
                        prov_spec = f"{getattr(self.provider, 'vendor', '')}:{getattr(self.provider, 'model', '')}".strip(":")
                        is_pure_query = bool(_QUERY_TASK_RE.search(task)) and not bool(
                            re.search(r"\b(click|press|type|submit|select|scroll)\b", task, re.I)
                        )
                        if cur is not None and is_pure_query:
                            ans = await asyncio.to_thread(extract_screen_answer, task, cur.jpeg, self.confirmed, prov_spec)
                            if ans.get("answered") and ans.get("quoted_answer"):
                                result.status = "done"
                                result.summary = ans["quoted_answer"]
                                self._log("loop_resolved_done", turn=turn, summary=result.summary)
                                break
                        self.print("loop halted: repeated identical consecutive turn")
                        self._log("loop_halted", turn=turn, sig=list(turn_sig))
                        result.status = "stuck"
                        result.error = "loop breaker stopped repeated identical turn"
                        break
                else:
                    self._last_turn_sig = turn_sig
                    self._turn_repeat_streak = 1

            # Follow the foreground window automatically if an action activated an app on another monitor
            cb = getattr(self, "_switch_display_cb", None)
            if cb is not None and not self.cfg.dry_run:
                _, _, fg_disp = await asyncio.to_thread(foreground_display)
                cur_f = self.ring.newest()
                cur_id = cur_f.display.display_id if cur_f and cur_f.display else None
                if fg_disp is not None and cur_id is not None and fg_disp.display_id != cur_id:
                    cb(fg_disp)
                    await asyncio.sleep(0.35)
            if self._after_repeat(changes0, result):
                break

        # Never finish with an empty summary
        if result.status != "done" or not (result.summary or "").strip():
            cur = self.ring.newest()
            prov_spec = f"{getattr(self.provider, 'vendor', '')}:{getattr(self.provider, 'model', '')}".strip(":")
            result.summary = await asyncio.to_thread(
                extract_partial_report, task, self.confirmed, cur.jpeg if cur else None, result.status, prov_spec
            )

        result.turns = turn
        for w in self._watchers:
            w.cancel()
        await asyncio.gather(*self._watchers, return_exceptions=True)
        self._watchers = []
        await self._let_go_before_exit(f"run ended: {result.status}")
        released = self.executor.release_all()
        if released:
            self.print(f"released held input: {' '.join(e.describe() for e in released)}")
        result.timings = self.timings
        for t in self.timings:
            self._log("timing", **t.to_dict())
        self._log(
            "run_done",
            status=result.status,
            summary=result.summary,
            turns=turn,
            commands=result.commands,
            error=result.error,
        )
        if not self.cfg.dry_run and result.status != "stopped":
            try:
                mem_on = bool(load_settings().memory_enabled)
            except Exception:
                mem_on = True
            if mem_on:
                worked = list(dict.fromkeys(str(c).strip() for c in self.confirmed if str(c).strip()))[-4:]
                failed_list: list[str] = [str(x).strip() for x in getattr(self, "_repeat_blocked", [])[:2] if str(x).strip()]
                if result.error:
                    failed_list.append(str(result.error).strip())
                lesson_txt = (
                    (result.summary or "").strip()
                    if result.status == "done"
                    else f"{result.status}: {(result.error or result.summary or '').strip()}"
                )
                cur_f = self.ring.newest()
                cur_disp_s = target_disp_label or (
                    f"Display id={cur_f.display.display_id}" if cur_f and cur_f.display else ""
                )
                record_experience_async(
                    source="session" if isinstance(self, SessionBrain) else "cli",
                    task=task,
                    status=result.status,
                    turns=turn,
                    commands=result.commands,
                    duration_s=self.clock.now() - start,
                    display=cur_disp_s,
                    worked=worked,
                    failed=failed_list,
                    lesson=lesson_txt,
                )
        return result


class SmartBrain(SmartBrainMixin, Brain):
    """Hardened standalone Brain used by cli_run and GUI Planner."""


class SmartSessionBrain(SmartBrainMixin, SessionBrain):
    """Hardened SessionBrain used by serve_brain / MCP server."""

    async def report(self, timing):
        if "cmd_id" not in timing.extra:
            return
        await super().report(timing)

    async def _turn(self, turn: int) -> tuple[int, bool]:
        out = await SmartBrainMixin._turn(self, turn)
        await self.report_updates()
        return out

    async def run(self, task: str) -> RunResult:
        out = await SessionBrain.run(self, task)
        return out
