# Freefall Windows GUI Shell (`clients/windows-shell`)

A minimal, dark-glass **PySide6** desktop shell around **Freefall** (`freefall.live` + `freefall.cli` + `freefall.instant`), adding native **Windows UI Automation (UIA)** grounding, zero-LLM instant commands, multi-monitor click-through screen ink, interactive prompts, turn-watching, and completion verification.

## Highlights

- **NOCA Engine & Hybrid Orchestrator (`freefall_shell/noca_engine.py`, `freefall_shell/noca_hybrid.py`)**:
  - Default local-first backend powered by **`ollama:qwen3.5:9b`** (native JSON tool calling) across three isolated profiles: `browser_use` (AppleScript on macOS, native launch + Windows UIA address bar/tab control on Windows, DOM HTML inspection, direct HTTP downloads), `terminal_use` (safe allowlisted OS commands with `CREATE_NO_WINDOW` on Windows, native app launch, file/image stat verification), and `computer_use` (state-bound `0..1000` grid screenshots + actions with duplicate-call loop protection), verified by an evidence-gated Assessor.
- **Unified Collapsible Floating Bar & Executing Dot (`freefall_shell/ui.py`, `freefall_shell/app.py`)**:
  - Single compact `660×56` floating dark-glass bar with expandable/collapsible sections (`Transcript + Plan`, `Live Log`, `Screen Preview`), model switcher dropdown (`Ollama` + `Gemini`), and automatic morphing into a pulsing `36×36` dot while executing (`thinking`/`acting`) so the full screen stays unobstructed — click the dot anytime to peek at the drawer and transport controls.
- **Windows UI Automation Grounding (`freefall_shell/uia.py`)**:
  - Dedicated COM STA worker using `UIAutomationCore.dll` (`FindAllBuildCache` + `IUIAutomationCacheRequest`) to map live window controls (`Button`, `Edit`, `Hyperlink`, `TabItem`, `MenuItem`, `CheckBox`, `ComboBox`, etc.) directly to Freefall `AXRole` candidates in **~100 ms** cold (**<1 ms** cached).
  - Paired with `FastResolver` (`wait_s=0.0` + exact-role tie-breaking, e.g. `"New Tab button"` → `AXButton` instead of `AXTab`) in `freefall_shell/live_engine.py`, UIA misses fall straight through to `ProviderGrounder` (`gemini:gemini-3.5-flash-lite`) with zero polling delay, while emitting live `[UIA X ms]` / `[Vision X ms]` latency badges.
- **Native Windows `open` & Zero-LLM Instant Commands (`freefall_shell/win_open.py`)**:
  - `open_target()` focuses existing windows (with `AttachThreadInput` foreground fallback) or launches shell folders (`Downloads`, `Desktop`, `Documents`, etc.), `ms-settings:`, Registry `App Paths`, and Start Menu `.lnk` shortcuts.
  - Typed instant commands (`open Chrome`, `next tab`, `scroll down 2 pages`, `zoom in`, `press ...`, `again`) execute locally via `freefall.instant` + `WindowsBackend` in **<20 ms** without an LLM roundtrip, and spoken `open <app>` transcripts execute idempotently right as final speech lands.
- **Always-On Freefall Live (`Ctrl+Alt+Space`, `freefall_shell/live_engine.py`)**:
  - Persistent `gemini-4-live` WebSocket streaming 24 kHz mic audio and change-gated screen frames (`mss`), with dynamic `Display 0` (follow-cursor monitor switching), interruptible 24 kHz voice talkback, instant barge-in, and full session logging to `runs/live-*.jsonl`.
  - **Cost & Token Guardrails**: Local mic silence gate (drops quiet-room audio chunks before streaming while preserving a 1.2s trailing VAD hangover), activity-gated Live video streaming (`pause_idle_frames` pauses idle/keepalive frames until speech or tools resume), configurable auto-idle Live sleep (`live_idle_timeout_min = 5` default), and live header token/cost counter (`usageMetadata`).
  - **`ask`, `watch`, `switch_screen` & `remember` tools**: Renders interactive on-screen **`FREEFALL ASKS`** prompt cards next to highlighted targets before external/irreversible actions, pauses/resumes on screen diffs for turn-based workflows, switches live capture across physical monitors by natural name (`left`/`middle`/`right`), and persists durable preferences/workflows.
- **Persistent Agent Harness, Memory & Compaction (`freefall_shell/memory.py`)**:
  - Maintains `~/.freefall/agent/` with `soul.md`, `environment.md` (physical spatial monitor map + OS topology, preserving `## Custom Notes`), `memory.md`, `experience.jsonl`, and `experience-archive.jsonl`.
  - Injects a token-bounded context block (~500 tokens max), automatically logs run outcomes (`worked`, `failed`, `lesson`) across CLI/GUI/MCP/Live, redacts API keys/tokens/card numbers via `sanitize_memory_text()`, and auto-compacts episodes & oversized memory with `gemini-4-hydrogen` (with deterministic fallback and archival).
- **Per-Monitor Screen Canvas & Dynamic Callouts (`freefall_shell/overlay.py`, `ui.py`, `win_open.py`)**:
  - Click-through `QPainter` overlays spanning all monitors supporting smooth freehand Bezier strokes (`stroke`/`pen`/`marker`), circles, arrows, boxes, step badges, crisp 20 pt labels/text, target click rings, cursor trails, and a toggleable user **`Pen`** mode.
  - **`ScreenCalloutCard`** renders large (16 px rich-text) dark-glass answers, spoken replies, and follow-up questions with a typewriter reveal right beside the active browser/app window (`foreground_window_rect()` + `choose_callout_anchor()`) plus an overlay arrow pointing at the target, across Live, GUI Runner, CLI, and MCP runs—with Pin, quick-reply pills, inline reply box, and sticky-until-answered or hover-paused auto-hide behavior.
- **Hardened Control Loop, Repair & Dynamic Budgets (`freefall_shell/smart_brain.py`, `decisions.py`, `cli_run.py`)**:
  - `RepairingLineParser` and `SmartBrainMixin` repair truncated/malformed commands (`click X Y` → `click X Y left`, `wait` → `wait 1000`, dangling quotes), retry empty turns once instead of wasting a full turn cycle, block identical-frame duplicate clicks (`<= 14 px`), and default across all entry points to fast `gemini:gemini-4-hydrogen` (`1024px`, `jpeg_quality=68`, `max_tokens=2048`).
  - `GeminiDecider` integrates the Google **Gemini Decisions API (`gemini-decision-1`)** to dynamically size initial turn budgets (`16–36`) and evaluate mid-run progress / stuck states, while `verifier.py` guarantees a screenshot-grounded answer or explicit partial progress summary (never an empty result).
- **Multi-Monitor Spatial Routing & Auto-Follow (`freefall_shell/win_open.py`, `smart_brain.py`, `brain_client.py`)**:
  - Maps displays physically (`get_monitor_layout()` → `left` / `middle` / `right`), resolves natural screen references (`resolve_display_by_name()`), labels open windows with spatial names in `describe_open_windows()` (filtering Chrome/Edge PWAs from browser matching), and automatically switches live capture frames across displays.
- **Universal Live Visibility & MCP Drive Consent (`freefall_shell/run_watcher.py`, `serve_brain.py`, `brain_client.py`)**:
  - `RunsWatcher` tails `runs/*.jsonl` and refreshes the live screen preview regardless of entry point (GUI Runner, `cli_run`, or MCP `freefall_run_task`).
  - `serve_brain.py` + `BrainClientBridge` attach the Shell over WebSocket (`ws://127.0.0.1:8765`) with configurable MCP drive consent, enabling external MCP clients to run `drive` / `background` tasks under user supervision.
- **System Tray, Settings & Instant Stop (`freefall_shell/ui.py`, `hotkeys.py`, `settings.py`)**:
  - Global `Ctrl+Alt+Space` toggle or push-to-talk (`RegisterHotKey` with `WH_KEYBOARD_LL` fallback), single-`Esc` / **`Esc` twice** instant kill switch (`taskkill /F /T` + external CLI process cleanup + Brain `stop`), fast tray `Quit Freefall`, Tray memory actions (`Open Agent Memory Folder`, `Compact Agent Memory`), floating dark-glass status pill, modular collapsible panel, and 6-tab Settings (`General`, `Models`, `Capture`, `Voice & Audio`, `Safety & Overlay`, `Agent Memory`).

## Setup & Run (Windows)

Requires Python 3.11+ with `freefall` (v0.2.0+) installed and `GEMINI_API_KEY` set in your environment.

```powershell
cd clients\windows-shell
.\scripts\build_windows.ps1 -PullModel
# Optional standalone exe build:
.\scripts\build_windows.ps1 -BuildExe
```

Or run manually from an existing venv:

```powershell
cd clients\windows-shell
python -m venv --system-site-packages .venv
.\.venv\Scripts\python.exe -m pip install -e ..\..
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -B -m freefall_shell.app
# Optional Brain server for MCP clients:
.\.venv\Scripts\python.exe -B -m freefall_shell.serve_brain --host 127.0.0.1 --port 8765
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
    ├── app.py          # Qt app shell, tray wiring, instant dispatch, stop & quit
    ├── brain_client.py # WebSocket bridge to Brain server with MCP drive consent
    ├── cli_run.py      # Hardened CLI runner with SmartBrain & dynamic display follow
    ├── decisions.py    # Gemini Decisions API (gemini-decision-1) budget & checks
    ├── hotkeys.py      # Global Ctrl+Alt+Space hotkey + Esc kill switch
    ├── live_engine.py  # FreefallLiveAgent, FastResolver, ask/watch/switch_screen/remember
    ├── memory.py       # Agent harness (soul/env/memory/experience) & auto-compaction
    ├── overlay.py      # Per-monitor click-through QPainter ink & target rings
    ├── run_watcher.py  # Universal runs/*.jsonl tailer & live screen previewer
    ├── runner.py       # Hardened subprocess runner, tree-kill & verification loop
    ├── serve_brain.py  # SmartSession Brain server entrypoint for MCP & WS clients
    ├── settings.py     # Persistent AppSettings, freefall.toml & audio devices
    ├── smart_brain.py  # RepairingLineParser, duplicate guards & SmartBrain/Session
    ├── ui.py           # StatusPill, FreefallPanel, ActionPromptCard, ScreenCalloutCard, SettingsDialog
    ├── uia.py          # Windows UI Automation (UIAutomationCore.dll) STA provider
    ├── verifier.py     # Checklist decomposition, screen Q&A & partial progress reports
    ├── voice.py        # Gemini Live talkback helper for planner runs
    └── win_open.py     # Multi-monitor window focuser, PWA filter & app launcher
```
