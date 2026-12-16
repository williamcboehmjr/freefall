"""WebSocket client bridge attaching Freefall Shell to ws://127.0.0.1:8765 with drive consent."""

from __future__ import annotations

import asyncio
import json
import struct
import threading
import time
import uuid
from io import BytesIO
from typing import Any

import mss
import websockets
from PIL import Image
from PySide6.QtCore import QObject, Signal

from freefall import draw
from freefall.act.executor import Executor
from freefall.act.mapping import Mapping
from freefall.act.windows import WindowsBackend
from freefall.capture.displays import list_displays, pick_display
from freefall.clock import SessionClock
from freefall.commands import POINTER, Command, parse_line
from freefall.safety.killswitch import KillSwitch
from freefall.types import Frame

from .settings import AppSettings
from .win_open import display_for_hwnd, foreground_display, open_target_with_hwnd, resolve_display_by_name

_HEADER = struct.Struct(">BdI")


class BrainClientBridge(QObject):
    """Keeps the running Shell attached to the Freefall Brain so MCP tasks run in Drive mode."""

    connected_changed = Signal(bool)
    log_entry = Signal(str, str)  # kind, msg
    state_changed = Signal(str)  # idle | thinking | acting
    transcript_updated = Signal(str)
    command_executed = Signal(dict)  # {x, y, label}
    draw_command = Signal(dict)
    screenshot_updated = Signal(bytes)
    confirm_requested = Signal(str, str)  # confirm_id, summary
    callout_requested = Signal(str, str, bool)  # text, kind, sticky

    def __init__(self, settings: AppSettings, url: str = "ws://127.0.0.1:8765/v1/session", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._url = url
        self._settings = settings
        self._stop = False
        self._ws: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._clock = SessionClock()
        self._killswitch = KillSwitch()
        self._executor = Executor(WindowsBackend(), self._clock, self._killswitch, live=True)
        self._seq = 0
        self._last_frame: Frame | None = None
        self._pending_confirms: dict[str, asyncio.Future] = {}
        self._active_task = False
        self._active_display_id: int | None = None
        self._thread = threading.Thread(target=self._run_thread, name="FreefallBrainBridge", daemon=True)

    def start(self) -> "BrainClientBridge":
        if not self._thread.is_alive():
            self._thread.start()
        return self

    def send_stop(self) -> None:
        self._killswitch.trigger("user stopped")
        self._active_task = False
        loop = self._loop
        if loop is not None and loop.is_running() and self._ws is not None:
            asyncio.run_coroutine_threadsafe(
                self._send_event("computer.input.nack", {"scope": "escape"}),
                loop,
            )

    def stop(self) -> None:
        self._stop = True
        self.send_stop()
        loop = self._loop
        if loop is not None and loop.is_running() and self._ws is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._ws.close(), loop)
            except Exception:
                pass
        if self._thread.is_alive():
            self._thread.join(timeout=0.5)

    def update_settings(self, settings: AppSettings) -> None:
        self._settings = settings
        loop = self._loop
        if loop is not None and loop.is_running() and self._ws is not None:
            asyncio.run_coroutine_threadsafe(
                self._send_event("client.state", {"drive_consent": bool(settings.mcp_drive_consent)}),
                loop,
            )

    def reply_confirm(self, confirm_id: str, approved: bool) -> None:
        loop = self._loop
        fut = self._pending_confirms.get(confirm_id)
        if fut is not None and loop is not None and loop.is_running():
            loop.call_soon_threadsafe(lambda: fut.set_result(bool(approved)) if not fut.done() else None)

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._connect_loop())
        finally:
            self._loop = None
            try:
                loop.close()
            except Exception:
                pass

    async def _send_event(self, typ: str, data: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            await ws.send(
                json.dumps(
                    {
                        "type": typ,
                        "id": "cli_" + uuid.uuid4().hex[:12],
                        "ts": self._clock.now(),
                        "data": data,
                    }
                )
            )
        except Exception:
            pass

    async def _connect_loop(self) -> None:
        while not self._stop:
            try:
                async with websockets.connect(self._url, max_size=8 << 20, open_timeout=3.0) as ws:
                    self._ws = ws
                    self._killswitch = KillSwitch()
                    self._executor.killswitch = self._killswitch
                    consent = bool(self._settings.mcp_drive_consent)
                    displays = [
                        {
                            "id": d.display_id,
                            "origin": [d.x, d.y],
                            "width_pt": d.width_pt,
                            "height_pt": d.height_pt,
                            "scale": d.scale,
                        }
                        for d in (list_displays() or [])
                    ]
                    await self._send_event(
                        "session.create",
                        {
                            "modes": ["dry-run", "background", "drive", "guide"],
                            "mode": "drive" if consent else "dry-run",
                            "drive_consent": consent,
                            "capabilities": ["draw"],
                            "confirmations": bool(self._settings.confirm_destructive),
                            "platform": "windows",
                            "displays": displays,
                        },
                    )
                    self.connected_changed.emit(True)
                    self.log_entry.emit("meta", f"Attached to Brain ({'MCP Drive ON' if consent else 'MCP Dry-Run'})")
                    sender = asyncio.create_task(self._frame_pump())
                    try:
                        async for raw in ws:
                            if self._stop:
                                break
                            if isinstance(raw, str):
                                await self._handle_event(json.loads(raw))
                    finally:
                        sender.cancel()
                        await asyncio.gather(sender, return_exceptions=True)
            except Exception:
                pass
            finally:
                was = self._ws is not None
                self._ws = None
                if was:
                    self.connected_changed.emit(False)
            for _ in range(10):
                if self._stop:
                    return
                await asyncio.sleep(0.3)

    def _grab_frame(self) -> Frame | None:
        disp = pick_display(self._settings.display)
        if self._active_task:
            if self._active_display_id is not None:
                for d in list_displays() or []:
                    if d.display_id == self._active_display_id:
                        disp = d
                        break
            else:
                _, _, fg_d = foreground_display()
                if fg_d is not None:
                    disp = fg_d
        reg = {"left": int(disp.x), "top": int(disp.y), "width": int(disp.width_pt), "height": int(disp.height_pt)}
        with mss.MSS() as sct:
            shot = sct.grab(reg)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        max_edge = max(640, int(self._settings.max_edge or 1024))
        if max(img.size) > max_edge:
            if img.width >= img.height:
                nw, nh = max_edge, max(1, round(img.height * max_edge / img.width))
            else:
                nh, nw = max_edge, max(1, round(img.width * max_edge / img.height))
            img = img.resize((nw, nh), Image.Resampling.BILINEAR)
        buf = BytesIO()
        q = int(self._settings.jpeg_quality or 68)
        img.save(buf, format="JPEG", quality=q)
        return Frame(jpeg=buf.getvalue(), width=img.width, height=img.height, t=self._clock.now(), display=disp)

    async def _push_frame(self) -> Frame | None:
        ws = self._ws
        if ws is None:
            return None
        frame = await asyncio.to_thread(self._grab_frame)
        if frame is None:
            return None
        self._seq += 1
        frame.seq = self._seq
        self._last_frame = frame
        pkt = _HEADER.pack(1, frame.t, frame.seq) + frame.jpeg
        await ws.send(pkt)
        await self._send_event(
            "media.frame.meta",
            {
                "seq": frame.seq,
                "display": frame.display.display_id if frame.display else 1,
                "changed_rect": [0, 0, frame.width, frame.height],
                "windows": [1],
            },
        )
        if self._active_task:
            self.screenshot_updated.emit(frame.jpeg)
        return frame

    async def _frame_pump(self) -> None:
        await self._push_frame()
        while not self._stop and self._ws is not None:
            interval = 0.5 if self._active_task else 4.0
            await asyncio.sleep(interval)
            try:
                await self._push_frame()
            except Exception:
                break

    async def _handle_event(self, ev: dict[str, Any]) -> None:
        typ = ev.get("type")
        d = ev.get("data") or {}

        if typ == "computer.label.updated":
            lbl = str(d.get("label") or "").lower()
            if "thinking" in lbl:
                self._active_task = True
                self.state_changed.emit("thinking")
                await self._push_frame()
            elif "working" in lbl:
                self._active_task = True
                self.state_changed.emit("acting")
            elif lbl in ("listening", "paused"):
                self._active_task = False
                self.state_changed.emit("idle")

        elif typ == "task.updated":
            title = str(d.get("title") or "").strip()
            state = str(d.get("state") or "")
            notes = d.get("notes") or []
            if state == "active" and title:
                self._active_task = True
                self._active_display_id = None
                if disp_match := resolve_display_by_name(title):
                    self._active_display_id = disp_match[0].display_id
                    self.log_entry.emit("meta", f"MCP routed to {disp_match[1]['label']}")
                self.transcript_updated.emit(title)
                self.log_entry.emit("task", f'MCP task #{d.get("task_id")}: "{title[:120]}"')
                await self._push_frame()
            elif state in ("done", "stopped"):
                self._active_task = False
                self._active_display_id = None
                if notes:
                    last_note = str(notes[-1])
                    self.transcript_updated.emit(last_note)
                    self.log_entry.emit("done" if state == "done" else "warn", f"MCP result: {last_note}")
                    if state == "done" and last_note.strip():
                        self.callout_requested.emit(last_note.strip(), "answer", True)
                self.state_changed.emit("idle")

        elif typ == "say":
            txt = str(d.get("text") or "").strip()
            if txt:
                self.log_entry.emit("plan", f'MCP say: "{txt}"')
                self.callout_requested.emit(txt, "speech", not bool(getattr(self._settings, "voice_enabled", True)))

        elif typ == "error":
            msg = str(d.get("message") or "").strip()
            if msg:
                self.log_entry.emit("warn", f"MCP error: {msg}")

        elif typ == "confirm.request":
            cid = str(d.get("confirm_id") or "")
            summary = str(d.get("summary") or "Confirm MCP action?")
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            self._pending_confirms[cid] = fut
            self.confirm_requested.emit(cid, summary)
            try:
                approved = await asyncio.wait_for(fut, float(d.get("countdown_s") or 60.0))
            except Exception:
                approved = False
            finally:
                self._pending_confirms.pop(cid, None)
            await self._send_event("confirm.reply", {"confirm_id": cid, "approved": bool(approved)})

        elif typ == "computer.commands":
            results = []
            frame = self._last_frame or await self._push_frame()
            mapping = Mapping.for_frame(frame) if frame is not None else None
            for item in d.get("cmds") or []:
                cid = str(item.get("cmd_id") or "")
                line = str(item.get("line") or "").strip()
                ok, err = await self._exec_line(line, frame, mapping)
                results.append({"cmd_id": cid, "ok": ok, "at": time.monotonic(), **({"error": err} if err else {})})
            await self._send_event("computer.command.results", {"results": results})
            try:
                await asyncio.sleep(0.15)
                await self._push_frame()
            except Exception:
                pass

    async def _exec_line(self, raw: str, frame: Frame | None, mapping: Mapping | None) -> tuple[bool, str]:
        if frame is None or mapping is None:
            return False, "no frame"
        cmd = parse_line(raw, width=frame.width, height=frame.height)
        if not isinstance(cmd, Command):
            return False, f"invalid command: {raw}"

        if cmd.verb in draw.ALL_DRAW_VERBS:
            from .live_engine import _draw_cmd_to_spec

            self.draw_command.emit(_draw_cmd_to_spec(cmd, mapping))
            self.log_entry.emit("cmd", f"MCP draw {cmd.raw}")
            return True, ""

        if cmd.verb == "open":
            app = str(cmd.args.get("text") or "").strip()
            ok, msg, hwnd = await asyncio.to_thread(open_target_with_hwnd, app)
            if ok and hwnd:
                d = await asyncio.to_thread(display_for_hwnd, hwnd)
                if d is not None:
                    self._active_display_id = d.display_id
            self.log_entry.emit("cmd" if ok else "warn", f'MCP open "{app}" ({msg})')
            return ok, "" if ok else msg

        if cmd.verb in POINTER:
            px = cmd.args.get("x", cmd.args.get("x1"))
            py = cmd.args.get("y", cmd.args.get("y1"))
            if px is not None and py is not None:
                gx, gy = mapping.to_global(px, py)
                self.command_executed.emit({"x": gx, "y": gy, "label": cmd.raw[:48]})

        self.log_entry.emit("cmd", f"MCP {cmd.raw}")
        res = await self._executor.execute(cmd, frame)
        if res.error:
            return False, res.error
        return True, ""
