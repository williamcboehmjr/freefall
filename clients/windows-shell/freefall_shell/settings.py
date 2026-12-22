"""Persistent settings, Freefall TOML config generation, audio enumeration, and safe API key lookup."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

GUI_DIR = Path(__file__).resolve().parent
FREEFALL_ROOT = GUI_DIR.parent
RUNS_DIR = FREEFALL_ROOT / "runs"
SETTINGS_PATH = GUI_DIR / "settings.json"
FREEFALL_TOML_PATH = GUI_DIR / "freefall.toml"
_MSI_PYTHON = Path(r"C:\Program Files\Freefall\brain\python\python.exe")
FREEFALL_PYTHON = _MSI_PYTHON if _MSI_PYTHON.is_file() else Path(sys.executable)
_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_REG_NAME = "FreefallShell"

KOKORO_VOICES: tuple[str, ...] = (
    "af_heart",
    "af_bella",
    "af_sarah",
    "af_nicole",
    "am_adam",
    "am_michael",
    "bf_emma",
    "bm_george",
)


def normalize_ollama_url(raw: str | None) -> str:
    """Normalize an Ollama host/IP/URL (e.g. '192.168.0.2' or '.../v1/') to 'http://host:port'."""
    from urllib.parse import urlsplit

    s = (raw or "").strip()
    if not s:
        s = (os.environ.get("OLLAMA_HOST") or "").strip()
    if not s:
        return "http://127.0.0.1:11434"
    s = s.rstrip("/")
    if s.lower().endswith("/v1"):
        s = s[:-3].rstrip("/")
    if "://" not in s:
        s = f"http://{s}"
    parts = urlsplit(s)
    scheme = parts.scheme.lower() if parts.scheme else "http"
    host = parts.hostname or "127.0.0.1"
    if host == "0.0.0.0":
        host = "127.0.0.1"
    port = parts.port or 11434
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"{scheme}://{host_fmt}:{port}"


def is_loopback_url(url: str) -> bool:
    """True when `url` points at a local loopback address."""
    from urllib.parse import urlsplit

    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def get_ollama_base_url(settings: "AppSettings | None" = None) -> str:
    """Return normalized Ollama server base URL from settings (or current settings.json)."""
    s = settings if settings is not None else load_settings()
    return normalize_ollama_url(getattr(s, "ollama_url", ""))


def list_ollama_models(base_url: str | None = None, timeout: float = 1.5) -> list[str]:
    """Query Ollama /api/tags and return deduplicated installed model names in order."""
    import urllib.request

    resolved = normalize_ollama_url(base_url) if base_url else get_ollama_base_url()
    url = f"{resolved}/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        models = data.get("models") or []
        out: list[str] = []
        seen: set[str] = set()
        for m in models:
            if not isinstance(m, dict):
                continue
            name = str(m.get("name") or "").strip()
            if name and name not in seen:
                seen.add(name)
                out.append(name)
        return out
    except Exception:
        return []


@dataclass
class AppSettings:
    # General & UI
    default_mode: str = "live"  # live | planner | dry-run
    hotkey: str = "Ctrl+Alt+Space"
    push_to_talk: bool = False
    show_transcript: bool = True
    show_live_log: bool = True
    show_preview: bool = True
    panel_collapsed: bool = False
    use_uia: bool = True
    instant_commands: bool = True
    start_on_login: bool = False

    # Models
    provider: str = "gemini:gemini-4-hydrogen"
    ollama_url: str = "http://127.0.0.1:11434"
    live_model: str = "gemini-4-live"
    grounder: str = "gemini:gemini-3.5-flash-lite"
    max_turns: int = 20
    max_tokens: int = 2048
    max_seconds: float = 300.0
    app_response_timeout_s: float = 0.5

    # Capture
    display: int = 1  # 0 = display under cursor, 1..N = monitor index
    max_edge: int = 1024
    fps: float = 6.0
    jpeg_quality: int = 68
    change_threshold: float = 1.5

    # Voice & Audio
    voice_backend: str = "local-whisper"  # local-whisper | gemini-live
    stt_model: str = "large-v3-turbo"  # large-v3-turbo | distil-large-v3 | base.en
    local_chat_enabled: bool = True
    local_tts_voice: str = "af_heart"
    voice_enabled: bool = True
    live_silence_ms: int = 450
    mic_silence_gate: bool = True
    pause_idle_frames: bool = True
    live_idle_timeout_min: int = 5
    stt_language: str = ""
    input_device: str = ""
    output_device: str = ""

    # Safety & Overlay
    confirm_destructive: bool = False
    mcp_drive_consent: bool = True
    risk_threshold: float = 0.6
    proactive_ask: bool = True
    app_notes: bool = True
    memory_enabled: bool = True
    overlay_enabled: bool = True
    screen_callouts_enabled: bool = True
    show_click_trail: bool = True
    accent_color: str = "#6366F1"
    draw_duration_s: float = 6.5


def load_settings() -> AppSettings:
    defaults = AppSettings()
    if SETTINGS_PATH.is_file():
        try:
            raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key, val in raw.items():
                    if hasattr(defaults, key):
                        setattr(defaults, key, val)
        except Exception:
            pass
    return defaults


def save_settings(settings: AppSettings) -> None:
    GUI_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    write_freefall_toml(settings)


def write_freefall_toml(settings: AppSettings) -> Path:
    """Write Freefall TOML config consumed by freefall.cli run --config."""
    GUI_DIR.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    runs_escaped = str(RUNS_DIR).replace("\\", "\\\\")
    lang_escaped = str(settings.stt_language or "").replace('"', "")
    ollama_v1 = f"{get_ollama_base_url(settings)}/v1"
    toml_text = (
        f"max_turns = {int(settings.max_turns)}\n"
        f"max_tokens = {int(settings.max_tokens)}\n"
        f"max_seconds = {float(settings.max_seconds):.1f}\n"
        f"display = {int(settings.display)}\n"
        f"max_edge = {int(settings.max_edge)}\n"
        f"fps = {float(settings.fps):.1f}\n"
        f"jpeg_quality = {int(settings.jpeg_quality)}\n"
        f"change_threshold = {float(settings.change_threshold):.2f}\n"
        f"app_response_timeout_s = {float(settings.app_response_timeout_s):.2f}\n"
        f"confirmations = {'true' if settings.confirm_destructive else 'false'}\n"
        f"risk_threshold = {float(settings.risk_threshold):.2f}\n"
        f'stt_language = "{lang_escaped}"\n'
        f"live_silence_ms = {int(settings.live_silence_ms)}\n"
        f"app_notes = {'true' if settings.app_notes else 'false'}\n"
        f'runs_dir = "{runs_escaped}"\n'
        f"\n[base_urls]\n"
        f'ollama = "{ollama_v1}"\n'
    )
    FREEFALL_TOML_PATH.write_text(toml_text, encoding="utf-8")
    return FREEFALL_TOML_PATH


def list_audio_devices() -> tuple[list[str], list[str]]:
    """Return unique (input_device_names, output_device_names) without failing if PortAudio complains."""
    try:
        import sounddevice as sd

        inputs: list[str] = []
        outputs: list[str] = []
        for dev in sd.query_devices():
            name = str(dev.get("name") or "").strip()
            if not name:
                continue
            if int(dev.get("max_input_channels") or 0) > 0 and name not in inputs:
                inputs.append(name)
            if int(dev.get("max_output_channels") or 0) > 0 and name not in outputs:
                outputs.append(name)
        return inputs, outputs
    except Exception:
        return [], []


def resolve_audio_device(name: str, is_input: bool) -> int | None:
    """Resolve a saved device name back to a sounddevice index, or None for system default."""
    clean = (name or "").strip()
    if not clean:
        return None
    try:
        import sounddevice as sd

        key = "max_input_channels" if is_input else "max_output_channels"
        for idx, dev in enumerate(sd.query_devices()):
            if int(dev.get(key) or 0) > 0 and str(dev.get("name") or "").strip() == clean:
                return idx
    except Exception:
        pass
    return None


def get_gemini_api_key() -> str:
    """Read GEMINI_API_KEY from process or Windows User environment; never log or print it."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_key:
            val, _ = winreg.QueryValueEx(reg_key, "GEMINI_API_KEY")
            if isinstance(val, str) and val.strip():
                os.environ["GEMINI_API_KEY"] = val.strip()
                return val.strip()
    except Exception:
        pass
    return ""


def sync_start_on_login(enabled: bool) -> bool:
    """Register or remove HKCU Run entry to start Freefall minimized to tray at login."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH) as key:
            if not enabled:
                try:
                    winreg.DeleteValue(key, _RUN_REG_NAME)
                except FileNotFoundError:
                    pass
                return True
            exe = Path(sys.executable)
            pyw = exe.with_name("pythonw.exe")
            runner_exe = str(pyw if pyw.is_file() else exe)
            pkg = GUI_DIR.name
            root = str(FREEFALL_ROOT)
            cmd = f'"{runner_exe}" -B -c "import sys; sys.path.insert(0, r\'{root}\'); from {pkg}.app import main; sys.exit(main([\'--minimized\']))"'
            winreg.SetValueEx(key, _RUN_REG_NAME, 0, winreg.REG_SZ, cmd)
            return True
    except Exception:
        return False
