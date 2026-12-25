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
from .noca_engine import NocaOrchestrator, SessionComputerAdapter
from .noca_hybrid import CompactStepLedger, HybridPlanner, NocaHybridOrchestrator
from .settings import FREEFALL_TOML_PATH, RUNS_DIR, apply_ollama_env, get_gemini_api_key, load_settings
from .smart_brain import OllamaPointer, SmartSessionBrain
from freefall.decide.local import LocalDecider
from freefall.safety.killswitch import KillSwitch


class _NocaStopHandle:
    """Minimal stop handle matching Session.planning.killswitch for freefall_stop."""

    def __init__(self) -> None:
        self.killswitch = KillSwitch()


class SmartSession(Session):
    """Session subclass using SmartSessionBrain, local/Gemini decider, and full summary reporting."""

    def brain(self, provider=None, decider=None, planning=False, model=None):
        from .opencode_model import is_noca_provider

        cfg = self.cfg
        active_spec = provider or cfg.provider
        if decider is not None:
            decision = decider
        elif is_noca_provider(active_spec):
            decision = LocalDecider()
        else:
            decision = GeminiDecider()
        from freefall.server.dispatch import WireSink
        from freefall.app_notes import AppNotes
        import json

        sink = WireSink(self, scripted=planning and scripted(provider or cfg.provider))
        sink.held.keys = list(self.state.get("held", []))
        try:
            self.confirmations = bool(getattr(load_settings(), "confirm_destructive", False))
        except Exception:
            pass
        guide = self.mode == "guide"
        ptr = None if guide else self.pointer()
        if ptr is None and not guide:
            try:
                grounder_spec = (getattr(load_settings(), "grounder", "") or "").strip()
            except Exception:
                grounder_spec = ""
            if (
                grounder_spec
                and grounder_spec.lower().startswith("ollama:")
                and grounder_spec != str(active_spec or "").strip()
            ):
                try:
                    ptr = OllamaPointer(grounder_spec, cfg)
                except Exception:
                    ptr = None
        b = SmartSessionBrain(
            provider=model or get_provider(provider or cfg.provider, cfg),
            decider=decision,
            ring=self.ring,
            executor=sink,
            clock=self.clock,
            tasks=self.tasks,
            gate=WireGate(self, decision),
            printer=lambda msg: log(f"[{self.clock.now():7.3f}] {msg}"),
            pointer=ptr,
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
            # NOCA Hybrid pipeline: plan with fast-path / active Ollama / Gemini and run deterministic steps before VLM computer steps
            if routine is None:
                try:
                    cur_settings = load_settings()
                    hybrid_on = bool(getattr(cur_settings, "hybrid_mode", True))
                    ollama_url = getattr(cur_settings, "ollama_base_url", None)
                except Exception:
                    hybrid_on = True
                    ollama_url = None
                if hybrid_on:
                    active_provider = (
                        f"{getattr(b.provider, 'vendor', '')}:{getattr(b.provider, 'model', '')}".strip(":")
                        or self.cfg.provider
                    )
                    from .opencode_model import is_noca_provider

                    if self.mode != "guide" and is_noca_provider(active_provider):
                        runs_path = Path(self.cfg.runs_dir) if getattr(self.cfg, "runs_dir", "") else RUNS_DIR
                        stop_handle = _NocaStopHandle()
                        orch_noca = NocaOrchestrator(
                            provider=active_provider,
                            ollama_base_url=ollama_url,
                            computer=SessionComputerAdapter(self),
                            runs_dir=runs_path,
                        )
                        async with asyncio.timeout(self.cfg.max_seconds):
                            self.planning = stop_handle
                            try:
                                res = await orch_noca.run(
                                    t.title,
                                    cancel_fn=lambda: stop_handle.killswitch.stopped,
                                    on_log=lambda k, m: log(f"task {t.id} [{k}] {m}"),
                                )
                            finally:
                                self.planning = None
                        record_experience_async(
                            task=t.title,
                            status="done" if res.status == "succeeded" else res.status,
                            lesson=res.summary,
                            turns=len(res.steps),
                            commands=sum(o.tool_calls for o in res.outcomes),
                            duration_s=res.duration_s,
                            worked=[f"{o.profile}: {o.conclusion}" for o in res.outcomes if o.status == "completed"],
                            failed=[f"{o.profile}: {o.conclusion}" for o in res.outcomes if o.status != "completed"],
                            source="noca-engine",
                        )
                        if res.status == "succeeded":
                            self.remember(t, res.summary)
                            self.tasks.note(res.summary, t.id)
                            log(f"task {t.id} noca succeeded ({res.model}, {res.duration_s:.2f}s): {res.summary}")
                        elif res.status == "asked":
                            q_msg = res.question or res.summary
                            self.remember(t, q_msg)
                            self.tasks.note(q_msg, t.id)
                            await self.emit("say", text=q_msg)
                        else:
                            self.tasks.note(res.summary, t.id)
                            self.stopped.add(t.id)
                            log(f"task {t.id} noca {res.status} ({res.model}, {res.duration_s:.2f}s): {res.summary}")
                            await self.emit("error", code=res.status, message=res.summary)
                        self.tasks.done(t.id)
                        self.current = None
                        await self.publish_tasks()
                        await self.label("Listening")
                        return
                    planned_steps = await asyncio.to_thread(
                        HybridPlanner.plan, t.title, active_provider, ollama_url
                    )
                    planner_src = HybridPlanner._last_planner_source
                    log(f"task {t.id} hybrid plan ({planner_src}, {len(planned_steps)} steps)")
                    if planned_steps and all(s.profile in ("browser", "terminal") for s in planned_steps):
                        runs_path = Path(self.cfg.runs_dir) if getattr(self.cfg, "runs_dir", "") else RUNS_DIR
                        orch = NocaHybridOrchestrator(runs_dir=runs_path)
                        res = await asyncio.to_thread(orch.run, t.title, steps=planned_steps)
                        if res.status == "succeeded":
                            self.remember(t, res.summary)
                            self.tasks.note(res.summary, t.id)
                            record_experience_async(
                                task=t.title,
                                status="done",
                                lesson=res.summary,
                                turns=len(planned_steps),
                                commands=len(res.evidence),
                                duration_s=res.duration_s,
                                worked=[f"{e.profile}: {e.summary}" for e in res.evidence if e.ok],
                                failed=[],
                                source="mcp-hybrid",
                            )
                            log(f"task {t.id} hybrid done ({planner_src}, {res.duration_s:.2f}s): {res.summary}")
                            self.tasks.done(t.id)
                            self.current = None
                            await self.publish_tasks()
                            await self.label("Listening")
                            return
                        log(f"task {t.id} hybrid plan incomplete ({res.summary}); falling back to SmartSessionBrain")
                    elif planned_steps and planned_steps[0].profile in ("browser", "terminal"):
                        runs_path = Path(self.cfg.runs_dir) if getattr(self.cfg, "runs_dir", "") else RUNS_DIR
                        orch = NocaHybridOrchestrator(runs_dir=runs_path)
                        ledger = CompactStepLedger()
                        worked: list[str] = []
                        failed: list[str] = []
                        last_summary = ""
                        last_status = "done"
                        total_cmds = 0
                        t0_h = asyncio.get_running_loop().time()
                        log(
                            f"task {t.id} hybrid split ({planner_src}): "
                            + " | ".join(f"[{s.profile}:{s.action}] {s.title}" for s in planned_steps)
                        )
                        async with asyncio.timeout(self.cfg.max_seconds):
                            for step_idx, step in enumerate(planned_steps):
                                if step.profile in ("browser", "terminal"):
                                    ev = await asyncio.to_thread(orch._execute_profile, step)
                                    ledger.add(step, ev)
                                    total_cmds += 1
                                    if ev.ok:
                                        worked.append(f"{ev.profile}: {ev.summary}")
                                        last_summary = ev.summary
                                        log(f"task {t.id} step {step.id} [{step.profile}] ok: {ev.summary}")
                                        if step.profile == "browser":
                                            await asyncio.sleep(1.0)
                                        continue
                                    log(f"task {t.id} step {step.id} [{step.profile}] failed ({ev.summary}); falling back to computer step")
                                    step_instr = step.title
                                else:
                                    step_instr = str(step.args.get("instruction") or step.title)

                                ledger_txt = ledger.render()
                                step_prompt = (f"{ledger_txt}\n\n" if ledger_txt else "") + (
                                    f"Current step ({step_idx + 1}/{len(planned_steps)}): {step_instr}\n"
                                    "Complete ONLY this step on screen and call `done` once it is visibly complete."
                                )
                                step_brain = self.brain(provider=active_provider, planning=True)
                                await self.fresh()
                                self.planning = step_brain
                                try:
                                    s_res = await step_brain.run(step_prompt)
                                finally:
                                    self.planning = None
                                total_cmds += int(getattr(s_res, "commands", 0) or 0)
                                s_said = " ".join(step_brain.said[-2:])
                                s_summary = s_res.summary or s_res.error or s_said or s_res.status
                                from .noca_hybrid import StepEvidence

                                ev_c = StepEvidence(step.id, "computer", s_res.status == "done", s_summary, {})
                                ledger.add(step, ev_c)
                                last_summary = s_summary
                                last_status = s_res.status
                                if s_res.status == "done":
                                    worked.append(f"computer: {s_summary}")
                                    log(f"task {t.id} step {step.id} [computer] done: {s_summary}")
                                else:
                                    failed.append(f"computer: {s_summary}")
                                    log(f"task {t.id} step {step.id} [computer] {s_res.status}: {s_summary}")
                                    break

                        dur_h = asyncio.get_running_loop().time() - t0_h
                        outcome = last_summary or last_status
                        if last_status != "done":
                            outcome = f"not finished ({last_status}); {outcome}" if outcome != last_status else f"not finished ({last_status})"
                        self.remember(t, outcome)
                        if last_status in ("done", "asked"):
                            self.tasks.note(last_summary or last_status, t.id)
                        else:
                            msg = last_summary or last_status
                            self.tasks.note(msg, t.id)
                            self.stopped.add(t.id)
                            await self.emit("error", code=last_status, message=msg)
                        record_experience_async(
                            task=t.title,
                            status=last_status,
                            lesson=outcome,
                            turns=len(planned_steps),
                            commands=total_cmds,
                            duration_s=dur_h,
                            worked=worked,
                            failed=failed,
                            source="mcp-hybrid-split",
                        )
                        self.tasks.done(t.id)
                        self.current = None
                        await self.publish_tasks()
                        await self.label("Listening")
                        return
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
    p.add_argument("--provider", default="")
    p.add_argument("--config", default=str(FREEFALL_TOML_PATH) if FREEFALL_TOML_PATH.is_file() else "")
    p.add_argument("--runs-dir", default=str(RUNS_DIR))
    p.add_argument(
        "--print-mcp-config",
        action="store_true",
        help="Print ready-to-paste MCP client JSON snippets (never prints real tokens) and exit.",
    )
    args = p.parse_args(argv)

    if args.print_mcp_config:
        import json
        import socket

        host = socket.gethostname()
        snippet = {
            "stdio_local": {
                "mcpServers": {
                    "freefall": {
                        "command": sys.executable,
                        "args": ["-m", "freefall.mcp", "--brain", f"ws://{args.host}:{args.port}/v1/session"],
                    }
                }
            },
            "http_tailscale": {
                "mcpServers": {
                    "freefall": {
                        "url": f"https://{host}:8766/mcp",
                        "headers": {"Authorization": "Bearer <YOUR_MCP_TOKEN>"},
                    }
                }
            },
        }
        print(json.dumps(snippet, indent=2))
        return 0

    cfg = load_config(Path(args.config)) if args.config else Config()
    saved_provider = (getattr(load_settings(), "provider", "") or "").strip()
    cfg.provider = args.provider or saved_provider or cfg.provider or "gemini:gemini-4-hydrogen"
    cfg.max_turns = max(16, int(cfg.max_turns))
    cfg.max_tokens = max(2048, int(cfg.max_tokens))
    from .opencode_model import is_noca_provider

    is_local_ollama = is_noca_provider(cfg.provider)
    cfg.max_edge = min(896 if is_local_ollama else 1024, int(cfg.max_edge or 1024))
    cfg.jpeg_quality = min(65 if is_local_ollama else 68, int(cfg.jpeg_quality or 68))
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
