"""Hardened, fast Freefall CLI runner wrapped around SmartBrain + GeminiDecider."""

from __future__ import annotations

import argparse
import asyncio
import math
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .platform_utils import ensure_dpi_aware, make_live_backend as make_act_backend
from freefall.act.interrupt import UserInputMonitor
from freefall.brain import BrainConfig, timing_table
from freefall.capture.backends import make_backend
from freefall.capture.capturer import Capturer
from freefall.capture.displays import cursor_position, pick_display
from freefall.capture.gate import ChangeGate
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import Config, load_config
from freefall.providers import get_provider
from freefall.providers._http import aclose_all
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.tasks import TaskStore
from freefall.telemetry import Telemetry

from freefall.decide.local import LocalDecider
from .decisions import GeminiDecider
from .settings import RUNS_DIR, get_gemini_api_key, load_settings
from .smart_brain import OllamaPointer, SmartBrain, SmartExecutor

DEFAULT_PROVIDER = "gemini:gemini-4-hydrogen"


async def _run_cli(args: argparse.Namespace) -> int:
    ensure_dpi_aware()
    get_gemini_api_key()

    cfg = load_config(Path(args.config)) if args.config else Config()
    cfg.provider = args.provider or DEFAULT_PROVIDER
    cfg.display = int(args.display if args.display is not None else 1)
    cfg.max_turns = max(16, int(args.max_turns or 18))
    cfg.max_tokens = int(args.max_tokens or 2048)
    cfg.max_seconds = float(args.max_seconds or 180.0)
    cfg.max_edge = int(args.max_edge or 1024)
    cfg.jpeg_quality = int(args.jpeg_quality or 68)
    cfg.fps = float(args.fps or 6.0)
    cfg.change_threshold = float(args.change_threshold or 1.5)
    cfg.app_response_timeout_s = float(args.app_response_timeout or 0.5)
    cfg.runs_dir = str(args.runs_dir or RUNS_DIR)
    cfg.dry_run = bool(args.dry_run and not args.live)
    if args.stt_language:
        cfg.stt_language = args.stt_language

    live = bool(args.live and not args.dry_run)
    clock = SessionClock()
    tele = Telemetry(cfg.runs_dir, clock, session_id=uuid.uuid4().hex[:6])

    def out(msg: str) -> None:
        print(f"[{clock.now():7.3f}] {msg}", flush=True)

    provider = get_provider(cfg.provider, cfg)
    decider = GeminiDecider()
    killswitch = KillSwitch()
    executor = SmartExecutor(make_act_backend(), clock, killswitch, live=live)
    display = pick_display(cfg.display)
    ring = FrameRing(cfg.ring_size)

    def _capture_lost(exc: BaseException) -> None:
        out(f"capture stopped: {exc}")
        killswitch.trigger("capture lost")

    def _make_capturer(disp) -> Capturer:
        return Capturer(
            make_backend("auto"),
            disp,
            clock,
            ring,
            fps=cfg.fps,
            max_edge=cfg.max_edge,
            jpeg_quality=cfg.jpeg_quality,
            gate=ChangeGate(min(float(cfg.change_threshold), 0.1), min(float(cfg.heartbeat_s), 0.35)),
            on_capture_lost=_capture_lost,
        )

    capturer_box = [_make_capturer(display)]
    cur_disp_id = [display.display_id]
    disp_lock = __import__("threading").Lock()
    brain_ref: list[SmartBrain | None] = [None]

    def switch_display(new_disp) -> None:
        if new_disp is None:
            return
        with disp_lock:
            if new_disp.display_id == cur_disp_id[0]:
                return
            old = capturer_box[0]
            cur_disp_id[0] = new_disp.display_id
            capturer_box[0] = _make_capturer(new_disp).start()
        try:
            old.stop()
        except Exception:
            pass
        if brain_ref[0] is not None:
            brain_ref[0]._last_click_jpeg = None
            brain_ref[0]._last_click_xy = None
        out(f"capture switched -> display {new_disp.display_id} {new_disp.width_pt:.0f}x{new_disp.height_pt:.0f}px")

    executor._switch_display_cb = switch_display
    cap_name = getattr(capturer_box[0].backend, "name", "auto")
    out(
        f"capture: {cap_name} display {display.display_id} {display.width_pt:.0f}x{display.height_pt:.0f}px, "
        f"<= {cfg.max_edge}px q={cfg.jpeg_quality}, provider={cfg.provider}"
    )
    capturer_box[0].start()

    async def _deny_confirm(_cmd: Any, _verdict: Any) -> bool:
        return False

    gate = SafetyGate(
        decider,
        threshold=cfg.risk_threshold,
        timeout_s=cfg.risk_timeout_s,
        mode=cfg.risk_check,
        confirm=_deny_confirm,
        live=live,
        confirmations=cfg.confirmations and not args.no_confirm,
        fast_path=cfg.risk_fast_path,
    )
    tasks = TaskStore(":memory:", session=tele.session_id)
    ptr = None
    try:
        g_spec = (getattr(load_settings(), "grounder", "") or "").strip()
        p_spec = f"{getattr(provider, 'vendor', '')}:{getattr(provider, 'model', '')}".strip(":")
        if g_spec and g_spec.lower().startswith("ollama:") and g_spec != p_spec:
            ptr = OllamaPointer(g_spec, cfg)
    except Exception:
        ptr = None
    brain = SmartBrain(
        provider=provider,
        decider=LocalDecider() if str(getattr(provider, "vendor", "")).lower() == "ollama" else decider,
        ring=ring,
        executor=executor,
        gate=gate,
        clock=clock,
        telemetry=tele,
        tasks=tasks,
        killswitch=killswitch,
        printer=out,
        pointer=ptr,
        cursor=cursor_position,
        ax_chain=None,
        config=BrainConfig(
            max_turns=cfg.max_turns,
            max_seconds=cfg.max_seconds,
            max_tokens=cfg.max_tokens,
            frames_per_turn=cfg.frames_per_turn,
            app_response_timeout_s=cfg.app_response_timeout_s,
            coordinate_space=cfg.coordinate_space,
            language=cfg.stt_language,
            dry_run=not live,
            show_events=not args.quiet,
            app_client=True,
        ),
    )
    brain._switch_display_cb = switch_display
    brain._pause_file = Path(args.pause_file) if getattr(args, "pause_file", "") else None
    brain_ref[0] = brain

    tele.event(
        "session",
        version="0.2.0-smart",
        live=live,
        provider=cfg.provider,
        decider=decider.name,
        task=args.text,
    )

    monitor = None
    mouse_stop = threading.Event()
    mouse_thread = None
    if not args.no_tap:
        loop = asyncio.get_running_loop()
        # Only hook Esc x2 killswitch — do not abort streaming turns on stray keystrokes!
        monitor = UserInputMonitor(
            killswitch,
            on_user_input=None,
            on_kill=lambda: loop.call_soon_threadsafe(out, "KILL SWITCH: Esc x2, stopping"),
        ).start()
        if live:
            def _mouse_watchdog() -> None:
                start_t = time.monotonic()
                prev_pos: tuple[float, float] | None = None
                while not mouse_stop.is_set() and not killswitch.stopped:
                    time.sleep(0.08)
                    try:
                        pos = cursor_position()
                    except Exception:
                        continue
                    now = time.monotonic()
                    if prev_pos is not None and (now - start_t) > 0.8:
                        moved = math.hypot(pos[0] - prev_pos[0], pos[1] - prev_pos[1])
                        since_agent = now - float(getattr(executor, "_last_agent_mouse_t", 0.0))
                        if moved > 45.0 and since_agent > 0.40:
                            killswitch.trigger("user took over mouse")
                            loop.call_soon_threadsafe(out, f"STOPPED: user took over mouse ({moved:.0f}px move)")
                            return
                    prev_pos = pos

            mouse_thread = threading.Thread(target=_mouse_watchdog, name="FreefallMouseWatchdog", daemon=True)
            mouse_thread.start()

    try:
        out(f"task: {args.text}")
        result = await brain.run(args.text)
    finally:
        mouse_stop.set()
        if mouse_thread is not None:
            mouse_thread.join(timeout=0.3)
        executor.release_all()
        capturer_box[0].stop()
        if monitor:
            monitor.stop()
        await aclose_all()

    out(
        f"result: {result.status} after {result.turns} turn(s), {result.commands} command(s)"
        + (f": {result.summary}" if result.summary else "")
        + (f" [{result.error}]" if result.error else "")
    )
    if result.timings:
        print(timing_table(result.timings), flush=True)
    print(f"log: {tele.path}", flush=True)
    tele.close()
    tasks.close()
    return 0 if result.status in {"done", "asked"} else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Hardened Freefall SmartBrain CLI runner")
    p.add_argument("--config", help="TOML config path")
    p.add_argument("--provider", default=DEFAULT_PROVIDER)
    p.add_argument("--display", type=int, default=1)
    p.add_argument("--max-turns", type=int, default=18)
    p.add_argument("--max-tokens", type=int, default=2048)
    p.add_argument("--max-seconds", type=float, default=180.0)
    p.add_argument("--max-edge", type=int, default=1024)
    p.add_argument("--jpeg-quality", type=int, default=68)
    p.add_argument("--fps", type=float, default=6.0)
    p.add_argument("--change-threshold", type=float, default=1.5)
    p.add_argument("--app-response-timeout", type=float, default=0.5)
    p.add_argument("--runs-dir", default=str(RUNS_DIR))
    p.add_argument("--stt-language", default="")
    p.add_argument("--pause-file", default="")
    p.add_argument("--text", required=True)
    p.add_argument("--live", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes-live", action="store_true")
    p.add_argument("--no-confirm", action="store_true")
    p.add_argument("--no-tap", action="store_true")
    p.add_argument("--quiet", action="store_true")
    args = p.parse_args(argv)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
