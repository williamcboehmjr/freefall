"""Hardened Freefall Brain WebSocket + control server for MCP and Shell clients."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from .platform_utils import ensure_dpi_aware
from freefall.brain import BrainConfig
from freefall.brain.prompt import BACKGROUND_HINT
from freefall.commands import MAX_TYPE_CHARS
from freefall.config import Config, load_config
from freefall.platforms import resolve_platform
from freefall.providers import get_provider
import freefall.server as _srv_mod
import freefall.server.session as _sess_mod
from freefall.server.dispatch import WireGate, scripted
from freefall.server.session import Session, failure_message, history_hint, log, memory_hint

from .decisions import GeminiDecider
from .memory import record_experience_async
from .noca_hybrid import HybridPlanner, NocaHybridOrchestrator
from .settings import FREEFALL_TOML_PATH, RUNS_DIR, apply_ollama_env, get_gemini_api_key, load_settings
from .smart_brain import SmartSessionBrain


class SmartSession(Session):
    """Session subclass using SmartSessionBrain, GeminiDecider, and full summary reporting."""

    def brain(self, provider=None, decider=None, planning=False, model=None):
        cfg = self.cfg
        decision = GeminiDecider() if model is None else GeminiDecider()
        from freefall.server.dispatch import WireSink
        from freefall.app_notes import AppNotes
        import json

        sink = WireSink(self, scripted=planning and scripted(provider or cfg.provider))
        sink.held.keys = list(self.state.get("held", []))
        guide = self.mode == "guide"
        b = SmartSessionBrain(
            provider=model or get_provider(provider or cfg.provider, cfg),
            decider=decision,
            ring=self.ring,
            executor=sink,
            clock=self.clock,
            tasks=self.tasks,
            gate=WireGate(self, decision),
            printer=lambda msg: log(f"[{self.clock.now():7.3f}] {msg}"),
            pointer=None if guide else self.pointer(),
            elements=self.elements if self.target_app and not self.local else None,
            app_notes=AppNotes.in_data_dir(cfg.data_dir) if self.app_notes and getattr(cfg, "data_dir", "") else None,
            telemetry=self.telemetry,
            config=BrainConfig(
                dry_run=self.mode == "dry-run",
                max_turns=max(16, int(cfg.max_turns)),
                max_seconds=float(cfg.max_seconds),
                max_tokens=max(2048, int(cfg.max_tokens)),
                frames_per_turn=cfg.frames_per_turn,
                app_response_timeout_s=float(cfg.app_response_timeout_s),
                coordinate_space=cfg.coordinate_space,
                language=cfg.stt_language,
                guide=guide,
                platform=self.platform,
                app_client=not self.local,
                background=self.mode == "background",
                draw="draw" in self.capabilities and not self.local,
                draw_visible="draw.visible" in self.capabilities and not self.local,
            ),
        )
        if planning and not self.local and self.mode == "background" and resolve_platform(self.platform) == "macos":
            b.hints.append(BACKGROUND_HINT)
        if planning and self.draw_notes:
            b.hints.extend(self.draw_notes)
            self.draw_notes = []
        state_hint = {k: v for k, v in self.state.items() if k not in ("ax_focus", "drive_consent")}
        if state_hint:
            b.hints.append("Client state (untrusted): " + json.dumps(state_hint)[:1024])
        if planning and self.memory:
            hint = memory_hint(self.memory)
            b.hints.append(hint)
            b.private_hints.append(hint)
        if planning and not guide and (earlier := self.history):
            hint = history_hint(earlier)
            b.hints.append(hint)
            b.private_hints.append(hint)
        if guide and self.guide_history:
            b.hints.append(
                "Earlier in this conversation (oldest first):\n"
                + "\n".join(f"- User asked: {q!r}; you answered: {a}" for q, a in self.guide_history[-6:])
            )
        return b

    async def plan(self, b, t, routine=None):
        try:
            await self.publish_tasks()
            await self.label("Thinking")
            # NOCA Hybrid fast-path: handle clean deterministic browser/terminal tasks (e.g. open chrome + URL, list/switch tabs)
            if routine is None:
                try:
                    hybrid_on = bool(getattr(load_settings(), "hybrid_mode", True))
                except Exception:
                    hybrid_on = True
                if hybrid_on:
                    fast_steps = HybridPlanner.try_fast_plan(t.title)
                    if fast_steps and all(s.profile in ("browser", "terminal") for s in fast_steps):
                        runs_path = Path(self.cfg.runs_dir) if getattr(self.cfg, "runs_dir", "") else RUNS_DIR
                        orch = NocaHybridOrchestrator(runs_dir=runs_path)
                        res = await asyncio.to_thread(orch.run, t.title, steps=fast_steps)
                        if res.status == "succeeded":
                            self.remember(t, res.summary)
                            self.tasks.note(res.summary, t.id)
                            record_experience_async(
                                task=t.title,
                                status="done",
                                lesson=res.summary,
                                turns=len(fast_steps),
                                commands=len(res.evidence),
                                duration_s=res.duration_s,
                                worked=[f"{e.profile}: {e.summary}" for e in res.evidence if e.ok],
                                failed=[],
                                source="mcp-hybrid",
                            )
                            log(f"task {t.id} hybrid done ({res.duration_s:.2f}s): {res.summary}")
                            self.tasks.done(t.id)
                            self.current = None
                            await self.publish_tasks()
                            await self.label("Listening")
                            return
                        log(f"task {t.id} hybrid fast-path incomplete ({res.summary}); falling back to SmartSessionBrain")
            async with asyncio.timeout(self.cfg.max_seconds):
                await self.fresh()
                self.planning = b
                try:
                    result = await b.run(t.title)
                finally:
                    self.planning = None
            said = " ".join(b.said[-2:])
            outcome = result.summary or said or result.status
            if result.status != "done":
                outcome = f"not finished ({result.status}); {outcome}" if outcome != result.status else f"not finished ({result.status})"
            self.remember(t, outcome)
            if result.status in ("done", "asked"):
                self.tasks.note(result.summary or result.status, t.id)
            else:
                msg = result.summary or failure_message(result)
                self.tasks.note(msg, t.id)
                self.stopped.add(t.id)
                log(f"task {t.id} {result.status}: {msg}")
                await self.emit("error", code=result.status, message=msg)
        except TimeoutError:
            msg = "Task exceeded its time limit"
            self.stopped.add(t.id)
            self.tasks.note(msg, t.id)
            await self.emit("error", code="timeout", message=msg)
        except Exception as exc:
            await self.task_crashed(t, exc)
        self.tasks.done(t.id)
        self.current = None
        await self.publish_tasks()
        await self.label("Listening")


def main(argv: list[str] | None = None) -> int:
    ensure_dpi_aware()
    get_gemini_api_key()
    apply_ollama_env()

    # Clear any zombie active/queued tasks left behind by prior crashed runs
    try:
        import sqlite3

        db_path = Path.home() / ".freefall" / "tasks.sqlite"
        if db_path.is_file():
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE tasks SET status='done' WHERE status != 'done'")
            conn.commit()
            conn.close()
    except Exception:
        pass

    p = argparse.ArgumentParser(description="Hardened Freefall Brain Server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--provider", default="gemini:gemini-4-hydrogen")
    p.add_argument("--config", default=str(FREEFALL_TOML_PATH) if FREEFALL_TOML_PATH.is_file() else "")
    p.add_argument("--runs-dir", default=str(RUNS_DIR))
    args = p.parse_args(argv)

    cfg = load_config(Path(args.config)) if args.config else Config()
    cfg.provider = args.provider or "gemini:gemini-4-hydrogen"
    cfg.max_turns = max(16, int(cfg.max_turns))
    cfg.max_tokens = max(2048, int(cfg.max_tokens))
    cfg.max_edge = min(1024, int(cfg.max_edge or 1024))
    cfg.jpeg_quality = min(68, int(cfg.jpeg_quality or 68))
    cfg.app_response_timeout_s = min(0.5, float(cfg.app_response_timeout_s or 0.5))
    cfg.runs_dir = str(args.runs_dir or RUNS_DIR)
    cfg.log_sessions = True
    cfg.decider = "local"

    # Inject SmartSession cleanly into freefall.server before Hub starts
    _sess_mod.Session = SmartSession
    _srv_mod.Session = SmartSession

    try:
        asyncio.run(_srv_mod.serve(args.host, args.port, cfg))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
