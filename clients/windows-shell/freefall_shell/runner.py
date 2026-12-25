"""Subprocess wrapper around freefall.cli run with live JSONL tailing and verification loop."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from .settings import AppSettings, FREEFALL_PYTHON, RUNS_DIR, apply_ollama_env, get_gemini_api_key, write_freefall_toml
from .verifier import capture_display_jpeg, decompose_task, verify_completion
from .win_open import foreground_display

_CMD_RE = re.compile(r"^\[\s*[\d.]+\]\s+cmd\s+(\d+)\.(\d+)\s+(.+)$")
_TURN_RE = re.compile(r"^\[\s*[\d.]+\]\s+turn\s+(\d+):")
_POSTED_XY_RE = re.compile(r"mouse_(?:move|down|up)\(([-\d.]+),([-\d.]+)\)")
_RESULT_RE = re.compile(r"^\[\s*[\d.]+\]\s+result:\s*(.+)$")


def _continuation_guidance(missing: list[str], task: str) -> str:
    joined = " ".join(missing).lower() + " " + task.lower()
    tips: list[str] = []
    if "docs" in joined or "gemini" in joined or "image" in joined or "picture" in joined:
        tips.append(
            "In Google Docs: to generate and insert an image via Gemini, click the 'Insert' menu at the top toolbar, "
            "hover 'Image', and click 'Generate an image' (or click the Gemini 'Help me create an image' / sparkle button). "
            "Type a clear prompt for the image, click Create/Generate, wait 8-15 seconds for the image previews to finish loading, "
            "then click the generated image or 'Insert' button to place it into the document."
        )
    if "heading" in joined:
        tips.append(
            "Use Google Docs heading shortcuts (Ctrl+Alt+1 for Heading 1, Ctrl+Alt+2 for Heading 2, Ctrl+Alt+0 for normal text) "
            "or the Styles dropdown on the toolbar."
        )
    return " ".join(tips)


class FreefallRunner(QObject):
    """Runs freefall.cli in a background thread, streams JSONL/stdout, and verifies completion."""

    state_changed = Signal(str)  # idle | listening | thinking | acting
    checklist_updated = Signal(list)  # list[dict(step, done, note)]
    command_executed = Signal(dict)  # {turn, cmd, x, y, label, timing_ms}
    log_entry = Signal(str, str)  # kind, text
    screenshot_updated = Signal(bytes)
    finished = Signal(bool, str, list)  # complete, summary, missing

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._proc: subprocess.Popen[str] | None = None
        self._cancel = False
        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.owned_paths: set[str] = set()
        self._pause_file = RUNS_DIR / ".pause"
        self._paused = False

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_paused(self) -> bool:
        return self._paused

    def _clear_pause_file(self) -> None:
        self._paused = False
        try:
            if self._pause_file.exists():
                self._pause_file.unlink()
        except OSError:
            pass

    def pause(self) -> None:
        if not self._running or self._paused:
            return
        self._paused = True
        try:
            RUNS_DIR.mkdir(parents=True, exist_ok=True)
            self._pause_file.write_text("1", encoding="utf-8")
        except OSError:
            pass
        self.state_changed.emit("paused")
        self.log_entry.emit("meta", "Paused task (click ▶ to resume or ⏹ to stop).")

    def resume(self) -> None:
        if not self._running or not self._paused:
            return
        self._clear_pause_file()
        self.state_changed.emit("thinking")
        self.log_entry.emit("meta", "Resumed task.")

    def start_task(self, task: str, settings: AppSettings) -> None:
        if self._running:
            self.log_entry.emit("warn", "A task is already running. Press Esc twice to stop it.")
            return
        clean = task.strip()
        if not clean:
            return
        self._cancel = False
        self._running = True
        self._clear_pause_file()
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(clean, settings),
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Kill switch: kill subprocess tree and abort continuation loop immediately."""
        self._cancel = True
        self._running = False
        self._clear_pause_file()
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            from .platform_utils import kill_process_tree

            kill_process_tree(proc)
        self.log_entry.emit("warn", "Kill switch triggered: stopped Freefall.")

    def _run_loop(self, task: str, settings: AppSettings) -> None:
        if getattr(settings, "hybrid_mode", True):
            self._run_hybrid_loop(task, settings)
            return
        self._run_legacy_loop(task, settings)

    def _run_hybrid_loop(self, task: str, settings: AppSettings) -> None:
        try:
            from .opencode_model import is_noca_provider

            if is_noca_provider(settings.provider):
                import asyncio
                from .noca_engine import LocalComputerAdapter, NocaOrchestrator

                self.state_changed.emit("thinking")
                self.log_entry.emit("task", task)
                orch_noca = NocaOrchestrator(
                    provider=settings.provider,
                    ollama_base_url=getattr(settings, "ollama_base_url", None),
                    computer=LocalComputerAdapter(
                        display=settings.display,
                        max_edge=settings.max_edge,
                        jpeg_quality=settings.jpeg_quality,
                        live=(settings.default_mode != "dry-run"),
                    ),
                    runs_dir=RUNS_DIR,
                )
                noca_res = asyncio.run(
                    orch_noca.run(
                        task,
                        cancel_fn=lambda: self._cancel,
                        on_log=lambda k, m: self.log_entry.emit(k, m),
                        on_checklist=lambda items: self.checklist_updated.emit(items),
                        on_state=lambda st: self.state_changed.emit(st),
                        on_screenshot=lambda jpg: self.screenshot_updated.emit(jpg),
                    )
                )
                ok = noca_res.status == "succeeded"
                self.state_changed.emit("idle")
                self.finished.emit(ok, noca_res.summary, [] if ok else [noca_res.summary])
                return

            from .noca_hybrid import NocaHybridOrchestrator, StepEvidence, StepSpec

            self.state_changed.emit("thinking")
            self.log_entry.emit("task", task)
            toml_path = write_freefall_toml(settings)
            orch = NocaHybridOrchestrator(runs_dir=RUNS_DIR)

            def _run_computer_step(step: StepSpec, ledger_text: str) -> StepEvidence:
                instr = str(step.args.get("instruction") or step.title)
                step_prompt = (f"{ledger_text}\n\n" if ledger_text else "") + (
                    f"Current step: {instr}\n"
                    "Complete this step and call `done` once it is visibly complete on screen."
                )
                last_line = self._execute_single_cli(step_prompt, toml_path, settings)
                if self._cancel:
                    return StepEvidence(step.id, "computer", False, "Stopped by user.", {})
                if last_line.startswith(("stopped", "stuck")):
                    return StepEvidence(step.id, "computer", False, last_line, {})
                try:
                    shot_disp = settings.display
                    shot_bytes = capture_display_jpeg(shot_disp)
                    self.screenshot_updated.emit(shot_bytes)
                except Exception:
                    shot_bytes = b""
                if shot_bytes:
                    chk = verify_completion(instr, [step.title], shot_bytes, provider=settings.provider)
                    if chk.get("complete"):
                        return StepEvidence(step.id, "computer", True, last_line or "Verified complete.", chk)
                    if not last_line.startswith("done"):
                        missing = chk.get("missing") or []
                        return StepEvidence(
                            step.id,
                            "computer",
                            False,
                            last_line or ("Incomplete: " + "; ".join(missing)),
                            chk,
                        )
                return StepEvidence(
                    step.id,
                    "computer",
                    last_line.startswith("done"),
                    last_line or "Computer step did not finish.",
                    {},
                )

            res = orch.run(
                task,
                provider=settings.provider,
                ollama_base_url=getattr(settings, "ollama_base_url", None),
                computer_step_fn=_run_computer_step,
                cancel_fn=lambda: self._cancel,
                on_log=lambda k, m: self.log_entry.emit(k, m),
                on_checklist=lambda items: self.checklist_updated.emit(items),
                on_state=lambda st: self.state_changed.emit(st),
            )
            ok = res.status == "succeeded"
            self.state_changed.emit("idle")
            self.finished.emit(ok, res.summary, [] if ok else [res.summary])
        except Exception as exc:
            self.log_entry.emit("error", f"Hybrid runner error: {exc}")
            self.state_changed.emit("idle")
            self.finished.emit(False, f"Error: {exc}", [str(exc)])
        finally:
            self._clear_pause_file()
            self._running = False

    def _run_legacy_loop(self, task: str, settings: AppSettings) -> None:
        try:
            self.state_changed.emit("thinking")
            self.log_entry.emit("task", task)

            checklist_box: dict[str, list[str]] = {"steps": [task.strip()]}
            decomp_done = threading.Event()

            def _bg_decompose() -> None:
                try:
                    steps = decompose_task(task, provider=settings.provider)
                    checklist_box["steps"] = steps
                    self.checklist_updated.emit([{"step": s, "done": False, "note": ""} for s in steps])
                    self.log_entry.emit("plan", "Checklist: " + " | ".join(steps))
                finally:
                    decomp_done.set()

            threading.Thread(target=_bg_decompose, daemon=True).start()

            toml_path = write_freefall_toml(settings)
            current_prompt = (
                f"{task}\n\n"
                "Complete every part of the request and only call `done` once every part is visibly complete on screen."
            )

            max_attempts = 3
            last_result_line = ""
            final_check: dict[str, Any] = {"complete": False, "items": [], "missing": checklist_box["steps"]}

            for attempt in range(1, max_attempts + 1):
                if self._cancel:
                    break
                if attempt > 1:
                    self.log_entry.emit("plan", f"Continuation pass {attempt}/{max_attempts}...")
                self.state_changed.emit("thinking")
                last_result_line = self._execute_single_cli(current_prompt, toml_path, settings)
                if self._cancel:
                    break

                decomp_done.wait(timeout=5.0)
                checklist = checklist_box["steps"]

                if len(checklist) <= 1 and last_result_line.startswith("done"):
                    summary = last_result_line or "Completed."
                    self.checklist_updated.emit([{"step": s, "done": True, "note": "done"} for s in checklist])
                    self.log_entry.emit("done", f"Completed: {summary}")
                    self.state_changed.emit("idle")
                    self.finished.emit(True, summary, [])
                    return

                time.sleep(0.3)
                shot_disp = settings.display
                try:
                    _, _, fg_d = foreground_display()
                    if fg_d is not None:
                        from freefall.capture.displays import list_displays

                        for idx_d, d_obj in enumerate(list_displays(), 1):
                            if d_obj.display_id == fg_d.display_id:
                                shot_disp = idx_d
                                break
                except Exception:
                    pass
                try:
                    shot_bytes = capture_display_jpeg(shot_disp)
                    self.screenshot_updated.emit(shot_bytes)
                except Exception as exc:
                    self.log_entry.emit("warn", f"Screenshot capture failed: {exc}")
                    shot_bytes = b""

                if not shot_bytes:
                    break

                self.state_changed.emit("thinking")
                self.log_entry.emit("plan", "Verifying screen state against checklist...")
                final_check = verify_completion(task, checklist, shot_bytes, provider=settings.provider)
                self.checklist_updated.emit(final_check.get("items", []))

                if final_check.get("complete"):
                    summary = last_result_line or "All checklist steps verified on screen."
                    self.log_entry.emit("done", f"Verified complete: {summary}")
                    self.state_changed.emit("idle")
                    self.finished.emit(True, summary, [])
                    return

                if last_result_line.startswith(("stopped", "stuck")):
                    clean_msg = last_result_line or "Stopped before completion."
                    self.log_entry.emit("warn", f"Halted (no auto-retry): {clean_msg}")
                    self.state_changed.emit("idle")
                    self.finished.emit(False, clean_msg, final_check.get("missing") or [])
                    return

                missing = final_check.get("missing") or []
                self.log_entry.emit("warn", "Incomplete steps: " + "; ".join(missing))
                if attempt >= max_attempts:
                    break

                next_instr = final_check.get("next_instruction") or (
                    "Complete these remaining steps: " + "; ".join(missing)
                )
                extra = _continuation_guidance(missing, task)
                current_prompt = (
                    f"Original goal: {task}\n"
                    f"These steps are STILL MISSING on screen: {'; '.join(missing)}.\n"
                    f"Next steps to perform right now from the current screen: {next_instr}\n"
                    + (f"Guidance: {extra}\n" if extra else "")
                    + "Do not redo steps that are already finished unless needed. Complete the missing steps."
                )

            if self._cancel:
                self.state_changed.emit("idle")
                self.finished.emit(False, "Stopped by user (Esc twice).", [])
                return

            missing = final_check.get("missing") or ["Task could not be verified complete."]
            summary = "Stopped with incomplete steps: " + "; ".join(missing)
            self.log_entry.emit("warn", summary)
            self.state_changed.emit("idle")
            self.finished.emit(False, summary, missing)
        except Exception as exc:
            self.log_entry.emit("error", f"Runner error: {exc}")
            self.state_changed.emit("idle")
            self.finished.emit(False, f"Error: {exc}", [str(exc)])
        finally:
            self._clear_pause_file()
            self._running = False

    def _execute_single_cli(self, prompt: str, toml_path: Path, settings: AppSettings) -> str:
        env = os.environ.copy()
        api_key = get_gemini_api_key()
        if api_key:
            env["GEMINI_API_KEY"] = api_key
        apply_ollama_env(getattr(settings, "ollama_base_url", None), env)
        env["PYTHONUNBUFFERED"] = "1"

        pkg = Path(__file__).resolve().parent.name
        cmd = [
            sys.executable,
            "-B",
            "-m",
            f"{pkg}.cli_run",
            "--config",
            str(toml_path),
            "--provider",
            settings.provider,
            "--display",
            str(settings.display),
            "--max-turns",
            str(settings.max_turns),
            "--max-tokens",
            str(settings.max_tokens),
            "--max-edge",
            str(settings.max_edge),
            "--jpeg-quality",
            str(settings.jpeg_quality),
            "--app-response-timeout",
            str(settings.app_response_timeout_s),
            "--runs-dir",
            str(RUNS_DIR),
            "--pause-file",
            str(self._pause_file),
            "--text",
            prompt,
        ]
        if settings.default_mode == "dry-run":
            cmd.append("--dry-run")
            cmd.append("--no-tap")
        else:
            cmd.extend(["--live", "--yes-live"])
        if getattr(settings, "stt_language", ""):
            cmd.extend(["--stt-language", settings.stt_language])
        if not settings.confirm_destructive:
            cmd.append("--no-confirm")

        before_files = {p.name for p in RUNS_DIR.glob("*.jsonl")} if RUNS_DIR.exists() else set()
        stop_tail = threading.Event()
        tail_thread = threading.Thread(
            target=self._tail_jsonl,
            args=(before_files, stop_tail),
            daemon=True,
        )
        tail_thread.start()

        shot_stop = threading.Event()
        shot_thread = threading.Thread(
            target=self._periodic_shots,
            args=(settings.display, shot_stop),
            daemon=True,
        )
        shot_thread.start()

        last_result = ""
        last_cmd_text = ""
        last_turn = 0

        try:
            from .platform_utils import subprocess_creation_flags

            popen_kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = subprocess_creation_flags()
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                cwd=str(Path(__file__).resolve().parent.parent),
                **popen_kwargs,
            )
            with self._lock:
                self._proc = proc

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if self._cancel:
                    break
                line = raw_line.rstrip("\r\n")
                if not line:
                    continue

                if m_turn := _TURN_RE.match(line):
                    last_turn = int(m_turn.group(1))
                    self.state_changed.emit("thinking")
                    self.log_entry.emit("turn", f"Turn {last_turn} planning...")
                elif m_cmd := _CMD_RE.match(line):
                    last_turn = int(m_cmd.group(1))
                    last_cmd_text = m_cmd.group(3).strip()
                    self.state_changed.emit("acting")
                    self.log_entry.emit("cmd", f"{last_turn}.{m_cmd.group(2)}  {last_cmd_text}")
                    if not last_cmd_text.startswith(("click", "move", "double", "drag", "scroll")):
                        self.command_executed.emit(
                            {"turn": last_turn, "cmd": last_cmd_text, "x": None, "y": None, "label": last_cmd_text[:48]}
                        )
                elif "posted:" in line:
                    m_xy = _POSTED_XY_RE.search(line)
                    if m_xy:
                        gx, gy = float(m_xy.group(1)), float(m_xy.group(2))
                        self.command_executed.emit(
                            {
                                "turn": last_turn,
                                "cmd": last_cmd_text,
                                "x": gx,
                                "y": gy,
                                "label": last_cmd_text[:48] or "click",
                            }
                        )
                elif m_res := _RESULT_RE.match(line):
                    last_result = m_res.group(1).strip()
                    self.log_entry.emit("result", last_result)
                elif "error" in line.lower() or "refusing" in line.lower():
                    self.log_entry.emit("warn", line)

            proc.wait(timeout=5)
        finally:
            stop_tail.set()
            shot_stop.set()
            tail_thread.join(timeout=1.5)
            shot_thread.join(timeout=1.0)
            with self._lock:
                self._proc = None

        return last_result

    def _periodic_shots(self, display: int, stop_ev: threading.Event) -> None:
        while not stop_ev.is_set() and not self._cancel:
            try:
                jpeg = capture_display_jpeg(display, max_width=960, quality=72)
                self.screenshot_updated.emit(jpeg)
            except Exception:
                pass
            stop_ev.wait(1.5)

    def _tail_jsonl(self, before_files: set[str], stop_ev: threading.Event) -> None:
        target: Path | None = None
        while not stop_ev.is_set() and target is None:
            if RUNS_DIR.exists():
                candidates = [p for p in RUNS_DIR.glob("*.jsonl") if p.name not in before_files]
                if candidates:
                    target = max(candidates, key=lambda p: p.stat().st_mtime)
                    break
            stop_ev.wait(0.15)
        if target is None:
            return

        self.owned_paths.add(str(target))
        self.log_entry.emit("meta", f"Tailing {target.name}")
        pos = 0
        while True:
            try:
                with target.open("r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(pos)
                    while line := fh.readline():
                        pos = fh.tell()
                        self._handle_jsonl_line(line)
            except Exception:
                pass
            if stop_ev.is_set():
                break
            stop_ev.wait(0.15)

    def _handle_jsonl_line(self, raw: str) -> None:
        try:
            obj = json.loads(raw)
        except Exception:
            return
        typ = obj.get("type")
        if typ == "turn_done":
            turn = obj.get("turn")
            cmds = obj.get("commands")
            ttft = obj.get("ttft_ms")
            ttft_s = f" ({ttft:.0f}ms)" if isinstance(ttft, (int, float)) else ""
            if cmds == 0:
                self.log_entry.emit("warn", f"Turn {turn} emitted 0 commands{ttft_s}")
            else:
                self.log_entry.emit("meta", f"Turn {turn}: {cmds} cmd(s){ttft_s}")
        elif typ == "timing":
            clocks = obj.get("clocks") or {}
            tot = clocks.get("total")
            cmd_str = obj.get("command", "")
            if isinstance(tot, (int, float)) and cmd_str:
                self.log_entry.emit("timing", f"  {cmd_str} [{tot:.0f} ms]")
        elif typ == "budget_init":
            self.log_entry.emit("meta", f"Dynamic budget: {obj.get('budget')} turns ({obj.get('complexity')})")
        elif typ == "budget_extend":
            self.log_entry.emit("meta", f"Budget extended -> {obj.get('new_budget')} turns")
        elif typ == "duplicate_click_blocked":
            self.log_entry.emit("warn", f"Blocked duplicate click ({obj.get('x')},{obj.get('y')}) on unchanged frame")
        elif typ == "run_done":
            status = obj.get("status", "")
            turns = obj.get("turns", 0)
            cmds = obj.get("commands", 0)
            self.log_entry.emit("meta", f"Run ended: {status} ({turns} turns, {cmds} cmds)")
