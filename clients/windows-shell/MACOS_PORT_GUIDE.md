# macOS Port Guide — Windows Shell Improvements

This document summarizes the cross-platform and Windows Shell (`clients/windows-shell/freefall_shell/`) upgrades in this fork so macOS tooling/agents can pull and mirror them in `app/Sources/FreefallApp/` (SwiftUI) and the shared Python core (`src/freefall/`).

## 1. Dynamic Local Ollama Model & Voice Dropdowns
- **Reference:** `freefall_shell/settings.py` (`list_ollama_models`, `KOKORO_VOICES`), `freefall_shell/ui.py` (`LiveLogPanel._show_model_menu`, `SettingsDialog._populate_model_combos`, `_refresh_ollama_models`, `_tts_voice`).
- **Behavior:**
  - Query `GET http://127.0.0.1:11434/api/tags` with a short timeout (`1.5s`), deduplicate `models[].name`, and return `[]` gracefully when Ollama is offline.
  - Populate the live panel model switcher popover/menu and Settings **Planner / Vision model** + **Click grounder** pickers with cloud presets (`gemini:gemini-4-hydrogen`, `gemini:gemini-3.5-flash-lite`, `gemini:gemini-4-neon`, etc.) plus every installed `ollama:<name>` model.
  - Add a **Refresh Ollama** button that re-queries `/api/tags` in place without losing the current selection.
  - Expose **Voice listener** (`local-whisper` / `gemini-live`), **Whisper model** (`large-v3-turbo`, `distil-large-v3`, `medium.en`, `small.en`, `base.en`, `tiny.en`), and **Local TTS voice** (`af_heart`, `af_bella`, `af_sarah`, `af_nicole`, `am_adam`, `am_michael`, `bf_emma`, `bm_george`).
- **macOS target:**
  - SwiftUI settings / model picker under `app/Sources/FreefallApp/` calling `URLSession` against `http://127.0.0.1:11434/api/tags`.
  - Keep namespaced Ollama tags intact (e.g., `ollama:Maternion/mai-ui:8b` must strip only the leading `ollama:` prefix, **never** strip `/` or rewrite unknown prefixes).

## 2. Coordinate Normalization (`0..1000` → Display Logical Points/Pixels)
- **Reference:** `freefall_shell/smart_brain.py` (`normalize_local_pointer_args`, `repair_line`, `SmartBrainMixin._dispatch`).
- **Problem:** Local GUI/vision models (`MAI-UI`, `Qwen3-VL`, `Qwen3.5`) emit normalized `0..1000` coordinates (or `[x1, y1, x2, y2]` bounding boxes), whereas Freefall executes in active display coordinates (`display.width_pt × display.height_pt`) — causing clicks to miss wildly on Retina displays, Screen Sharing, RDP, Chrome Remote Desktop, or 2560×1440 monitors.
- **Behavior:**
  - When `provider.vendor == "ollama"` and `cmd.verb in POINTER` with a valid `frame.display`:
    - For pairs `(x, y)`, `(x1, y1)`, `(x2, y2)`: if `0 <= vx <= 1000` and `0 <= vy <= 1000`, scale to:
      - `nx = clamp(round((vx / 1000.0) * display.width_pt), 0, int(display.width_pt) - 1)`
      - `ny = clamp(round((vy / 1000.0) * display.height_pt), 0, int(display.height_pt) - 1)`
    - If either coordinate exceeds `1000`, assume raw display coordinates and clamp to bounds.
  - Also repair bounding-box clicks (`click [x1, y1, x2, y2]` / `click(x1, y1, x2, y2)`) into `click cx cy left` using the box center before parsing.
  - Log a `coord_normalized` event (`raw`, `mapped`, `display_w`, `display_h`) for remote/Retina debugging.
- **macOS target:** Apply identically in the shared Python brain loop (`src/freefall/brain/loop.py` or a macOS brain wrapper) — `display.width_pt` and `display.height_pt` already represent macOS Retina logical points (e.g., `1728×1117`).

## 3. Direct URL Opening & Local-Model Prompt Rules
- **Reference:** `freefall_shell/win_open.py` (`_normalize_url_target`, `open_target_with_hwnd`), `freefall_shell/smart_brain.py` (`SmartBrainMixin._run`).
- **Behavior:**
  - Detect `https://...`, `http://...`, `www....`, and bare domains (e.g. `outlook.com`, `mail.google.com/mail`) with common web TLDs while excluding local file extensions (`.exe`, `.py`, `.txt`, etc.).
  - Launch URLs directly via OS handler:
    - macOS: `subprocess.Popen(["open", url])` (or `NSWorkspace.shared.open(url)` in Swift)
    - Windows: `os.startfile(url)`
  - Skip the repeated-`open` guard when the target is a URL so navigating to multiple pages is never blocked as "app already focused".
  - For `vendor == "ollama"`, inject platform-aware hints (`mod = "cmd"` on macOS, `"ctrl"` on Windows):
    1. Always emit pointer coordinates in `0..1000` normalized space.
    2. Use `open "https://example.com"` for websites; if typing into an existing browser, use `press {mod}+l`, `type "..."`, `press return`, `wait 2000` (never click after `{mod}+t` or `{mod}+l`).
    3. Once the requested app or website is visibly open on screen, immediately output `done "<what you see>"`.

## 4. Namespaced Local Models & Ollama Vision Verifier Fallback
- **Reference:** `freefall_shell/local_chat.py` (`_clean_model_name`), `freefall_shell/verifier.py` (`_ollama_vision_json`, `verify_completion`, `extract_screen_answer`, `extract_partial_report`).
- **Behavior:**
  - Only strip the leading `ollama:` prefix when talking to Ollama `/api/chat` so HuggingFace-style names like `Maternion/mai-ui:8b` pass through verbatim.
  - Fall back to local Ollama vision only on cloud quota/HTTP 429/missing-key errors, and route directly to Ollama when `provider` starts with `ollama:`.
  - Strip trailing duplicate periods in partial-progress summaries.

## 5. Control Loop, Transport Controls & Callout HUD
- **Reference:** `freefall_shell/smart_brain.py`, `freefall_shell/runner.py`, `freefall_shell/ui.py`, `freefall_shell/win_open.py`.
- **Behavior to mirror on macOS:**
  - **2-turn identical loop breaker:** On 2 consecutive identical non-wait turns, run `extract_screen_answer()` first — if answered, complete as `done`; otherwise halt immediately as `stuck`.
  - **No continuation retry after `stopped` / `stuck`:** Never spawn pass 2/3 when the user stopped the run or the loop breaker halted it.
  - **Mouse-takeover auto-stop:** Pause/stop cleanly when the user takes over the mouse during a live run.
  - **Minimalist transport controls:** Compact vector Play (`#22C55E`), Pause (`#EAB308`), and Stop (`#EF4444`) buttons next to the manual command input.
  - **Ignore Freefall UI & concise verifier fields:** Both `verify_completion` and `extract_screen_answer` ignore Freefall's own panel/overlay on the right and cap fields to concise phrases (<15 words); `extract_partial_report` trims to a single sentence.
  - **Post-URL auto-settle (`1.5s`):** After `open "<url>"` or `press return` following a typed URL, sleep `1.5s` and nudge the model to output `done "Opened <site>"` instead of clicking randomly before the page finishes loading.
  - **Bottom-center HUD callout card & smart gating:** Anchor general answers/speech predictably at **bottom-center above the Dock/taskbar** (`y = mon_b - card_h - 68`, no stray arrow) and only offset near an element with a pointer arrow when an explicit `target_xy` is supplied. Only show a **sticky** callout for question/check tasks; suppress callouts on user-stopped runs and completed action tasks; show a brief non-sticky toast (<= 160 chars) for incomplete/stuck action runs. Strip internal prefixes (`done after N turn(s), M command(s):`).

## Recommended Single Local Model Setup (16 GB VRAM / Unified Memory)
- **GUI Clicking & Vision (`ollama`):** `ollama pull Maternion/mai-ui:8b` (best pure UI grounding at 8B) or `ollama pull qwen3.5:9b` (strongest all-in-one planner + vision + chat).
- **Local STT:** `faster-whisper` (`large-v3-turbo`).
- **Local TTS:** `kokoro-onnx` (`af_heart` default).

## 6. SenseNova-Decision-4B (Local Clicker & Judge), Gemini Live 1 & Auto-Updater
- **SenseNova-Decision-4B (`freefall_shell/sensenova_client.py`):**
  - On **macOS Apple Silicon**, run: `bash clients/windows-shell/scripts/setup_sensenova.sh`
    - Clones `OpenSenseNova/SenseNova-Decision` to `~/.freefall/sensenova-decision`, patches two-file `--worker` mode (`MODEL.gguf MMPROJ.gguf --worker`), compiles with Metal, and downloads Q4_K_M + F16 `mmproj` (~3.4 GB) to `~/.freefall/models/sensenova-decision-4b-q4/`.
  - On **Windows NVIDIA CUDA**, run: `.\scripts\build_windows.ps1 -SetupSenseNova`
  - **Optional LAN sharing:** Run SenseNova HTTP server on Windows and enter its URL in macOS **Settings → Models → SenseNova URL**.
  - Routes `decisions.py` (turn budgets, progress checks, `Decider`), `live_engine.py` (`SenseNovaGrounder`), and `noca_engine.py` (`computer_click(state_id=..., target="...")`) locally with zero cloud tokens.
- **Voice Live Button (`gemini-live-1`):**
  - Default `voice_backend` is now `"gemini-live"` and default `live_model` is `"gemini-live-1"` (verified compatible with Freefall's `BidiGenerateContent` WebSocket). Switch back to `"local-whisper"` anytime in **Settings → Voice & Audio**.
- **Auto-Updater & GitHub Release Builder:**
  - `freefall_shell/updater.py` + **Settings → Updates** checks `releases/latest/download/latest.json` (with GitHub Releases API and `git pull --ff-only` fallbacks), verifies SHA-256, and swaps/relaunches `.zip` (Windows) or `.dmg` (macOS).
  - `.github/workflows/shell-release.yml` + `scripts/generate_latest_json.py` build Windows x64 `.zip` + macOS ARM64 `.dmg` + `latest.json` on GitHub Release publish or manual `workflow_dispatch`.

