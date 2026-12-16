"""Universal tailer for external Freefall runs (CLI, run-live.ps1, scheduled tasks, MCP)."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, Signal

from .settings import RUNS_DIR
from .verifier import capture_display_jpeg


class RunsWatcher(QObject):
    """Watches runs/*.jsonl for externally initiated Freefall runs and surfaces them in the GUI."""

    log_entry = Signal(str, str)  # kind, msg
    transcript_updated = Signal(str)
    state_changed = Signal(str)  # thinking | acting | idle
    screenshot_updated = Signal(bytes)
    external_run_done = Signal(str, str)  # status, summary

    def __init__(
        self,
        runs_dir: Path = RUNS_DIR,
        ignore_paths_fn: Callable[[], set[str]] | None = None,
        display_fn: Callable[[], int] | None = None,
        is_busy_fn: Callable[[], bool] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._runs_dir = runs_dir
        self._ignore_fn = ignore_paths_fn or set
        self._display_fn = display_fn or (lambda: 1)
        self._is_busy_fn = is_busy_fn or (lambda: False)
        self._stop = threading.Event()
        self._offsets: dict[Path, int] = {}
        self._active_file: Path | None = None
        self._active_last_t = 0.0
        self._last_shot_t = 0.0
        self._thread = threading.Thread(target=self._loop, name="FreefallRunsWatcher", daemon=True)

    def start(self) -> "RunsWatcher":
        # Seed existing files at EOF so old runs don't replay on startup
        if self._runs_dir.is_dir():
            for p in self._runs_dir.glob("*.jsonl"):
                try:
                    self._offsets[p] = p.stat().st_size
                except OSError:
                    pass
        if not self._thread.is_alive():
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def poll_once(self) -> None:
        """Scan runs_dir once and emit new events (callable directly in unit tests)."""
        if not self._runs_dir.is_dir():
            return
        ignored = self._ignore_fn()
        now = time.monotonic()

        for p in sorted(self._runs_dir.glob("*.jsonl"), key=lambda x: x.stat().st_mtime):
            name = p.name
            # Skip live-session logs written internally by LiveSessionEngine
            if name.startswith("live-") or str(p) in ignored:
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            prev_pos = self._offsets.get(p)
            if prev_pos is None:
                # Newly created file (or unseen recent file): read from byte 0
                prev_pos = 0
                self._offsets[p] = 0
                if (time.time() - p.stat().st_mtime) <= 30.0:
                    self.log_entry.emit("meta", f"External run detected: {name}")
                    self._active_file = p
                    self._active_last_t = now
            if size <= prev_pos:
                continue
            try:
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(prev_pos)
                    while line := fh.readline():
                        self._offsets[p] = fh.tell()
                        self._handle_line(p, line, now)
            except OSError:
                pass

        # Refresh Screen Preview while an external CLI/scheduled task is actively running
        if self._active_file is not None:
            if (now - self._active_last_t) > 20.0:
                self._active_file = None
                if not self._is_busy_fn():
                    self.state_changed.emit("idle")
            elif (now - self._last_shot_t) >= 1.2 and not self._is_busy_fn():
                self._last_shot_t = now
                try:
                    jpeg = capture_display_jpeg(self._display_fn(), max_width=960, quality=68)
                    self.screenshot_updated.emit(jpeg)
                except Exception:
                    pass

    def _handle_line(self, p: Path, raw: str, now: float) -> None:
        try:
            obj = json.loads(raw)
        except Exception:
            return
        self._active_file = p
        self._active_last_t = now
        typ = obj.get("type")

        if typ == "session":
            task = str(obj.get("task") or "").strip()
            prov = obj.get("provider") or ""
            if task:
                self.transcript_updated.emit(task)
                self.log_entry.emit("task", f'External ({prov}): "{task[:120]}"')
            self.state_changed.emit("thinking")
        elif typ == "task_start":
            self.log_entry.emit("meta", f"Task #{obj.get('task_id')} ({obj.get('mode', 'drive')})")
            self.state_changed.emit("thinking")
        elif typ == "budget_init":
            self.log_entry.emit("meta", f"Dynamic budget: {obj.get('budget')} turns ({obj.get('complexity')})")
        elif typ == "budget_extend":
            self.log_entry.emit("meta", f"Budget extended -> {obj.get('new_budget')} turns")
        elif typ == "turn":
            self.state_changed.emit("thinking")
            self.log_entry.emit("turn", f"Turn {obj.get('turn')} planning…")
        elif typ == "turn_done":
            turn = obj.get("turn")
            cmds = obj.get("commands")
            ttft = obj.get("ttft_ms")
            ttft_s = f" ({ttft:.0f}ms)" if isinstance(ttft, (int, float)) else ""
            text = str(obj.get("text") or "").strip()
            if text:
                for ln in text.splitlines():
                    if ln.strip():
                        self.log_entry.emit("cmd", f"{turn}. {ln.strip()}")
            if cmds == 0:
                self.log_entry.emit("warn", f"Turn {turn}: 0 commands{ttft_s}")
            else:
                self.log_entry.emit("meta", f"Turn {turn}: {cmds} cmd(s){ttft_s}")
                self.state_changed.emit("acting")
        elif typ == "rejected":
            self.log_entry.emit("warn", f"Rejected {obj.get('raw')!r}: {obj.get('reason')}")
        elif typ == "duplicate_click_blocked":
            self.log_entry.emit("warn", f"Blocked duplicate click at ({obj.get('x')},{obj.get('y')}) — screen unchanged")
        elif typ == "empty_retry":
            self.log_entry.emit("meta", f"Retrying turn {obj.get('turn')} (empty/malformed reply)")
        elif typ == "timing":
            clocks = obj.get("clocks") or {}
            tot = clocks.get("total")
            cmd_str = obj.get("command", "")
            if isinstance(tot, (int, float)) and cmd_str:
                self.log_entry.emit("timing", f"  {cmd_str} [{tot:.0f} ms]")
        elif typ == "run_done":
            status = str(obj.get("status") or "")
            summary = str(obj.get("summary") or "").strip()
            turns = obj.get("turns", 0)
            cmds = obj.get("commands", 0)
            self.log_entry.emit("done" if status == "done" else "warn", f"External run {status} ({turns}t, {cmds}c): {summary}")
            if summary:
                self.transcript_updated.emit(summary)
            self._active_file = None
            if not self._is_busy_fn():
                self.state_changed.emit("idle")
            self.external_run_done.emit(status, summary)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(0.25)
