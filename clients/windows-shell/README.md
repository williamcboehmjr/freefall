# Freefall Windows GUI Shell (`clients/windows-shell`)

A minimal, dark-glass **PySide6** desktop shell around **Freefall** (`freefall.live` + `freefall.cli` + `freefall.instant`), adding native **Windows UI Automation (UIA)** grounding, zero-LLM instant commands, multi-monitor click-through screen ink, interactive prompts, turn-watching, and completion verification.

## Highlights

- **Windows UI Automation Grounding (`freefall_shell/uia.py`)**:
  - Dedicated COM STA worker using `UIAutomationCore.dll` (`FindAllBuildCache` + `IUIAutomationCacheRequest`) to map live window controls (`Button`, `Edit`, `Hyperlink`, `TabItem`, `MenuItem`, `CheckBox`, `ComboBox`, etc.) directly to Freefall `AXRole` candidates in **~100 ms** cold (**<1 ms** cached).
  - Paired with `FastResolver` (`wait_s=0.0` + exact-role tie-breaking, e.g. `"New Tab button"` → `AXButton` instead of `AXTab`) in `freefall_shell/live_engine.py`, UIA misses fall straight through to `ProviderGrounder` (`gemini:gemini-3.5-flash-lite`) with zero polling delay, while emitting live `[UIA X ms]` / `[Vision X ms]` latency badges.
- **Native Windows `open` & Zero-LLM Instant Commands (`freefall_shell/win_open.py`)**:
  - `open_target()` focuses existing windows (with `AttachThreadInput` foreground fallback) or launches shell folders (`Downloads`, `Desktop`, `Documents`, etc.), `ms-settings:`, Registry `App Paths`, and Start Menu `.lnk` shortcuts.
  - Typed instant commands (`open Chrome`, `next tab`, `scroll down 2 pages`, `zoom in`, `press ...`, `again`) execute locally via `freefall.instant` + `WindowsBackend` in **<20 ms** without an LLM roundtrip, and spoken `open <app>` transcripts execute idempotently right as final speech lands.
- **Always-On Freefall Live (`Ctrl+Alt+Space`, `freefall_shell/live_engine.py`)**:
  - Persistent `gemini-4-live` WebSocket streaming 24 kHz mic audio and change-gated screen frames (`mss`), with dynamic `Display 0` (follow-cursor monitor switching), interruptible 24 kHz voice talkback, instant barge-in, and full session logging to `runs/live-*.jsonl`.
  - **Cost & Token Guardrails**: Local mic silence gate (drops quiet-room audio chunks before streaming while preserving a 1.2s trailing VAD hangover), activity-gated Live video streaming (`pause_idle_frames` pauses idle/keepalive frames until speech or tools resume), configurable auto-idle Live sleep (`live_idle_timeout_min = 5` default), and live header token/cost counter (`usageMetadata`).
  - **`ask` & `watch` tools**: Renders interactive on-screen **`FREEFALL ASKS`** prompt cards next to highlighted targets before external/irreversible actions, and pauses/resumes on screen diffs for turn-based workflows.
- **Per-Monitor Screen Canvas (`freefall_shell/overlay.py`)**:
  - Click-through `QPainter` overlays spanning all monitors supporting freehand Bezier strokes (`stroke`/`pen`/`marker`), circles, arrows, boxes, step badges, labels, target click rings, cursor trails, and a toggleable user **`Pen`** mode.
- **Multi-Step Verification & Planner Fallback (`freefall_shell/runner.py`, `verifier.py`)**:
  - Tails `runs/*.jsonl` live into the collapsible **FreefallPanel** and verifies multi-step tasks against a checklist from a fresh screenshot before declaring done.
- **System Tray, Settings & Safety (`freefall_shell/ui.py`, `hotkeys.py`, `settings.py`)**:
  - Global `Ctrl+Alt+Space` toggle or push-to-talk (`RegisterHotKey` with `WH_KEYBOARD_LL` fallback), **`Esc` twice** global kill switch, floating dark-glass status pill, modular collapsible panel, system tray menu, and 5-tab Settings (`General`, `Models`, `Capture`, `Voice & Audio`, `Safety & Overlay`).

## Setup & Run (Windows)

Requires Python 3.11+ with `freefall` (v0.2.0+) installed and `GEMINI_API_KEY` set in your environment.

```powershell
cd clients\windows-shell
python -m venv --system-site-packages .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -B -m freefall_shell.app
```

> If you installed the official Windows Freefall bundle at `C:\Program Files\Freefall`, use its bundled interpreter (`C:\Program Files\Freefall\brain\python\python.exe -m venv --system-site-packages .venv`) so `freefall` and all providers are available automatically.

## Package Layout

```text
clients/windows-shell/
├── README.md
├── requirements.txt
├── .gitignore
└── freefall_shell/
    ├── __init__.py
    ├── app.py          # Qt app shell, tray wiring, instant dispatch & telemetry
    ├── hotkeys.py      # Global Ctrl+Alt+Space hotkey + Esc x2 kill switch
    ├── live_engine.py  # FreefallLiveAgent, FastResolver, ask/watch, audio I/O
    ├── overlay.py      # Per-monitor click-through QPainter ink & target rings
    ├── runner.py       # freefall.cli subprocess runner + JSONL tailer
    ├── settings.py     # Persistent AppSettings, freefall.toml & audio devices
    ├── ui.py           # StatusPill, FreefallPanel, ActionPromptCard, SettingsDialog
    ├── uia.py          # Windows UI Automation (UIAutomationCore.dll) STA provider
    ├── verifier.py     # Checklist decomposition & screenshot completion verifier
    ├── voice.py        # Gemini Live talkback helper for planner runs
    └── win_open.py     # Native Windows window focuser & app/folder launcher
```
