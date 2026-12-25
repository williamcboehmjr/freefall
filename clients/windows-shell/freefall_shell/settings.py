"""Persistent settings, Freefall TOML config generation, audio enumeration, and safe API key lookup."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

GUI_DIR = Path(__file__).resolve().parent
FREEFALL_ROOT = GUI_DIR.parent
_ENV_DATA_DIR = os.environ.get("FREEFALL_SHELL_DATA_DIR", "").strip()
DATA_DIR = Path(_ENV_DATA_DIR).expanduser() if _ENV_DATA_DIR else GUI_DIR
RUNS_DIR = (DATA_DIR / "runs") if _ENV_DATA_DIR else (FREEFALL_ROOT / "runs")
SETTINGS_PATH = DATA_DIR / "settings.json"
FREEFALL_TOML_PATH = DATA_DIR / "freefall.toml"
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


def get_ollama_base_url(base_url: str | None = None) -> str:
    """Resolve the Ollama server base URL (without trailing /v1), honoring settings and env."""
    raw = (base_url or "").strip()
    if not raw:
        raw = (os.environ.get("FREEFALL_OLLAMA_BASE_URL") or os.environ.get("OLLAMA_HOST") or "").strip()
    if not raw and SETTINGS_PATH.is_file():
        try:
            saved = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                raw = str(saved.get("ollama_base_url") or "").strip()
        except Exception:
            pass
    if not raw:
        raw = "http://127.0.0.1:11434"
    if "://" not in raw:
        raw = f"http://{raw}"
    raw = raw.rstrip("/")
    if raw.lower().endswith("/v1"):
        raw = raw[:-3].rstrip("/")
    return raw


def apply_ollama_env(base_url: str | None = None, env: dict[str, str] | None = None) -> str:
    """Populate FREEFALL_OLLAMA_BASE_URL (and cleartext opt-in for LAN http://) in env."""
    from urllib.parse import urlsplit

    target = os.environ if env is None else env
    base = get_ollama_base_url(base_url)
    target["FREEFALL_OLLAMA_BASE_URL"] = f"{base}/v1"
    parts = urlsplit(base)
    host = (parts.hostname or "").lower()
    if parts.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        target["FREEFALL_ALLOW_CLEARTEXT_BASE_URL"] = "1"
    return base


def list_ollama_models(base_url: str | None = None, timeout: float = 1.5) -> list[str]:
    """Query Ollama /api/tags and return deduplicated installed model names in order."""
    import urllib.request

    resolved = get_ollama_base_url(base_url)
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
    panel_collapsed: bool = True
    use_uia: bool = True
    instant_commands: bool = True
    hybrid_mode: bool = True
    start_on_login: bool = False

    # Models
    provider: str = "ollama:qwen3.5:9b"
    live_model: str = "gemini-live-1"
    grounder: str = "sensenova:decision-4b"
    ollama_base_url: str = "http://127.0.0.1:11434"
    sensenova_enabled: bool = True
    sensenova_url: str = ""
    sensenova_bin: str = ""
    sensenova_model: str = ""
    sensenova_mmproj: str = ""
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
    voice_backend: str = "gemini-live"  # gemini-live | local-whisper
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

    # Updates
    auto_check_updates: bool = True
    update_repo: str = "williamcboehmjr/freefall"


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
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    write_freefall_toml(settings)


def write_freefall_toml(settings: AppSettings) -> Path:
    """Write Freefall TOML config consumed by freefall.cli run --config."""
    FREEFALL_TOML_PATH.parent.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    runs_escaped = str(RUNS_DIR).replace("\\", "\\\\")
    lang_escaped = str(settings.stt_language or "").replace('"', "")
    ollama_v1 = f"{get_ollama_base_url(getattr(settings, 'ollama_base_url', ''))}/v1".replace('"', "")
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
    """Read GEMINI_API_KEY from process env, Windows Registry, or macOS Keychain; never log or print it."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_key:
                val, _ = winreg.QueryValueEx(reg_key, "GEMINI_API_KEY")
                if isinstance(val, str) and val.strip():
                    os.environ["GEMINI_API_KEY"] = val.strip()
                    return val.strip()
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            import subprocess

            res = subprocess.run(
                ["security", "find-generic-password", "-s", "ai.freefall.shell", "-a", "GEMINI_API_KEY", "-w"],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if res.returncode == 0 and res.stdout.strip():
                val = res.stdout.strip()
                os.environ["GEMINI_API_KEY"] = val
                return val
        except Exception:
            pass
    return ""


def save_gemini_api_key(api_key: str) -> tuple[bool, str]:
    """Store GEMINI_API_KEY in process env + OS secure storage (Keychain on macOS, HKCU Env on Windows)."""
    val = (api_key or "").strip()
    if not val:
        return False, "API key is empty"
    os.environ["GEMINI_API_KEY"] = val
    if sys.platform == "darwin":
        try:
            import subprocess

            subprocess.run(
                ["security", "delete-generic-password", "-s", "ai.freefall.shell", "-a", "GEMINI_API_KEY"],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            res = subprocess.run(
                [
                    "security",
                    "add-generic-password",
                    "-s",
                    "ai.freefall.shell",
                    "-a",
                    "GEMINI_API_KEY",
                    "-T",
                    "/usr/bin/security",
                    "-w",
                    val,
                ],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            if res.returncode == 0:
                return True, "Saved to macOS Keychain"
            return True, "Active for this session (Keychain save skipped)"
        except Exception:
            return True, "Active for this session"
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_key:
                winreg.SetValueEx(reg_key, "GEMINI_API_KEY", 0, winreg.REG_SZ, val)
            return True, "Saved to Windows User Environment"
        except Exception:
            return True, "Active for this session"
    return True, "Active for this session"


def sync_start_on_login(enabled: bool) -> bool:
    """Register or remove login startup entry (HKCU Run on Windows, LaunchAgent plist on macOS)."""
    if sys.platform == "darwin":
        try:
            import plistlib

            plist_dir = Path.home() / "Library" / "LaunchAgents"
            plist_path = plist_dir / "ai.freefall.shell.plist"
            if not enabled:
                if plist_path.exists():
                    plist_path.unlink()
                return True
            plist_dir.mkdir(parents=True, exist_ok=True)
            bundle_env = os.environ.get("FREEFALL_APP_BUNDLE", "").strip()
            bundle_bin = (
                Path(bundle_env).resolve() / "Contents" / "MacOS" / "Freefall"
                if bundle_env
                else Path("/Applications/Freefall.app/Contents/MacOS/Freefall")
            )
            if bundle_env or str(GUI_DIR).startswith("/Applications/Freefall.app"):
                prog_args = [str(bundle_bin), "--minimized"]
            else:
                pkg = GUI_DIR.name
                root = str(FREEFALL_ROOT)
                prog_args = [
                    str(sys.executable),
                    "-B",
                    "-c",
                    f"import sys; sys.path.insert(0, {root!r}); from {pkg}.app import main; sys.exit(main(['--minimized']))",
                ]
            payload = {
                "Label": "ai.freefall.shell",
                "ProgramArguments": prog_args,
                "RunAtLoad": True,
                "KeepAlive": False,
            }
            with plist_path.open("wb") as fh:
                plistlib.dump(payload, fh)
            return True
        except Exception:
            return False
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
