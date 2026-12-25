"""Freefall Windows GUI Shell entrypoint (Freefall Live Mode + Planner)."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from .brain_client import BrainClientBridge
from .demo_learner import DemoRecorder, is_demo_request, is_demo_stop, summarize_and_save_demo
from .hotkeys import HotkeyManager
from .live_engine import LiveSessionEngine
from .local_chat import LocalGemmaChat
from .local_stt import LocalWhisperListener
from .local_tts import LocalTTS
from .memory import (
    AGENT_DIR,
    compact_memory,
    ensure_agent_harness,
    get_memory_stats,
    remember_fact,
)
from .overlay import ScreenOverlayManager
from .platform_utils import check_macos_input_permission
from .run_watcher import RunsWatcher
from .runner import FreefallRunner
from .sensenova_client import get_sensenova_client
from .settings import RUNS_DIR, apply_ollama_env, get_gemini_api_key, load_settings, save_settings, sync_start_on_login
from .ui import (
    ActionPromptCard,
    CaptionToast,
    FreefallPanel,
    ScreenCalloutCard,
    SettingsDialog,
    StatusPill,
    TrayController,
    _activate_macos_app,
)
from .updater import UpdateInfo, UpdaterWorker
from .voice import VoiceController


class ControlBridge(QObject):
    """Optional loopback JSON-line bridge for automated verification."""

    command_received = Signal(dict)

    def __init__(self, port: int, status_fn=None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._port = port
        self._status_fn = status_fn
        self._stop = False
        self._sock: socket.socket | None = None
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", self._port))
            srv.listen(4)
            srv.settimeout(0.5)
            self._sock = srv
            while not self._stop:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                with conn:
                    raw = conn.recv(4096).decode("utf-8", "replace").strip()
                    if raw:
                        try:
                            obj = json.loads(raw)
                            if obj.get("cmd") == "status" and self._status_fn is not None:
                                reply = {"ok": True, **self._status_fn()}
                                conn.sendall(json.dumps(reply).encode("utf-8") + b"\n")
                            else:
                                self.command_received.emit(obj)
                                conn.sendall(b'{"ok":true}\n')
                        except Exception as exc:
                            conn.sendall(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8") + b"\n")
        except Exception:
            pass

    def close(self) -> None:
        self._stop = True
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass


class FreefallShell(QObject):
    _memory_compacted = Signal(dict)
    _demo_learned = Signal(dict)
    _demo_event_seen = Signal(dict)

    def __init__(self, app: QApplication, control_port: int | None = None, minimized: bool = False) -> None:
        super().__init__()
        self.app = app
        self.settings = load_settings()
        save_settings(self.settings)
        get_gemini_api_key()
        ensure_agent_harness(refresh_env=True)

        self.pill = StatusPill()
        self.panel = FreefallPanel()
        self.prompt_card = ActionPromptCard()
        self.callout = ScreenCalloutCard()
        self.caption = CaptionToast()
        self.overlay = ScreenOverlayManager()
        self.live = LiveSessionEngine()
        self.local_stt = LocalWhisperListener()
        self.local_tts = LocalTTS(
            voice=getattr(self.settings, "local_tts_voice", "af_heart"),
            output_device=self.settings.output_device,
        )
        self.local_chat = LocalGemmaChat()
        self.voice = VoiceController(live_model=self.settings.live_model)
        self.runner = FreefallRunner()
        self.hotkeys = HotkeyManager(self.settings.hotkey)
        self.tray = TrayController(self)
        self.runs_watcher = RunsWatcher(
            RUNS_DIR,
            ignore_paths_fn=lambda: set(self.runner.owned_paths),
            display_fn=lambda: int(self.settings.display),
            is_busy_fn=lambda: self.live.is_live or self.runner.is_running,
        )
        self.brain_bridge = BrainClientBridge(self.settings)

        self._task_queue: list[str] = []
        self._killed = False
        self._pending_confirm_id: str | None = None
        self._settings_dlg: SettingsDialog | None = None
        self._demo_recorder: DemoRecorder | None = None
        self._status_snapshot = {
            "state": "idle",
            "live_on": False,
            "listening": False,
            "running": False,
            "transcript": "",
            "agent_text": "",
            "commands_count": 0,
            "draw_count": 0,
            "watch_events": 0,
            "last_cmd": "",
            "last_ask": "",
            "last_watch": "",
            "last_callout": "",
            "uia_hits": 0,
            "vision_hits": 0,
            "instant_hits": 0,
            "last_resolve_via": "",
            "last_resolve_ms": 0.0,
            "session_tokens": 0,
            "session_cost": 0.0,
            "live_log_path": "",
            "complete": None,
            "summary": "",
            "missing": [],
        }

        self._apply_settings()
        self.panel.apply_section_prefs(self.settings)
        self._position_windows()
        self._wire_signals()

        if getattr(self.settings, "voice_backend", "gemini-live") == "local-whisper":
            self.local_stt.preload_async(getattr(self.settings, "stt_model", "large-v3-turbo"))
            if getattr(self.settings, "local_chat_enabled", True) and self.settings.voice_enabled:
                self.local_tts.preload_async()

        mem_st = get_memory_stats()
        total_tok = mem_st["soul"]["tokens_est"] + mem_st["environment"]["tokens_est"] + mem_st["memory"]["tokens_est"]
        self.panel.append_log(
            "meta",
            f"Agent memory ready (~{total_tok} tok across soul/env/memory, {mem_st['active_episodes']} episodes) · {mem_st['monitors_summary']}",
        )

        self.hotkeys.start()
        self.runs_watcher.start()
        self.brain_bridge.start()
        self._updater = UpdaterWorker(self)
        self._updater.check_done.connect(self._on_startup_update_check)
        if getattr(self.settings, "auto_check_updates", True):
            QTimer.singleShot(3000, lambda: self._updater.check_async(getattr(self.settings, "update_repo", "williamcboehmjr/freefall")))
        if sys.platform == "darwin" and not check_macos_input_permission(prompt=True):
            self.panel.append_log(
                "warn",
                "macOS Accessibility permission missing: remove & re-add Freefall.app in System Settings > Privacy & Security > Accessibility so clicks & keys work.",
            )
        if not minimized:
            self.panel.fade_show()

        self._bridge = (
            ControlBridge(
                control_port,
                status_fn=lambda: {
                    **self._status_snapshot,
                    **self.live.audio_gate_stats(),
                    "callout_visible": self.callout.isVisible(),
                    "callout_pos": [self.callout.x(), self.callout.y()] if self.callout.isVisible() else None,
                    "live_log_path": self.live._last_log_path or self._status_snapshot["live_log_path"],
                },
                parent=self,
            )
            if control_port
            else None
        )
        if sys.platform == "darwin":
            self._reactivate_filter = _ReactivateFilter(self)
            app.installEventFilter(self._reactivate_filter)

        if self._bridge is not None:
            self._bridge.command_received.connect(self._on_control_cmd)

    def _position_windows(self) -> None:
        screens = QGuiApplication.screens()
        primary = QGuiApplication.primaryScreen() or (screens[0] if screens else None)
        if primary is None:
            return
        geo = primary.availableGeometry()
        panel_x = geo.x() + geo.width() - self.panel.width() - 16
        panel_y = geo.y() + 12
        self.panel.move(panel_x, panel_y)
        self.pill.move(panel_x, panel_y)

    def _apply_settings(self) -> None:
        s = self.settings
        self.overlay.apply_settings(s)
        self.voice.voice_enabled = s.voice_enabled
        self.voice.live_model = s.live_model
        self.local_tts.enabled = bool(s.voice_enabled)
        self.local_tts.set_voice(getattr(s, "local_tts_voice", "af_heart"))
        self.local_tts.set_output_device(s.output_device)
        self.live.set_voice_enabled(s.voice_enabled)
        self.live.set_audio_devices(s.input_device, s.output_device)
        self.live.set_guardrails(s.live_idle_timeout_min, s.mic_silence_gate)

        self.pill.set_accent(s.accent_color)
        self.panel.set_accent(s.accent_color)
        self.prompt_card.set_accent(s.accent_color)
        self.callout.set_accent(s.accent_color)
        self.caption.set_accent(s.accent_color)
        self.tray.set_accent(s.accent_color)

        self.pill.set_hotkey_hint(s.hotkey)
        apply_ollama_env(getattr(s, "ollama_base_url", None))
        self.panel.set_ollama_base_url(getattr(s, "ollama_base_url", ""))
        self.local_chat.set_base_url(getattr(s, "ollama_base_url", None))
        self.panel.set_model(s.provider)
        self.hotkeys.set_hotkey(s.hotkey)
        self.tray.act_mcp_drive.setChecked(bool(s.mcp_drive_consent))
        self.brain_bridge.update_settings(s)

    def _wire_signals(self) -> None:
        self.hotkeys.hotkey_pressed.connect(self._on_hotkey_pressed)
        self.hotkeys.hotkey_released.connect(self._on_hotkey_released)
        self.hotkeys.kill_switch_triggered.connect(self._on_kill_switch)
        self.hotkeys.registration_failed.connect(lambda m: self.panel.append_log("warn", m))

        self.pill.toggle_mic_clicked.connect(self._toggle_live)
        self.pill.toggle_panel_clicked.connect(self._toggle_panel)
        self.pill.pen_toggled.connect(self._on_pen_toggled)
        self.pill.hide_to_tray_clicked.connect(self._hide_all_to_tray)
        self.pill.stop_clicked.connect(self._on_kill_switch)

        self.overlay.user_draw_changed.connect(self._on_user_draw_changed)

        self.panel.task_submitted.connect(self._on_typed_task)
        self.panel.mic_toggled.connect(self._toggle_live)
        self.panel.pen_toggled.connect(self._on_pen_toggled)
        self.panel.pause_clicked.connect(self.runner.pause)
        self.panel.resume_clicked.connect(self.runner.resume)
        self.panel.stop_clicked.connect(self._on_kill_switch)
        self.panel.settings_clicked.connect(self._open_settings)
        self.panel.hide_to_tray_clicked.connect(self._hide_panel)
        self.panel.model_changed.connect(self._on_model_changed)
        self.panel.sections_changed.connect(self._on_sections_changed)

        self.tray.tray.activated.connect(self._on_tray_activated)
        self.tray.act_listen.triggered.connect(self._toggle_live)
        self.tray.act_show_hide.triggered.connect(self._toggle_visibility)
        self.tray.act_toggle_log.triggered.connect(self._toggle_live_log_section)
        self.tray.act_pen.triggered.connect(lambda: self._on_pen_toggled(not self.overlay.user_draw_mode))
        self.tray.act_clear_ink.triggered.connect(self.overlay.clear_drawings)
        self.tray.act_mcp_drive.triggered.connect(self._toggle_mcp_consent)
        self.tray.act_settings.triggered.connect(self._open_settings)
        self.tray.act_open_runs.triggered.connect(self._open_runs_folder)
        self.tray.act_open_memory.triggered.connect(self._open_memory_folder)
        self.tray.act_compact_memory.triggered.connect(self._compact_memory_bg)
        self.tray.act_stop.triggered.connect(self._on_kill_switch)
        self.tray.act_quit.triggered.connect(self.quit)
        self._memory_compacted.connect(self._on_memory_compacted)
        self._demo_learned.connect(self._on_demo_learned)
        self._demo_event_seen.connect(self._on_demo_event)

        # Always-on Freefall Live engine
        self.live.live_state_changed.connect(self._on_live_state)
        self.live.state_changed.connect(self._set_state)
        self.live.user_transcript.connect(self._on_live_user_tx)
        self.live.agent_transcript.connect(self._on_live_agent_tx)
        self.live.audio_level.connect(self.pill.set_audio_level)
        self.live.command_executed.connect(self._on_command_executed)
        self.live.draw_command.connect(self._on_draw_command)
        self.live.ask_prompt_requested.connect(self._on_ask_prompt)
        self.live.dismiss_prompt_requested.connect(self.prompt_card.hide)
        self.live.caption_message.connect(self._on_caption)
        self.live.watch_triggered.connect(self._on_watch_triggered)
        self.live.log_entry.connect(self.panel.append_log)
        self.live.resolve_telemetry.connect(self._on_resolve_telemetry)
        self.live.usage_updated.connect(self._on_usage_updated)
        self.live.screenshot_updated.connect(self.panel.set_screenshot)
        self.live.delegate_requested.connect(self._start_runner_task)
        self.live.stop_delegate_requested.connect(self.runner.stop)
        self.live.ui_control_requested.connect(self._on_ui_control)

        # Fast local Whisper STT listener + Kokoro TTS + Gemma 4 local voice chat
        self.local_stt.live_state_changed.connect(self._on_live_state)
        self.local_stt.state_changed.connect(self._set_state)
        self.local_stt.audio_level.connect(self.pill.set_audio_level)
        self.local_stt.speech_started.connect(self.local_tts.interrupt)
        self.local_stt.transcript_final.connect(self._on_local_voice_tx)
        self.local_stt.log_entry.connect(self.panel.append_log)
        self.local_tts.log_entry.connect(self.panel.append_log)
        self.local_chat.response_ready.connect(self._on_local_chat_reply)
        self.local_chat.error.connect(lambda msg: self.panel.append_log("warn", msg))

        self.prompt_card.answered.connect(self._on_prompt_answered)
        self.callout.replied.connect(self._on_callout_replied)
        self.callout.dismissed.connect(lambda: self.overlay.add_drawing({"verb": "erase", "id": "callout_arrow"}))

        # Turn-based planner runner (delegated multi-step tasks or Planner/Dry-run mode)
        self.runner.state_changed.connect(self._set_state)
        self.runner.checklist_updated.connect(self.panel.set_checklist)
        self.runner.command_executed.connect(self._on_command_executed)
        self.runner.log_entry.connect(self.panel.append_log)
        self.runner.screenshot_updated.connect(self.panel.set_screenshot)
        self.runner.finished.connect(self._on_task_finished)

        # External run watcher (CLI, run-live.ps1, scheduled tasks)
        self.runs_watcher.log_entry.connect(self.panel.append_log)
        self.runs_watcher.transcript_updated.connect(self.panel.set_transcript)
        self.runs_watcher.state_changed.connect(self._set_state)
        self.runs_watcher.screenshot_updated.connect(self.panel.set_screenshot)
        self.runs_watcher.external_run_done.connect(self._on_external_run_done)

        # Consented MCP Brain WebSocket bridge
        self.brain_bridge.log_entry.connect(self.panel.append_log)
        self.brain_bridge.state_changed.connect(self._set_state)
        self.brain_bridge.transcript_updated.connect(self.panel.set_transcript)
        self.brain_bridge.command_executed.connect(self._on_command_executed)
        self.brain_bridge.draw_command.connect(self._on_draw_command)
        self.brain_bridge.screenshot_updated.connect(self.panel.set_screenshot)
        self.brain_bridge.confirm_requested.connect(self._on_mcp_confirm)
        self.brain_bridge.callout_requested.connect(self._on_mcp_callout)

    def _set_state(self, state: str) -> None:
        self._status_snapshot["state"] = state
        self._status_snapshot["listening"] = self.live.is_live
        self._status_snapshot["running"] = self.runner.is_running
        self.pill.set_state(state)
        self.panel.set_state(state)
        self.tray.set_state(state)
        if state in ("thinking", "acting") and self.callout.isVisible():
            self.callout.dismiss_callout()

    def _on_live_state(self, on: bool, error: str) -> None:
        self._status_snapshot["live_on"] = on
        self._status_snapshot["listening"] = on
        self.pill.set_live(on)
        self.panel.set_live(on)
        self.hotkeys.set_listening_state(on, self.settings.push_to_talk)
        if error:
            self.panel.append_log("warn", error)
        if not on and not self.runner.is_running:
            self._set_state("idle")

    def _on_live_user_tx(self, text: str, final: bool) -> None:
        self._status_snapshot["transcript"] = text
        self.panel.set_transcript(text)
        if final:
            self.panel.append_log("task", f'You: "{text}"')

    def _on_local_voice_tx(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        self._status_snapshot["transcript"] = clean
        self.panel.set_transcript(clean)
        self.panel.append_log("task", f'You (voice): "{clean}"')
        if self.settings.instant_commands and self.settings.default_mode != "dry-run":
            handled, _ = self.live.try_instant(clean, self.settings)
            if handled:
                return
        if getattr(self.settings, "local_chat_enabled", True) and not self.runner.is_running:
            self._set_state("thinking")
            self.local_chat.chat_async(clean, model=self.settings.provider)
            return
        self._on_typed_task(clean)

    def _on_local_chat_reply(self, reply: str, action: str, ms: float) -> None:
        clean_reply = (reply or "").strip()
        clean_action = (action or "").strip()
        if clean_reply:
            self.panel.append_log("plan", f'[Gemma {ms:.0f} ms] "{clean_reply}"')
            self._show_screen_callout(clean_reply, kind="speech", sticky=not bool(self.settings.voice_enabled))
            if self.settings.voice_enabled:
                self.local_tts.speak(clean_reply)
        if clean_action:
            self._start_runner_task(clean_action)
        elif self.local_stt.is_listening:
            self._set_state("listening")
        else:
            self._set_state("idle")

    def _on_live_agent_tx(self, text: str, _final: bool) -> None:
        self._status_snapshot["agent_text"] = text

    def _on_command_executed(self, info: dict) -> None:
        self._status_snapshot["commands_count"] = int(self._status_snapshot["commands_count"]) + 1
        self._status_snapshot["last_cmd"] = str(info.get("label") or info.get("cmd") or "")
        self.overlay.show_command(info)

    def _on_draw_command(self, spec: dict) -> None:
        self._status_snapshot["draw_count"] = int(self._status_snapshot["draw_count"]) + 1
        self.overlay.add_drawing(spec)

    def _on_pen_toggled(self, enabled: bool) -> None:
        self.overlay.set_user_draw_mode(enabled)

    def _on_user_draw_changed(self, enabled: bool) -> None:
        self.pill.set_pen(enabled)
        self.panel.set_pen(enabled)
        self.panel.append_log("meta", "Pen mode ON (sketch on screen; right-click to exit)" if enabled else "Pen mode OFF")

    def _on_watch_triggered(self, reason: str) -> None:
        self._status_snapshot["watch_events"] = int(self._status_snapshot["watch_events"]) + 1
        self._status_snapshot["last_watch"] = reason

    def _on_resolve_telemetry(self, via: str, ms: float, label: str) -> None:
        self._status_snapshot["last_resolve_via"] = via
        self._status_snapshot["last_resolve_ms"] = round(float(ms), 1)
        if via == "uia":
            self._status_snapshot["uia_hits"] = int(self._status_snapshot["uia_hits"]) + 1
            self.panel.append_log("done", f"[UIA {ms:.0f} ms] {label}")
        elif via == "vision":
            self._status_snapshot["vision_hits"] = int(self._status_snapshot["vision_hits"]) + 1
            self.panel.append_log("meta", f"[Vision {ms:.0f} ms] {label}")
        elif via == "instant":
            self._status_snapshot["instant_hits"] = int(self._status_snapshot["instant_hits"]) + 1
            self.panel.append_log("done", f"[Instant {ms:.0f} ms] {label}")
        elif via == "open":
            self._status_snapshot["instant_hits"] = int(self._status_snapshot["instant_hits"]) + 1
            self.panel.append_log("done", f"[Open {ms:.0f} ms] {label}")

    def _on_usage_updated(self, usage: dict) -> None:
        self._status_snapshot["session_tokens"] = int(usage.get("total") or 0)
        self._status_snapshot["session_cost"] = round(float(usage.get("cost") or 0.0), 6)
        self.panel.set_token_usage(usage)

    def _on_ask_prompt(self, info: dict) -> None:
        self._pending_confirm_id = None
        q = str(info.get("question") or "").strip()
        opts = info.get("options") or ["Yes", "No"]
        self._status_snapshot["last_ask"] = q
        self.prompt_card.show_prompt(q, opts, info.get("x"), info.get("y"))

    def _on_mcp_confirm(self, confirm_id: str, summary: str) -> None:
        self._pending_confirm_id = confirm_id
        self.prompt_card.show_prompt(f"Approve MCP action?\n{summary}", ["Approve", "Deny"])

    def _toggle_mcp_consent(self, checked: bool) -> None:
        self.settings.mcp_drive_consent = bool(checked)
        save_settings(self.settings)
        self.brain_bridge.update_settings(self.settings)
        self.panel.append_log("meta", f"MCP Drive consent: {'ON' if checked else 'OFF (dry-run only)'}")

    def _on_prompt_answered(self, answer: str) -> None:
        if self._pending_confirm_id is not None:
            cid = self._pending_confirm_id
            self._pending_confirm_id = None
            approved = answer.strip().lower() in {"approve", "yes", "ok", "allow"}
            self.brain_bridge.reply_confirm(cid, approved)
            self.panel.append_log("meta", f"MCP action {'approved' if approved else 'denied'} by user")
            return
        self.panel.append_log("task", f'Answered: "{answer}"')
        self.overlay.add_drawing({"verb": "erase", "id": "ask_target"})
        if self.live.is_live:
            self.live.send_text(f"User answered your question: {answer}")
        else:
            self._on_typed_task(answer)

    def _show_screen_callout(
        self,
        text: str,
        *,
        kind: str = "answer",
        options: list[str] | None = None,
        sticky: bool | None = None,
        target_xy: tuple[float, float] | None = None,
    ) -> None:
        clean = (text or "").strip()
        if not clean or not getattr(self.settings, "screen_callouts_enabled", True):
            return
        self._status_snapshot["last_callout"] = clean
        self.overlay.add_drawing({"verb": "erase", "id": "callout_arrow"})
        px, py, ptr = self.callout.show_callout(
            clean,
            kind=kind,
            options=options,
            sticky=sticky,
            target_xy=target_xy,
            anchor_near_window=True,
            animate=True,
        )
        if ptr is not None and target_xy is not None:
            is_sticky = bool(sticky if sticky is not None else (kind in ("answer", "question") or clean.endswith("?")))
            edge_x = float(px + 6) if ptr[0] < px else float(px + self.callout.width() - 6)
            edge_y = float(py + 56)
            self.overlay.add_drawing(
                {
                    "id": "callout_arrow",
                    "verb": "arrow",
                    "keep": is_sticky,
                    "color": self.settings.accent_color,
                    "width": 3.0,
                    "params": {"x1": edge_x, "y1": edge_y, "x2": float(ptr[0]), "y2": float(ptr[1])},
                }
            )

    def _on_callout_replied(self, answer: str) -> None:
        clean = answer.strip()
        if not clean:
            return
        self.overlay.add_drawing({"verb": "erase", "id": "callout_arrow"})
        self.panel.append_log("task", f'Callout reply: "{clean}"')
        if self.live.is_live:
            self.live.send_text(clean)
        else:
            self._on_typed_task(clean)

    def _on_external_run_done(self, status: str, summary: str) -> None:
        clean = (summary or "").strip()
        if clean:
            self._show_screen_callout(
                clean,
                kind="answer" if status == "done" else "speech",
                options=["Got it"],
                sticky=True,
            )

    def _on_mcp_callout(self, text: str, kind: str, sticky: bool) -> None:
        self._show_screen_callout(
            text,
            kind=kind or "speech",
            options=["Got it"] if (kind == "answer" or sticky) else None,
            sticky=bool(sticky),
        )

    def _on_caption(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        if getattr(self.settings, "screen_callouts_enabled", True):
            is_q = clean.endswith("?")
            sticky = is_q or (not bool(self.settings.voice_enabled))
            self._show_screen_callout(
                clean,
                kind="question" if is_q else "speech",
                sticky=sticky,
            )
            return
        self.caption.show_message(text, anchor_x=self.panel.x(), anchor_y=self.panel.y() + self.panel.height() + 4)

    def _on_startup_update_check(self, info: UpdateInfo) -> None:
        if info.available:
            msg = f"Update available: {info.latest_version} — open Settings → Updates to install."
            self.panel.append_log("meta", msg)
            if getattr(self.settings, "screen_callouts_enabled", True):
                self._show_screen_callout(msg, kind="speech", sticky=False)

    def _on_hotkey_pressed(self) -> None:
        use_local = getattr(self.settings, "voice_backend", "gemini-live") == "local-whisper"
        if self.settings.push_to_talk:
            if use_local:
                if not self.local_stt.is_listening:
                    self.local_stt.start(self.settings)
                else:
                    self.local_stt.set_mic_muted(False)
                    self._set_state("listening")
            else:
                if not self.live.is_live:
                    self.live.start_live(self.settings)
                else:
                    self.live.interrupt_audio()
                    self.live.set_mic_muted(False)
                    self._set_state("listening")
        else:
            self._toggle_live()

    def _on_hotkey_released(self) -> None:
        if self.settings.push_to_talk:
            if self.local_stt.is_listening:
                self.local_stt.set_mic_muted(True)
                self._set_state("thinking")
            elif self.live.is_live:
                self.live.set_mic_muted(True)
                self._set_state("thinking")

    def _toggle_live(self) -> None:
        use_local = getattr(self.settings, "voice_backend", "gemini-live") == "local-whisper"
        if self.local_stt.is_listening:
            self.local_stt.stop()
            return
        if self.live.is_live:
            self.live.stop_live()
            return
        if use_local:
            self.local_stt.start(self.settings)
        else:
            self.live.start_live(self.settings)

    def _on_model_changed(self, provider: str) -> None:
        self.settings.provider = provider
        self.panel.set_model(provider)
        save_settings(self.settings)
        self.panel.append_log("meta", f"Planner model switched to {provider}")

    def _on_sections_changed(self, state: dict) -> None:
        self.settings.show_transcript = bool(state.get("show_transcript", True))
        self.settings.show_live_log = bool(state.get("show_live_log", True))
        self.settings.show_preview = bool(state.get("show_preview", True))
        self.settings.panel_collapsed = bool(state.get("panel_collapsed", False))
        save_settings(self.settings)

    def _on_ui_control(self, spec: dict) -> None:
        pos = str(spec.get("position") or "").strip().lower()
        if pos == "hide":
            self.panel.fade_hide()
        elif pos == "show":
            self.panel.fade_show()
        elif pos in ("top-left", "top-right", "bottom-left", "bottom-right"):
            self.panel.move_to_corner(pos, pill_height=0)
            if not self.panel.isVisible():
                self.panel.fade_show()
        if "collapse_log" in spec:
            self.panel.sec_log.set_expanded(not bool(spec["collapse_log"]), animate=True)
        if "collapse_preview" in spec:
            self.panel.sec_preview.set_expanded(not bool(spec["collapse_preview"]), animate=True)
        if "collapse_transcript" in spec:
            self.panel.sec_transcript.set_expanded(not bool(spec["collapse_transcript"]), animate=True)
        if "collapse_panel" in spec:
            self.panel.set_collapsed(bool(spec["collapse_panel"]))
        self._on_sections_changed(
            {
                "show_transcript": self.panel.sec_transcript.is_expanded,
                "show_live_log": self.panel.sec_log.is_expanded,
                "show_preview": self.panel.sec_preview.is_expanded,
                "panel_collapsed": self.panel._collapsed,
            }
        )

    def _start_demo_recording(self, goal: str) -> None:
        if self._demo_recorder is not None and self._demo_recorder.is_recording:
            return
        self.runner.stop()
        self._demo_recorder = DemoRecorder(
            goal,
            on_event=lambda ev: self._demo_event_seen.emit(ev),
        )
        self._demo_recorder.start()
        self._set_state("acting")
        msg = "Show me — I'm watching. Click the dot or press Esc when done."
        self.panel.append_log("task", f"👁 {msg}")
        self._show_screen_callout(msg, kind="speech", sticky=False)
        if self.settings.voice_enabled:
            self.local_tts.speak("Show me — I'm watching.")

    def _on_demo_event(self, ev: dict) -> None:
        el = ev.get("element") or f"({ev.get('x')},{ev.get('y')})"
        self.panel.append_log("cmd", f"👁 #{ev.get('step')}: {ev.get('action')} {el}")

    def _finish_demo_recording(self) -> None:
        rec = self._demo_recorder
        self._demo_recorder = None
        if rec is None:
            return
        events = rec.stop()
        goal = rec.goal
        self._set_state("thinking")
        self.panel.append_log("plan", f"Saving learned workflow from {len(events)} click(s)…")
        provider = self.settings.provider
        ollama_url = getattr(self.settings, "ollama_base_url", None)

        def _worker() -> None:
            res = summarize_and_save_demo(goal, events, provider=provider, ollama_base_url=ollama_url)
            self._demo_learned.emit(res)

        threading.Thread(target=_worker, name="FreefallDemoLearn", daemon=True).start()

    def _on_demo_learned(self, res: dict) -> None:
        self._set_state("idle")
        msg = str(res.get("summary") or "Demo saved.")
        self.panel.append_log("done" if res.get("ok") else "warn", msg)
        self._show_screen_callout(msg, kind="answer" if res.get("ok") else "speech", sticky=False)
        if res.get("ok") and self.settings.voice_enabled:
            self.local_tts.speak("Got it, saved to my memory.")

    def _on_typed_task(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        if self._demo_recorder is not None and self._demo_recorder.is_recording:
            if is_demo_stop(clean):
                self._finish_demo_recording()
                return
        if is_demo_request(clean):
            self._start_demo_recording(clean)
            return
        self.panel.set_transcript(clean)
        if not self.panel.isVisible():
            self.panel.fade_show()
        if self.settings.instant_commands and self.settings.default_mode != "dry-run":
            handled, _ = self.live.try_instant(clean, self.settings)
            if handled:
                return
        if self.live.is_live and self.settings.default_mode == "live" and self.live.send_text(clean):
            return
        self._start_runner_task(clean)

    def _start_runner_task(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        if self.runner.is_running:
            self._task_queue.append(clean)
            self.panel.append_log("meta", f'Queued (#{len(self._task_queue)}): "{clean}"')
            return
        self._killed = False
        self._status_snapshot["complete"] = None
        self._status_snapshot["summary"] = ""
        self._status_snapshot["missing"] = []
        self._status_snapshot["running"] = True
        self.panel.set_transcript(clean)
        if not self.panel.isVisible():
            self.panel.fade_show()
        self.runner.start_task(clean, self.settings)

    def _on_task_finished(self, complete: bool, summary: str, missing: list) -> None:
        self._status_snapshot["running"] = False
        self._status_snapshot["complete"] = complete
        self._status_snapshot["summary"] = summary
        self._status_snapshot["missing"] = list(missing)
        self.overlay.clear()

        display_msg = (summary or "").strip()
        if not display_msg and missing:
            display_msg = "Incomplete steps: " + "; ".join(str(m) for m in missing[:3])
        is_user_stopped = bool(self._killed) or display_msg.lower().startswith(("stopped", "killed"))
        task_text = (self._status_snapshot.get("transcript", "") or self.panel._tx_lbl.text() or "").strip()
        is_question_task = (
            "?" in task_text
            or "?" in display_msg
            or bool(
                re.search(
                    r"\b(check|report|status|what|which|who|when|where|how\s+much|how\s+many|order|notifications?|find|tell\s+me|quote|verify)\b",
                    task_text,
                    re.I,
                )
            )
        )
        if display_msg and not is_user_stopped:
            if is_question_task:
                self._show_screen_callout(
                    display_msg,
                    kind="answer" if complete else "question",
                    options=["Got it"],
                    sticky=True,
                )
            elif not complete:
                short_msg = display_msg if len(display_msg) <= 160 else display_msg[:157].rsplit(" ", 1)[0] + "…"
                self._show_screen_callout(
                    short_msg,
                    kind="question",
                    options=None,
                    sticky=False,
                )

        if self.live.is_live:
            self.live.notify_delegate_finished(summary)
        elif not self._task_queue:
            if complete:
                self.voice.speak("Done. All steps are verified complete.")
            elif missing:
                self.voice.speak(f"I stopped with incomplete steps: {', '.join(missing[:2])}.")
            else:
                self.voice.speak(summary)

        if self._task_queue and not self._killed:
            next_task = self._task_queue.pop(0)
            self.panel.append_log("meta", f'Starting queued task: "{next_task}"')
            self._start_runner_task(next_task)

    @staticmethod
    def _kill_external_cli_runs() -> None:
        """Terminate any external gui.cli_run / freefall.cli run subprocesses immediately (leaves Brain/MCP alive)."""
        try:
            if sys.platform == "win32":
                subprocess.Popen(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        (
                            "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" "
                            "| Where-Object { $_.CommandLine -match 'cli_run|freefall\\.cli\\s+run' } "
                            "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
                        ),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                subprocess.Popen(
                    ["pkill", "-f", r"freefall_shell\.cli_run|freefall\.cli run"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except Exception:
            pass

    def _on_kill_switch(self) -> None:
        if self._demo_recorder is not None and self._demo_recorder.is_recording:
            self._finish_demo_recording()
            return
        self._killed = True
        self._task_queue.clear()
        self.local_stt.stop()
        self.local_tts.interrupt()
        self.live.kill()
        self.voice.interrupt_speech()
        self.runner.stop()
        self.brain_bridge.send_stop()
        self._kill_external_cli_runs()
        self.prompt_card.hide()
        self.callout.dismiss_callout()
        self.caption.hide()
        self.overlay.set_user_draw_mode(False)
        self.overlay.clear()
        self._set_state("idle")

    def _on_tray_activated(self, reason) -> None:
        if sys.platform == "darwin" and self.tray.tray.contextMenu() is not None:
            return
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._toggle_visibility()

    def _toggle_visibility(self) -> None:
        if self.panel.isVisible():
            self._hide_all_to_tray()
        else:
            self._show_all()

    def _show_all(self) -> None:
        if not self.panel.isVisible():
            self.panel.fade_show()

    def _hide_all_to_tray(self) -> None:
        self.pill.hide()
        self.panel.fade_hide()

    def _hide_panel(self) -> None:
        self.panel.fade_hide()

    def _toggle_panel(self) -> None:
        if self.panel.isVisible():
            self.panel.fade_hide()
        else:
            self.panel.fade_show()

    def _toggle_live_log_section(self) -> None:
        if not self.panel.isVisible():
            self.panel.fade_show()
        self.panel.sec_log.set_expanded(not self.panel.sec_log.is_expanded, animate=True)

    def _open_runs_folder(self) -> None:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            from .platform_utils import open_path_in_os

            open_path_in_os(RUNS_DIR)
        except Exception:
            pass

    def _open_memory_folder(self) -> None:
        ensure_agent_harness(refresh_env=False)
        try:
            from .platform_utils import open_path_in_os

            open_path_in_os(AGENT_DIR)
        except Exception:
            pass

    def _compact_memory_bg(self) -> None:
        self.panel.append_log("meta", "Compacting agent memory...")
        threading.Thread(
            target=lambda: self._memory_compacted.emit(compact_memory(force=True)),
            name="FreefallCompactMemory",
            daemon=True,
        ).start()

    def _on_memory_compacted(self, res: dict) -> None:
        msg = (
            f"Memory compacted ({res.get('method', 'ok')}): "
            f"{res.get('before_chars', 0)} -> {res.get('after_chars', 0)} chars, "
            f"archived {res.get('episodes_archived', 0)} episode(s)."
        )
        self.panel.append_log("done" if res.get("ok") else "warn", msg)
        if getattr(self.settings, "screen_callouts_enabled", True):
            self._show_screen_callout(msg, kind="speech", sticky=False)

    def _open_settings(self) -> None:
        _activate_macos_app()
        if self._settings_dlg is not None and self._settings_dlg.isVisible():
            self._settings_dlg.raise_()
            self._settings_dlg.activateWindow()
            return
        parent = self.panel if self.panel.isVisible() else None
        dlg = SettingsDialog(self.settings, parent)
        self._settings_dlg = dlg
        dlg.raise_()
        dlg.activateWindow()
        if dlg.exec():
            self.settings = dlg.updated_settings()
            save_settings(self.settings)
            sync_start_on_login(self.settings.start_on_login)
            self._apply_settings()
            self.panel.apply_section_prefs(self.settings)
            self.panel.append_log("meta", "Settings saved & applied.")
        self._settings_dlg = None

    def _on_control_cmd(self, obj: dict) -> None:
        cmd = obj.get("cmd")
        if cmd == "feed_live_wav":
            wav = Path(str(obj.get("path", "")))
            if wav.is_file():
                self.live.feed_test_wav(wav)
                self.panel.append_log("meta", f"Streaming {wav.name} into Live session")
        elif cmd == "live_text":
            self._on_typed_task(str(obj.get("text", "")))
        elif cmd == "start_live":
            if not self.live.is_live:
                self.live.start_live(self.settings)
        elif cmd == "set_idle_timeout_s":
            self.live._idle_timeout_s = max(0.0, float(obj.get("seconds", 0.0)))
        elif cmd == "stop_live":
            if self.live.is_live:
                self.live.stop_live()
        elif cmd == "answer_prompt":
            self.prompt_card.hide()
            self._on_prompt_answered(str(obj.get("text", "")))
        elif cmd == "user_stroke":
            pts = obj.get("points") or []
            if len(pts) >= 2:
                self.overlay.add_drawing(
                    {"verb": "stroke", "keep": True, "color": "#38BDF8", "width": 5.0, "params": {"points": pts}}
                )
        elif cmd == "toggle_log":
            self._toggle_live_log_section()
        elif cmd == "toggle_preview":
            self.panel.sec_preview.set_expanded(not self.panel.sec_preview.is_expanded, animate=False)
        elif cmd == "hide_all":
            self._hide_all_to_tray()
        elif cmd == "show_all":
            self._show_all()
        elif cmd == "open_settings":
            dlg = SettingsDialog(self.settings, self.panel if self.panel.isVisible() else None)
            self._settings_dlg = dlg
            dlg.show()
            dlg.raise_()
        elif cmd == "close_settings":
            if self._settings_dlg is not None:
                self._settings_dlg.reject()
                self._settings_dlg = None
        elif cmd == "run_task":
            self._start_runner_task(str(obj.get("text", "")))
        elif cmd == "show_callout":
            self._show_screen_callout(
                str(obj.get("text", "")),
                kind=str(obj.get("kind", "answer")),
                options=obj.get("options"),
                sticky=obj.get("sticky"),
            )
        elif cmd == "dismiss_callout":
            self.callout.dismiss_callout()
        elif cmd == "compact_memory":
            self._compact_memory_bg()
        elif cmd == "remember":
            msg = remember_fact(str(obj.get("fact", "")), str(obj.get("category", "Preferences")))
            self.panel.append_log("done", msg)
        elif cmd == "memory_stats":
            st = get_memory_stats()
            self.panel.append_log("meta", f"Memory: {st['active_episodes']} active, {st['monitors_summary']}")
        elif cmd == "quit":
            self.quit()

    def quit(self) -> None:
        # Ensure Tray Quit exits immediately and cancels any running GUI, MCP, or external CLI task
        self._killed = True
        self._task_queue.clear()
        self.pill.hide()
        self.panel.hide()
        self.prompt_card.hide()
        self.callout.hide()
        self.caption.hide()
        self.tray.tray.hide()
        self.runner.stop()
        self.brain_bridge.send_stop()
        self._kill_external_cli_runs()
        self.hotkeys.stop()
        self.runs_watcher.stop()
        self.brain_bridge.stop()
        self.local_stt.close()
        self.local_tts.close()
        self.live.close()
        try:
            get_sensenova_client().close()
        except Exception:
            pass
        self.voice.interrupt_speech()
        self.overlay.close_all()
        if self._bridge is not None:
            self._bridge.close()
        threading.Timer(1.0, lambda: os._exit(0)).start()
        self.app.quit()


class _ReactivateFilter(QObject):
    """Bring hidden Freefall windows back when the user reopens the app on macOS."""

    def __init__(self, shell: FreefallShell) -> None:
        super().__init__(shell)
        self._shell = shell

    def eventFilter(self, obj, event) -> bool:
        if (
            event.type() == QEvent.Type.ApplicationActivate
            and self._shell._settings_dlg is None
            and not self._shell.pill.isVisible()
            and not self._shell.panel.isVisible()
        ):
            self._shell._show_all()
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freefall Dark-Glass GUI Shell")
    parser.add_argument("--control-port", type=int, default=0, help="Optional loopback control port")
    parser.add_argument("--minimized", action="store_true", help="Start hidden in the system tray")
    args = parser.parse_args(argv)

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    shell = FreefallShell(app, control_port=args.control_port or None, minimized=args.minimized)
    app.aboutToQuit.connect(shell.hotkeys.stop)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
