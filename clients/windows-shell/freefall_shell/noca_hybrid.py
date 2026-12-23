"""NOCA x Freefall Hybrid Orchestrator: Planner / Browser / Terminal / Computer / Evidence Assessor.

Absorbs NVIDIA/NOCA's core reliability controls inside deterministic Python code outside the LLM:
  - Strict step ledger (compact summary passed to downstream steps, never raw tracebacks/dumps)
  - Role separation: Planner proposes typed steps; profile Controllers execute; Assessor verifies evidence
  - Observation-bound / deterministic execution profiles:
      * browser  : Direct URL open + Chrome/Safari AppleScript tab control with URL/title verification
      * terminal : Safe allowlisted read-only shell/file tools & native app launching (no shell=True)
      * computer : Freefall's Quartz/AX + vision loop (lean prompt, fixed frame scaling, TOCTOU guard)
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import quote_plus, urlsplit

import httpx

from .platform_utils import subprocess_creation_flags
from .settings import RUNS_DIR, get_gemini_api_key, get_ollama_base_url, list_ollama_models
from . import win_open as _win_open
from .win_open import _normalize_url_target, foreground_display, open_target_with_hwnd

Profile = Literal["browser", "terminal", "computer"]

_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_PLANNER_MODEL = "gemini-3.5-flash-lite"
_GEMINI_429_UNTIL: float = 0.0
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)


_OLLAMA_PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array",
            "minItems": 1,
            "maxItems": 5,
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "profile": {"type": "string", "enum": ["browser", "terminal", "computer"]},
                    "action": {
                        "type": "string",
                        "enum": [
                            "open_url",
                            "search_web",
                            "list_tabs",
                            "switch_tab",
                            "read_tab",
                            "open_app",
                            "list_dir",
                            "read_file",
                            "run_safe_cmd",
                            "gui_step",
                        ],
                    },
                    "url": {"type": "string"},
                    "browser": {"type": "string"},
                    "query": {"type": "string"},
                    "engine": {"type": "string"},
                    "name": {"type": "string"},
                    "path": {"type": "string"},
                    "cmd": {"type": "string"},
                    "instruction": {"type": "string"},
                    "verify": {"type": "string"},
                },
                "required": ["title", "profile", "action", "verify"],
            },
        }
    },
    "required": ["steps"],
}


def _strip_think_tags(text: str) -> str:
    return _THINK_BLOCK_RE.sub("", text or "").strip()


def _extract_step_list(parsed: Any) -> list[Any] | None:
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        for key in ("steps", "plan", "tasks"):
            val = parsed.get(key)
            if isinstance(val, list):
                return val
        if "action" in parsed:
            return [parsed]
    return None

_CHROMIUM_APPS = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "chromium": "Google Chrome",
    "brave": "Brave Browser",
    "brave browser": "Brave Browser",
    "arc": "Arc",
    "edge": "Microsoft Edge",
    "microsoft edge": "Microsoft Edge",
}

_SAFARI_ALIASES = {"safari"}

_BLOCKED_PATH_TOKENS = (
    "mcp_token",
    ".ssh",
    ".aws",
    "keychain",
    ".env",
    "id_rsa",
    "id_ed25519",
    "credentials",
    "secret",
)

_BLOCKED_SHELL_TOKENS = (";", "&&", "||", "|", "`", "$(", ">", "<", "\n", "\r")

_SAFE_COMMANDS_POSIX = frozenset(
    {
        "ls",
        "pwd",
        "date",
        "uname",
        "sw_vers",
        "df",
        "du",
        "which",
        "whoami",
        "hostname",
        "wc",
        "head",
        "tail",
        "stat",
        "uptime",
        "ps",
        "find",
    }
)
_SAFE_COMMANDS_WIN = frozenset(
    {
        "where",
        "whoami",
        "hostname",
        "tasklist",
        "ipconfig",
        "systeminfo",
        "findstr",
        "tree",
    }
)
_SAFE_COMMANDS = _SAFE_COMMANDS_POSIX


def _safe_commands_for_platform() -> frozenset[str]:
    return _SAFE_COMMANDS_WIN if sys.platform == "win32" else _SAFE_COMMANDS_POSIX

_EXTRA_INTENT_RE = re.compile(
    r"\b(?:and\s+(?:then\s+)?(?:click|type|search|find|read|check|scroll|login|log\s+in|sign\s+in|"
    r"fill|submit|press|send|reply|download|upload|screenshot|summarize|tell\s+me|what|report|close|"
    r"minimize|maximize|switch|create|write|copy|paste|select)|then\s+|after\s+that|,\s*(?:and\s+)?(?:click|search|read|type|find|tell|check|scroll))\b",
    re.I,
)


@dataclass
class StepSpec:
    id: int
    title: str
    profile: Profile
    action: str
    args: dict[str, Any] = field(default_factory=dict)
    verify: str = ""


@dataclass
class StepEvidence:
    step_id: int
    profile: str
    ok: bool
    summary: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class HybridResult:
    status: Literal["succeeded", "failed", "stopped"]
    summary: str
    steps: list[StepSpec]
    evidence: list[StepEvidence]
    duration_s: float
    log_path: str = ""


class CompactStepLedger:
    """Compact cross-step state ledger (mirrors NOCA's inter-step ledger; <150 tokens)."""

    def __init__(self) -> None:
        self._entries: list[str] = []

    def add(self, step: StepSpec, ev: StepEvidence) -> None:
        mark = "OK" if ev.ok else "FAIL"
        brief = (ev.summary or "").replace("\n", " ").strip()[:180]
        self._entries.append(f"#{step.id} [{step.profile}:{step.action} {mark}] {brief}")

    def render(self, max_chars: int = 600) -> str:
        if not self._entries:
            return ""
        text = "Completed steps:\n" + "\n".join(self._entries[-6:])
        return text[:max_chars]


def _escape_applescript(val: str) -> str:
    return str(val or "").replace("\\", "\\\\").replace('"', '\\"')


def _run_osascript(script: str, timeout: float = 8.0) -> tuple[bool, str]:
    try:
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = (res.stdout or "").strip()
        err = (res.stderr or "").strip()
        return res.returncode == 0, (out if res.returncode == 0 else err or out)
    except Exception as exc:
        return False, str(exc)


def _extract_host(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


_BROWSER_TERMS: dict[str, tuple[str, ...]] = {
    "Google Chrome": ("chrome", "google chrome"),
    "Microsoft Edge": ("msedge", "microsoft edge", "edge"),
    "Brave Browser": ("brave", "brave browser"),
    "Arc": ("arc",),
    "Firefox": ("firefox", "mozilla firefox"),
}
_BROWSER_EXES: dict[str, str] = {
    "Google Chrome": "chrome.exe",
    "Microsoft Edge": "msedge.exe",
    "Brave Browser": "brave.exe",
    "Firefox": "firefox.exe",
}


def _resolve_browser_name(raw: str | None) -> str:
    clean = (raw or "").strip().lower()
    if clean in _SAFARI_ALIASES:
        return "Safari"
    if clean in ("firefox", "mozilla firefox"):
        return "Firefox"
    if clean in _CHROMIUM_APPS:
        return _CHROMIUM_APPS[clean]
    return "Google Chrome"


def _win_browser_uia(browser: str, mode: str = "read", query: str = "", timeout_s: float = 1.5) -> dict[str, Any]:
    """Query Windows UIA on a browser window (address bar URL / tabs / switch tab) with strict timeout."""
    if sys.platform != "win32":
        return {}
    terms = _BROWSER_TERMS.get(browser, ("chrome", "google chrome"))
    hwnd, title = _win_open.find_browser_hwnd(terms)
    if not hwnd:
        fg_hwnd, fg_title, _ = foreground_display()
        if fg_hwnd:
            hwnd, title = fg_hwnd, fg_title
    if not hwnd:
        return {}
    box: dict[str, Any] = {"hwnd": hwnd, "title": title}

    def _worker() -> None:
        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
            try:
                mod = comtypes.client.GetModule("UIAutomationCore.dll")
                uia = comtypes.client.CreateObject(mod.CUIAutomation, interface=mod.IUIAutomation)
                root = uia.ElementFromHandle(hwnd)
                if root is None:
                    return
                if mode == "read":
                    cond = uia.CreatePropertyCondition(mod.UIA_ControlTypePropertyId, 50004)
                    arr = root.FindAll(mod.TreeScope_Subtree, cond)
                    if arr is not None:
                        fallback_url = ""
                        for i in range(min(int(arr.Length), 40)):
                            el = arr.GetElement(i)
                            try:
                                name = str(el.CurrentName or "").lower()
                                vp = el.GetCurrentPropertyValue(mod.UIA_ValueValuePropertyId)
                                val = str(vp).strip() if isinstance(vp, str) else ""
                            except Exception:
                                continue
                            if not val:
                                continue
                            if "address" in name or "search or enter" in name:
                                norm = _normalize_url_target(val)
                                if norm:
                                    box["url"] = norm
                                    return
                            elif not fallback_url:
                                norm = _normalize_url_target(val)
                                if norm:
                                    fallback_url = norm
                        if fallback_url:
                            box["url"] = fallback_url
                elif mode in ("list", "switch"):
                    cond = uia.CreatePropertyCondition(mod.UIA_ControlTypePropertyId, 50019)
                    arr = root.FindAll(mod.TreeScope_Subtree, cond)
                    tabs: list[dict[str, str]] = []
                    q = (query or "").strip().lower()
                    if arr is not None:
                        for i in range(min(int(arr.Length), 80)):
                            el = arr.GetElement(i)
                            try:
                                tname = str(el.CurrentName or "").strip()
                            except Exception:
                                continue
                            if not tname:
                                continue
                            tabs.append({"ref": f"win:{i + 1}", "title": tname, "url": ""})
                            if mode == "switch" and q and q in tname.lower() and "matched" not in box:
                                switched = False
                                try:
                                    pat = el.GetCurrentPattern(mod.UIA_SelectionItemPatternId)
                                    if pat is not None:
                                        sel = pat.QueryInterface(mod.IUIAutomationSelectionItemPattern)
                                        sel.Select()
                                        switched = True
                                except Exception:
                                    pass
                                if not switched:
                                    try:
                                        pat = el.GetCurrentPattern(mod.UIA_InvokePatternId)
                                        if pat is not None:
                                            inv = pat.QueryInterface(mod.IUIAutomationInvokePattern)
                                            inv.Invoke()
                                            switched = True
                                    except Exception:
                                        pass
                                if switched:
                                    try:
                                        _win_open._bring_to_front(hwnd)
                                    except Exception:
                                        pass
                                    box["matched"] = {"ref": f"win:{i + 1}", "title": tname, "url": ""}
                    box["tabs"] = tabs
            finally:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass
        except Exception:
            pass

    th = threading.Thread(target=_worker, name="FreefallWinBrowserUIA", daemon=True)
    th.start()
    th.join(timeout=timeout_s)
    return box


def _is_path_blocked(path_str: str) -> str | None:
    low = str(path_str or "").lower()
    for tok in _BLOCKED_PATH_TOKENS:
        if tok in low:
            return f"blocked sensitive path token '{tok}'"
    return None


class BrowserController:
    """NOCA browser_use profile: deterministic URL navigation & tab inspection."""

    def __init__(self) -> None:
        self._last_opened_url: str = ""
        self._last_opened_browser: str = "Google Chrome"

    def _active_tab_info_mac(self, browser: str) -> tuple[str, str]:
        b = _escape_applescript(browser)
        if browser == "Safari":
            script = (
                f'tell application "{b}"\n'
                '  if (count of windows) is 0 then return ""\n'
                '  set u to URL of current tab of front window\n'
                '  set t to name of current tab of front window\n'
                '  return u & "\t" & t\n'
                "end tell"
            )
        else:
            script = (
                f'tell application "{b}"\n'
                '  if (count of windows) is 0 then return ""\n'
                '  set u to URL of active tab of front window\n'
                '  set t to title of active tab of front window\n'
                '  return u & "\t" & t\n'
                "end tell"
            )
        ok, out = _run_osascript(script, timeout=5.0)
        if not ok or "\t" not in out:
            return "", out if ok else ""
        url, title = out.split("\t", 1)
        return url.strip(), title.strip()

    def open_url(self, step_id: int, url: str, browser: str = "Google Chrome", wait_s: float = 4.5) -> StepEvidence:
        norm = _normalize_url_target(url)
        if norm is None:
            return StepEvidence(step_id, "browser", False, f"Invalid URL: {url}", {"url": url})
        target_browser = _resolve_browser_name(browser)
        want_host = _extract_host(norm)

        if sys.platform != "darwin":
            exe_name = _BROWSER_EXES.get(target_browser, "")
            exe_path = ""
            if exe_name:
                try:
                    exe_path = _win_open._find_app_path_exe(exe_name) or ""
                except Exception:
                    exe_path = ""
                if not exe_path:
                    exe_path = shutil.which(exe_name) or ""
            hwnd = 0
            if exe_path:
                try:
                    subprocess.Popen(
                        [exe_path, norm],
                        close_fds=True,
                        creationflags=subprocess_creation_flags(),
                    )
                    ok, msg = True, f"launched {Path(exe_path).name}"
                    time.sleep(1.5)
                    hwnd, _title = _win_open.find_browser_hwnd(_BROWSER_TERMS.get(target_browser, ("chrome",)))
                    if hwnd:
                        try:
                            _win_open._bring_to_front(hwnd)
                        except Exception:
                            pass
                except Exception as exc:
                    ok, msg, hwnd = open_target_with_hwnd(norm)
                    if not ok:
                        msg = f"{exc}; {msg}"
                    time.sleep(1.5)
            else:
                ok, msg, hwnd = open_target_with_hwnd(norm)
                time.sleep(1.5)

            if ok:
                self._last_opened_url = norm
                self._last_opened_browser = target_browser
            uia_info = _win_browser_uia(target_browser, mode="read") if ok else {}
            fg_hwnd, fg_title, _ = foreground_display()
            active_url = str(uia_info.get("url") or norm)
            active_title = str(uia_info.get("title") or fg_title or "")
            final_hwnd = int(uia_info.get("hwnd") or hwnd or fg_hwnd or 0)
            label = f"{active_title} ({active_url})" if active_title else active_url
            return StepEvidence(
                step_id,
                "browser",
                bool(ok),
                f"Opened {label} in {target_browser} ({msg})" if ok else f"Failed to open {norm}: {msg}",
                {
                    "browser": target_browser,
                    "requested_url": norm,
                    "url": active_url,
                    "title": active_title,
                    "host_matched": bool(ok),
                    "hwnd": final_hwnd,
                },
            )

        b_esc = _escape_applescript(target_browser)
        u_esc = _escape_applescript(norm)
        # Only reuse an existing tab when host AND non-trivial path match (and not a search query).
        want_path = (urlsplit(norm).path or "").rstrip("/").lower()
        is_search_like = ("?q=" in norm.lower()) or ("&q=" in norm.lower()) or ("?search_query=" in norm.lower())
        if is_search_like:
            reuse_clause = "    set foundIdx to 0\n"
        elif want_path:
            reuse_clause = (
                "    set foundIdx to 0\n"
                "    repeat with ti from 1 to (count of tabs of targetWin)\n"
                "      set tabU to URL of tab ti of targetWin\n"
                f'      if (tabU contains "{_escape_applescript(want_host)}") and (tabU contains "{_escape_applescript(want_path)}") then\n'
                "        set foundIdx to ti\n"
                "        exit repeat\n"
                "      end if\n"
                "    end repeat\n"
            )
        else:
            reuse_clause = (
                "    set foundIdx to 0\n"
                "    repeat with ti from 1 to (count of tabs of targetWin)\n"
                f'      if (URL of tab ti of targetWin) contains "{_escape_applescript(want_host)}" then\n'
                "        set foundIdx to ti\n"
                "        exit repeat\n"
                "      end if\n"
                "    end repeat\n"
            )
        if target_browser == "Safari":
            script = (
                f'tell application "{b_esc}"\n'
                "  activate\n"
                "  if (count of windows) is 0 then\n"
                f'    make new document with properties {{URL:"{u_esc}"}}\n'
                "  else\n"
                f'    set URL of current tab of front window to "{u_esc}"\n'
                "  end if\n"
                "end tell"
            )
        else:
            # Avoid single-tab PWA app windows (e.g. Messenger); find or create a normal browser window and bring it forward.
            script = (
                f'tell application "{b_esc}"\n'
                "  activate\n"
                "  set targetWin to missing value\n"
                "  repeat with w in windows\n"
                "    try\n"
                '      if (mode of w) is "normal" and (count of tabs of w) > 0 then\n'
                '        set curU to URL of active tab of w\n'
                '        if curU does not start with "chrome-extension://" and curU does not contain "facebook.com/messages" and curU does not contain "messages.google.com" then\n'
                "          set targetWin to w\n"
                "          exit repeat\n"
                "        end if\n"
                "      end if\n"
                "    end try\n"
                "  end repeat\n"
                "  if targetWin is missing value then\n"
                "    set targetWin to make new window\n"
                f'    set URL of active tab of targetWin to "{u_esc}"\n'
                "  else\n"
                f"{reuse_clause}"
                "    if foundIdx > 0 then\n"
                "      set active tab index of targetWin to foundIdx\n"
                "    else\n"
                f'      make new tab at end of tabs of targetWin with properties {{URL:"{u_esc}"}}\n'
                "      set active tab index of targetWin to (count of tabs of targetWin)\n"
                "    end if\n"
                "  end if\n"
                "  set index of targetWin to 1\n"
                '  return (URL of active tab of targetWin) & "\t" & (title of active tab of targetWin)\n'
                "end tell"
            )

        ok, out = _run_osascript(script, timeout=8.0)
        used_fallback = False
        if not ok:
            used_fallback = True
            try:
                subprocess.Popen(["open", "-a", target_browser, norm])
            except Exception:
                subprocess.Popen(["open", norm])

        def _url_matches(cand: str) -> bool:
            cl = (cand or "").lower()
            if not cl:
                return False
            if is_search_like:
                q_part = norm.split("?", 1)[1].lower()
                return bool(want_host and want_host in _extract_host(cand) and q_part in cl)
            if want_path:
                return bool(want_host and (want_host in _extract_host(cand) or want_host in cl) and want_path in cl)
            return bool(want_host and (want_host in _extract_host(cand) or want_host in cl))

        def _find_matching_tab_mac() -> tuple[str, str, bool]:
            # Check active tab of front window first, then scan all windows for the target host/query
            u, t = self._active_tab_info_mac(target_browser)
            if _url_matches(u):
                return u, t, True
            listed = self.list_tabs(step_id, target_browser)
            if listed.ok:
                for tb in listed.evidence.get("tabs") or []:
                    tu = str(tb.get("url") or "")
                    tt = str(tb.get("title") or "")
                    if _url_matches(tu):
                        return tu, tt, True
            return u, t, False

        deadline = time.time() + max(1.0, wait_s)
        final_url, final_title, matched = "", "", False
        if ok and "\t" in out:
            u0, t0 = out.split("\t", 1)
            final_url, final_title = u0.strip(), t0.strip()
            if _url_matches(final_url):
                matched = True
        while time.time() < deadline:
            cur_url, cur_title, cur_match = _find_matching_tab_mac()
            if cur_match:
                final_url, final_title, matched = cur_url, cur_title, True
                if not final_title or final_title == final_url:
                    time.sleep(0.5)
                    u2, t2, m2 = _find_matching_tab_mac()
                    if m2:
                        final_url, final_title = u2, t2
                break
            elif cur_url and not final_url:
                final_url, final_title = cur_url, cur_title
            time.sleep(0.35)

        if not matched:
            return StepEvidence(
                step_id,
                "browser",
                False,
                f"Could not verify {want_host or norm} opened in {target_browser} (active: {final_url or 'none'})",
                {
                    "browser": target_browser,
                    "requested_url": norm,
                    "url": final_url,
                    "title": final_title,
                    "host_matched": False,
                    "fallback": used_fallback,
                },
            )
        label = f"{final_title} ({final_url})" if final_title else final_url
        return StepEvidence(
            step_id,
            "browser",
            True,
            f"Opened {label} in {target_browser}",
            {
                "browser": target_browser,
                "requested_url": norm,
                "url": final_url,
                "title": final_title,
                "host_matched": True,
                "fallback": used_fallback,
            },
        )

    def search_web(
        self,
        step_id: int,
        query: str,
        engine: str = "google",
        browser: str = "Google Chrome",
    ) -> StepEvidence:
        q = str(query or "").strip().strip('"').strip("'")
        if not q:
            return StepEvidence(step_id, "browser", False, "Empty search query", {})
        enc = quote_plus(q)
        eng = (engine or "google").strip().lower()
        url_map = {
            "google": f"https://www.google.com/search?q={enc}",
            "duckduckgo": f"https://duckduckgo.com/?q={enc}",
            "ddg": f"https://duckduckgo.com/?q={enc}",
            "bing": f"https://www.bing.com/search?q={enc}",
            "youtube": f"https://www.youtube.com/results?search_query={enc}",
        }
        search_url = url_map.get(eng, url_map["google"])
        return self.open_url(step_id, search_url, browser=browser, wait_s=5.0)

    def list_tabs(self, step_id: int, browser: str = "Google Chrome") -> StepEvidence:
        target_browser = _resolve_browser_name(browser)
        if sys.platform != "darwin":
            info = _win_browser_uia(target_browser, mode="list")
            tabs = info.get("tabs") or []
            if tabs:
                summary = f"{len(tabs)} tabs in {target_browser}: " + "; ".join(t["title"][:40] for t in tabs[:6])
                return StepEvidence(step_id, "browser", True, summary, {"browser": target_browser, "tabs": tabs})
            return StepEvidence(
                step_id,
                "browser",
                False,
                f"No open tabs discovered via Windows UIA in {target_browser}.",
                {"browser": target_browser},
            )
        b_esc = _escape_applescript(target_browser)
        if target_browser == "Safari":
            script = (
                f'tell application "{b_esc}"\n'
                '  set out to ""\n'
                "  repeat with wi from 1 to (count of windows)\n"
                "    repeat with ti from 1 to (count of tabs of window wi)\n"
                "      set tb to tab ti of window wi\n"
                '      set out to out & wi & ":" & ti & "\t" & (name of tb) & "\t" & (URL of tb) & "\\n"\n'
                "    end repeat\n"
                "  end repeat\n"
                "  return out\n"
                "end tell"
            )
        else:
            script = (
                f'tell application "{b_esc}"\n'
                '  set out to ""\n'
                "  repeat with wi from 1 to (count of windows)\n"
                "    repeat with ti from 1 to (count of tabs of window wi)\n"
                "      set tb to tab ti of window wi\n"
                '      set out to out & wi & ":" & ti & "\t" & (title of tb) & "\t" & (URL of tb) & "\\n"\n'
                "    end repeat\n"
                "  end repeat\n"
                "  return out\n"
                "end tell"
            )
        ok, out = _run_osascript(script, timeout=8.0)
        if not ok:
            return StepEvidence(step_id, "browser", False, f"Failed to list tabs in {target_browser}: {out}", {})
        tabs: list[dict[str, str]] = []
        for line in out.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3:
                tabs.append({"ref": parts[0], "title": parts[1], "url": parts[2]})
        summary = (
            f"{len(tabs)} tabs in {target_browser}: "
            + "; ".join(f"{t['title'][:40]} ({_extract_host(t['url'])})" for t in tabs[:6])
            if tabs
            else f"No open tabs in {target_browser}."
        )
        return StepEvidence(step_id, "browser", True, summary, {"browser": target_browser, "tabs": tabs})

    def switch_tab(self, step_id: int, query: str, browser: str = "Google Chrome") -> StepEvidence:
        q = (query or "").strip().lower()
        target_browser = _resolve_browser_name(browser)
        if not q:
            return StepEvidence(step_id, "browser", False, f"Cannot switch tab for query '{query}'", {})
        if sys.platform != "darwin":
            info = _win_browser_uia(target_browser, mode="switch", query=q)
            matched = info.get("matched")
            if isinstance(matched, dict):
                return StepEvidence(
                    step_id,
                    "browser",
                    True,
                    f"Switched to {matched.get('title', '')} in {target_browser}",
                    {"browser": target_browser, **matched},
                )
            return StepEvidence(
                step_id,
                "browser",
                False,
                f"No tab matching '{query}' in {target_browser} via Windows UIA.",
                {"browser": target_browser, "query": query},
            )
        listed = self.list_tabs(step_id, target_browser)
        if not listed.ok:
            return listed
        tabs = listed.evidence.get("tabs") or []
        match = next((t for t in tabs if q in t["title"].lower() or q in t["url"].lower()), None)
        if match is None:
            return StepEvidence(step_id, "browser", False, f"No tab matching '{query}' in {target_browser}", {"query": query})
        wi, ti = match["ref"].split(":", 1)
        b_esc = _escape_applescript(target_browser)
        if target_browser == "Safari":
            script = (
                f'tell application "{b_esc}"\n'
                "  activate\n"
                f"  set index of window {int(wi)} to 1\n"
                f"  set current tab of window 1 to tab {int(ti)} of window 1\n"
                "end tell"
            )
        else:
            script = (
                f'tell application "{b_esc}"\n'
                "  activate\n"
                f"  set index of window {int(wi)} to 1\n"
                f"  set active tab index of window 1 to {int(ti)}\n"
                "end tell"
            )
        ok, out = _run_osascript(script, timeout=6.0)
        if not ok:
            return StepEvidence(step_id, "browser", False, f"Failed to switch tab: {out}", {})
        return StepEvidence(
            step_id,
            "browser",
            True,
            f"Switched to {match['title']} ({match['url']})",
            {"browser": target_browser, **match},
        )

    def read_tab(self, step_id: int, browser: str = "Google Chrome", max_chars: int = 2500) -> StepEvidence:
        target_browser = _resolve_browser_name(browser)
        if sys.platform != "darwin":
            info = _win_browser_uia(target_browser, mode="read")
            url = str(info.get("url") or self._last_opened_url or "").strip()
            title = str(info.get("title") or "").strip()
            if not title:
                _fg_hwnd, fg_title, _ = foreground_display()
                title = str(fg_title or "").strip()
            if not url and not title:
                return StepEvidence(step_id, "browser", False, f"No active tab detected in {target_browser}", {})
            summary = f"Active tab: {title} ({url})" if url else f"Active window: {title}"
            return StepEvidence(
                step_id,
                "browser",
                True,
                summary,
                {"browser": target_browser, "url": url, "title": title, "text_excerpt": ""},
            )
        url, title = self._active_tab_info_mac(target_browser)
        if not url and not title:
            return StepEvidence(step_id, "browser", False, f"No active tab in {target_browser}", {})
        text = ""
        b_esc = _escape_applescript(target_browser)
        if target_browser != "Safari":
            js_script = (
                f'tell application "{b_esc}" to execute active tab of front window '
                'javascript "document.body ? document.body.innerText.slice(0, 2500) : \'\'"'
            )
            ok, out = _run_osascript(js_script, timeout=5.0)
            if ok:
                text = out[:max_chars]
        summary = f"Active tab: {title} ({url})" + (f" — {text[:180].replace(chr(10), ' ')}" if text else "")
        return StepEvidence(
            step_id,
            "browser",
            True,
            summary,
            {"browser": target_browser, "url": url, "title": title, "text_excerpt": text},
        )


class TerminalController:
    """NOCA terminal_use profile: deterministic allowlisted read-only commands & app/file helpers."""

    def open_app(self, step_id: int, name: str) -> StepEvidence:
        target = str(name or "").strip()
        if not target:
            return StepEvidence(step_id, "terminal", False, "Empty app name", {})
        ok, detail, wid = open_target_with_hwnd(target)
        fg_wid, fg_title, _ = foreground_display()
        return StepEvidence(
            step_id,
            "terminal",
            bool(ok),
            detail if ok else f"Failed to open '{target}': {detail}",
            {"target": target, "window_id": wid or fg_wid, "foreground": fg_title},
        )

    def list_dir(self, step_id: int, path: str) -> StepEvidence:
        blocked = _is_path_blocked(path)
        if blocked:
            return StepEvidence(step_id, "terminal", False, f"Denied: {blocked}", {"path": path})
        p = Path(path or ".").expanduser()
        if not p.exists() or not p.is_dir():
            return StepEvidence(step_id, "terminal", False, f"Directory not found: {p}", {"path": str(p)})
        try:
            entries = sorted(e.name + ("/" if e.is_dir() else "") for e in p.iterdir())
            return StepEvidence(
                step_id,
                "terminal",
                True,
                f"{len(entries)} items in {p}: {', '.join(entries[:20])}",
                {"path": str(p), "count": len(entries), "entries": entries[:50]},
            )
        except Exception as exc:
            return StepEvidence(step_id, "terminal", False, f"list_dir error: {exc}", {"path": str(p)})

    def read_file(self, step_id: int, path: str, max_chars: int = 4000) -> StepEvidence:
        blocked = _is_path_blocked(path)
        if blocked:
            return StepEvidence(step_id, "terminal", False, f"Denied: {blocked}", {"path": path})
        p = Path(path or "").expanduser()
        if not p.exists() or not p.is_file():
            return StepEvidence(step_id, "terminal", False, f"File not found: {p}", {"path": str(p)})
        try:
            content = p.read_text(encoding="utf-8", errors="replace")[:max_chars]
            return StepEvidence(
                step_id,
                "terminal",
                True,
                f"Read {len(content)} chars from {p.name}",
                {"path": str(p), "content": content},
            )
        except Exception as exc:
            return StepEvidence(step_id, "terminal", False, f"read_file error: {exc}", {"path": str(p)})

    def run_safe_cmd(self, step_id: int, cmd: str, timeout: float = 10.0) -> StepEvidence:
        raw = str(cmd or "").strip()
        if not raw:
            return StepEvidence(step_id, "terminal", False, "Empty command", {})
        for tok in _BLOCKED_SHELL_TOKENS:
            if tok in raw:
                return StepEvidence(step_id, "terminal", False, f"Denied shell operator '{tok.strip()}'", {"cmd": raw})
        blocked = _is_path_blocked(raw)
        if blocked:
            return StepEvidence(step_id, "terminal", False, f"Denied: {blocked}", {"cmd": raw})
        is_win = sys.platform == "win32"
        try:
            argv = shlex.split(raw, posix=not is_win)
        except ValueError as exc:
            return StepEvidence(step_id, "terminal", False, f"Malformed command: {exc}", {"cmd": raw})
        if is_win:
            argv = [a.strip('"') for a in argv if a]
        else:
            argv = [str(Path(a).expanduser()) if a.startswith("~") else a for a in argv]
        allowed = _safe_commands_for_platform()
        exe_key = (argv[0].lower() if is_win else argv[0]) if argv else ""
        if not argv or exe_key not in allowed:
            exe = argv[0] if argv else ""
            return StepEvidence(
                step_id,
                "terminal",
                False,
                f"Denied command '{exe}' (not in read-only allowlist)",
                {"cmd": raw},
            )
        try:
            res = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                creationflags=subprocess_creation_flags(),
            )
            out = (res.stdout or "").strip()
            err = (res.stderr or "").strip()
            ok = res.returncode == 0
            excerpt = (out or err)[:300].replace("\n", " ")
            return StepEvidence(
                step_id,
                "terminal",
                ok,
                f"`{argv[0]}` exit={res.returncode}: {excerpt}",
                {"cmd": raw, "returncode": res.returncode, "stdout": out[:4000], "stderr": err[:1000]},
            )
        except Exception as exc:
            return StepEvidence(step_id, "terminal", False, f"Command error: {exc}", {"cmd": raw})


_SEARCH_WEB_RE = re.compile(
    r"^\s*(?:please\s+)?"
    r"(?:(?:open(?:\s+up)?|launch|focus|use)\s+(?P<b1>google\s+chrome|chrome|safari|brave(?:\s+browser)?|arc|microsoft\s+edge|edge)\s+(?:and\s+)?)?"
    r"(?:(?:go\s+to|open|visit)\s+(?:https?://(?:www\.)?)?(?P<e1>google|duckduckgo|bing|youtube)(?:\s+search|\.com)?\s+(?:and\s+)?)?"
    r"(?:search(?:\s+(?:on\s+)?(?P<e2>google|duckduckgo|bing|youtube))?\s+for\s+|google\s+)"
    r"(?P<query>.+?)"
    r"(?:\s+(?:and\s+(?:then\s+)?|,\s*(?:and\s+)?|then\s+)(?P<follow>(?:go\s+to|open|click|select|visit|read|tell|summarize)\s+.+))?"
    r"(?:\s+(?:in|on|with|using)\s+(?P<b2>google\s+chrome|chrome|safari|brave(?:\s+browser)?|arc|microsoft\s+edge|edge))?"
    r"[.!]?\s*$",
    re.I,
)
_BROWSER_OPEN_URL_RE = re.compile(
    r"^\s*(?:please\s+)?"
    r"(?:(?:open(?:\s+up)?|launch|focus|switch\s+to|go\s+to|use)\s+"
    r"(?P<b1>google\s+chrome|chrome|safari|brave(?:\s+browser)?|arc|microsoft\s+edge|edge)\s+"
    r"(?:and\s+)?(?:go\s+to|navigate\s+to|open|visit|load)\s+"
    r"|(?P<v2>open(?:\s+up)?|go\s+to|navigate\s+to|visit|load)\s+)"
    r"(?P<url>https?://\S+|www\.\S+|[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/\S*)?)"
    r"(?:\s+(?:in|on|with|using)\s+(?P<b2>google\s+chrome|chrome|safari|brave(?:\s+browser)?|arc|microsoft\s+edge|edge))?"
    r"[.!]?\s*$",
    re.I,
)
_PURE_APP_OPEN_RE = re.compile(
    r"^\s*(?:please\s+)?(?:open(?:\s+up)?|launch|focus|switch\s+to)\s+(?P<app>[a-z0-9 ._-]{2,40})[.!]?\s*$",
    re.I,
)
_LIST_TABS_RE = re.compile(
    r"^\s*(?:please\s+)?(?:list|show|what(?:\s+are)?)\s+(?:all\s+|my\s+)?(?:open\s+)?tabs(?:\s+in\s+(?P<b>[a-z ]+))?\??\s*$",
    re.I,
)
_SWITCH_TAB_RE = re.compile(
    r"^\s*(?:please\s+)?switch\s+(?:to\s+)?(?:the\s+)?(?P<q>.+?)\s+tab[.!]?\s*$",
    re.I,
)


class HybridPlanner:
    """NOCA Planner role: deterministic fast-path + JSON planner using Gemini or Ollama."""

    _last_planner_source: str = "unknown"

    @staticmethod
    def try_fast_plan(task: str) -> list[StepSpec] | None:
        raw = str(task or "").strip()
        if not raw:
            return None

        # Match web search tasks BEFORE the generic _EXTRA_INTENT_RE filter so
        # "open chrome and go to google search and search for cats and go to the first link"
        # cleanly splits into Step 1 browser:search_web + Step 2 computer:gui_step!
        m_srch = _SEARCH_WEB_RE.match(raw)
        if m_srch:
            query = (m_srch.group("query") or "").strip().strip('"').strip("'")
            # Trim trailing "in chrome" if absorbed into query
            b_from_query = None
            mq_b = re.search(r"\s+(?:in|on)\s+(google\s+chrome|chrome|safari|brave(?:\s+browser)?|arc|microsoft\s+edge|edge)$", query, re.I)
            if mq_b:
                b_from_query = mq_b.group(1)
                query = query[: mq_b.start()].strip()
            if query:
                engine = (m_srch.group("e1") or m_srch.group("e2") or "google").strip().lower()
                browser = _resolve_browser_name(m_srch.group("b1") or m_srch.group("b2") or b_from_query)
                follow = (m_srch.group("follow") or "").strip()
                steps = [
                    StepSpec(
                        id=1,
                        title=f"Search {engine.title()} for '{query}'",
                        profile="browser",
                        action="search_web",
                        args={"query": query, "engine": engine, "browser": browser},
                        verify=f"{engine.title()} search results for {query} loaded",
                    )
                ]
                if follow:
                    steps.append(
                        StepSpec(
                            id=2,
                            title=follow,
                            profile="computer",
                            action="gui_step",
                            args={"instruction": f"{follow} on the {engine.title()} search results page for '{query}'"},
                            verify=f"Completed: {follow}",
                        )
                    )
                return steps

        if _EXTRA_INTENT_RE.search(raw):
            return None

        m_url = _BROWSER_OPEN_URL_RE.match(raw)
        if m_url:
            url = _normalize_url_target(m_url.group("url"))
            if url is not None:
                browser = _resolve_browser_name(m_url.group("b1") or m_url.group("b2"))
                host = _extract_host(url)
                return [
                    StepSpec(
                        id=1,
                        title=f"Open {host or url} in {browser}",
                        profile="browser",
                        action="open_url",
                        args={"url": url, "browser": browser},
                        verify=f"Active tab URL contains {host}",
                    )
                ]

        m_tabs = _LIST_TABS_RE.match(raw)
        if m_tabs:
            browser = _resolve_browser_name(m_tabs.group("b"))
            return [
                StepSpec(
                    id=1,
                    title=f"List open tabs in {browser}",
                    profile="browser",
                    action="list_tabs",
                    args={"browser": browser},
                    verify="Tabs returned from browser",
                )
            ]

        m_sw = _SWITCH_TAB_RE.match(raw)
        if m_sw:
            q = m_sw.group("q").strip()
            if q and len(q) <= 60:
                return [
                    StepSpec(
                        id=1,
                        title=f"Switch to '{q}' tab",
                        profile="browser",
                        action="switch_tab",
                        args={"query": q, "browser": "Google Chrome"},
                        verify=f"Active tab matches {q}",
                    )
                ]

        m_app = _PURE_APP_OPEN_RE.match(raw)
        if m_app:
            app_name = m_app.group("app").strip()
            # Ignore URLs (already handled above) and generic multi-word actions
            if _normalize_url_target(app_name) is None and len(app_name.split()) <= 3:
                return [
                    StepSpec(
                        id=1,
                        title=f"Open {app_name}",
                        profile="terminal",
                        action="open_app",
                        args={"name": app_name},
                        verify=f"{app_name} is open/focused",
                    )
                ]
        return None

    @staticmethod
    def _validate_steps(raw_steps: Any, fallback_task: str) -> list[StepSpec]:
        if not isinstance(raw_steps, list) or not raw_steps:
            return [StepSpec(1, fallback_task, "computer", "gui_step", {"instruction": fallback_task})]
        allowed_actions = {
            "browser": {"open_url", "search_web", "list_tabs", "switch_tab", "read_tab"},
            "terminal": {"open_app", "list_dir", "read_file", "run_safe_cmd"},
            "computer": {"gui_step"},
        }
        out: list[StepSpec] = []
        for idx, item in enumerate(raw_steps[:5], 1):
            if not isinstance(item, dict):
                continue
            prof = str(item.get("profile") or "computer").strip().lower()
            act = str(item.get("action") or "gui_step").strip().lower()
            if act == "gui_step" or prof not in allowed_actions or act not in allowed_actions[prof]:
                prof, act = "computer", "gui_step"
            args = dict(item.get("args")) if isinstance(item.get("args"), dict) else {}
            # Lift flat schema fields emitted by Ollama constrained decoding into args
            for key in ("url", "browser", "query", "engine", "name", "path", "cmd", "instruction"):
                if key not in args and item.get(key):
                    args[key] = item[key]
            if act == "gui_step" and not args.get("instruction"):
                args = {"instruction": str(item.get("title") or fallback_task)}
            out.append(
                StepSpec(
                    id=idx,
                    title=str(item.get("title") or fallback_task)[:120],
                    profile=prof,  # type: ignore[arg-type]
                    action=act,
                    args=args,
                    verify=str(item.get("verify") or "")[:120],
                )
            )
        return out or [StepSpec(1, fallback_task, "computer", "gui_step", {"instruction": fallback_task})]

    @classmethod
    def plan(cls, task: str, provider: str = "", ollama_base_url: str | None = None) -> list[StepSpec]:
        global _GEMINI_429_UNTIL
        fast = cls.try_fast_plan(task)
        if fast is not None:
            cls._last_planner_source = "fast-path"
            return fast

        prompt = (
            "You are the planner for a NOCA-style hybrid desktop agent.\n"
            "Break the user's task into 1 to 5 minimal typed steps. Return ONLY a JSON object with a \"steps\" array:\n"
            '{"steps":[{"title":"...","profile":"browser|terminal|computer","action":"...","args":{...},"verify":"..."}]}\n\n'
            "Allowed actions:\n"
            '- browser: open_url {"url":"https://...","browser":"Google Chrome"}, '
            'search_web {"query":"...","engine":"google","browser":"Google Chrome"}, '
            'list_tabs {"browser":"Google Chrome"}, '
            'switch_tab {"query":"...","browser":"Google Chrome"}, read_tab {"browser":"Google Chrome"}\n'
            '- terminal: open_app {"name":"..."}, list_dir {"path":"..."}, read_file {"path":"..."}, run_safe_cmd {"cmd":"..."}\n'
            '- computer: gui_step {"instruction":"..."}\n\n'
            "Rules:\n"
            "- Prefer browser:search_web for any web search (bypasses browser omnibox autosuggest).\n"
            "- Prefer browser:open_url over clicking an address bar for any website.\n"
            "- Prefer terminal:open_app over clicking dock/taskbar icons.\n"
            "- Use computer:gui_step for clicking buttons, scrolling, reading arbitrary windows, or filling forms.\n\n"
            f"Task: {task}"
        )

        prov_clean = (provider or "").strip()
        is_ollama = prov_clean.lower().startswith("ollama:")
        raw_json: Any = None
        source = "fallback-single-step"
        api_key = get_gemini_api_key()
        if api_key and not is_ollama and time.monotonic() >= _GEMINI_429_UNTIL:
            try:
                url = f"{_GEMINI_BASE_URL}/models/{_PLANNER_MODEL}:generateContent"
                payload = {
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.0, "maxOutputTokens": 600},
                }
                with httpx.Client(timeout=12.0) as client:
                    resp = client.post(url, headers={"x-goog-api-key": api_key, "content-type": "application/json"}, json=payload)
                if resp.status_code == 429:
                    _GEMINI_429_UNTIL = time.monotonic() + 300.0
                elif resp.status_code < 400:
                    parts = [
                        p.get("text", "")
                        for c in resp.json().get("candidates", [])
                        for p in c.get("content", {}).get("parts", [])
                        if p.get("text") and not p.get("thought")
                    ]
                    text = _strip_think_tags("".join(parts))
                    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
                    parsed: Any = None
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError:
                        m_obj = re.search(r"\{.*\}", text, re.S)
                        m_arr = re.search(r"\[.*\]", text, re.S)
                        blob = m_obj.group(0) if m_obj else (m_arr.group(0) if m_arr else "")
                        if blob:
                            parsed = json.loads(blob)
                    raw_json = _extract_step_list(parsed)
                    if raw_json:
                        source = "gemini"
            except Exception:
                raw_json = None

        if raw_json is None:
            # Local Ollama planner (reuse active non-clicker model to avoid VRAM swapping)
            try:
                base = get_ollama_base_url(ollama_base_url)
                avail = list_ollama_models(base, timeout=2.0)
                active_mod = prov_clean.split(":", 1)[1].strip() if is_ollama else ""
                if active_mod and "mai-ui" not in active_mod.lower():
                    model = active_mod
                elif "qwen3.5:9b" in avail:
                    model = "qwen3.5:9b"
                elif "ui-venus-2:9b" in avail:
                    model = "ui-venus-2:9b"
                elif "gemma4:12b" in avail:
                    model = "gemma4:12b"
                else:
                    model = avail[0] if avail else ""
                if model:
                    ollama_prompt = (
                        "Break the user's task into 1 to 5 steps in order. Do not assume any app or website is already open.\n"
                        "Rules:\n"
                        '- For a known website or Wikipedia page (e.g. "wikipedia for cats" -> "https://en.wikipedia.org/wiki/Cat", "google news" -> "https://news.google.com"), use profile="browser", action="open_url", url="https://...", browser="Google Chrome".\n'
                        '- Use profile="browser", action="search_web" ONLY when the user explicitly asks to search Google/YouTube/etc.\n'
                        '- For opening desktop apps, use profile="terminal", action="open_app", name="...".\n'
                        '- For clicking, downloading/saving images, scrolling, or filling forms on a page, ALWAYS add a profile="computer", action="gui_step", instruction="..." step.\n'
                        "- Break multi-click navigation into separate atomic gui_step items.\n\n"
                        f"Task: {task}"
                    )
                    payload = {
                        "model": model,
                        "messages": [{"role": "user", "content": ollama_prompt}],
                        "stream": False,
                        "think": False,
                        "format": _OLLAMA_PLAN_SCHEMA,
                        "options": {"temperature": 0.0, "num_predict": 500},
                    }
                    with httpx.Client(timeout=30.0) as client:
                        resp = client.post(f"{base}/api/chat", json=payload)
                    if resp.status_code < 400:
                        txt = _strip_think_tags(str(((resp.json().get("message") or {}).get("content")) or ""))
                        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.I | re.S).strip()
                        parsed = None
                        try:
                            parsed = json.loads(txt)
                        except json.JSONDecodeError:
                            m_obj = re.search(r"\{.*\}", txt, re.S)
                            m_arr = re.search(r"\[.*\]", txt, re.S)
                            blob = m_obj.group(0) if m_obj else (m_arr.group(0) if m_arr else "")
                            if blob:
                                parsed = json.loads(blob)
                        raw_json = _extract_step_list(parsed)
                        if raw_json:
                            source = f"ollama:{model}"
            except Exception:
                raw_json = None

        cls._last_planner_source = source
        return cls._validate_steps(raw_json, task)


class NocaHybridOrchestrator:
    """Runs typed NOCA-style plans across Browser, Terminal, and Computer profiles with evidence gating."""

    def __init__(self, runs_dir: Path | None = None) -> None:
        self.browser = BrowserController()
        self.terminal = TerminalController()
        self.runs_dir = runs_dir or RUNS_DIR

    def _execute_profile(self, step: StepSpec) -> StepEvidence:
        if step.profile == "browser":
            if step.action == "open_url":
                return self.browser.open_url(step.id, str(step.args.get("url") or ""), str(step.args.get("browser") or "Google Chrome"))
            if step.action == "search_web":
                return self.browser.search_web(
                    step.id,
                    str(step.args.get("query") or ""),
                    str(step.args.get("engine") or "google"),
                    str(step.args.get("browser") or "Google Chrome"),
                )
            if step.action == "list_tabs":
                return self.browser.list_tabs(step.id, str(step.args.get("browser") or "Google Chrome"))
            if step.action == "switch_tab":
                return self.browser.switch_tab(step.id, str(step.args.get("query") or ""), str(step.args.get("browser") or "Google Chrome"))
            if step.action == "read_tab":
                return self.browser.read_tab(step.id, str(step.args.get("browser") or "Google Chrome"))
        elif step.profile == "terminal":
            if step.action == "open_app":
                return self.terminal.open_app(step.id, str(step.args.get("name") or ""))
            if step.action == "list_dir":
                return self.terminal.list_dir(step.id, str(step.args.get("path") or "."))
            if step.action == "read_file":
                return self.terminal.read_file(step.id, str(step.args.get("path") or ""))
            if step.action == "run_safe_cmd":
                return self.terminal.run_safe_cmd(step.id, str(step.args.get("cmd") or ""))
        return StepEvidence(step.id, step.profile, False, f"Unsupported {step.profile}:{step.action}", {})

    def _write_trace(self, task: str, result: HybridResult, planner_source: str = "unknown") -> str:
        try:
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S")
            path = self.runs_dir / f"hybrid-{ts}-{uuid.uuid4().hex[:6]}.jsonl"
            lines = [
                json.dumps({"kind": "hybrid.start", "task": task, "planner": planner_source, "steps": [asdict(s) for s in result.steps]}),
                *[json.dumps({"kind": "hybrid.evidence", **asdict(e)}) for e in result.evidence],
                json.dumps({"kind": "hybrid.done", "status": result.status, "summary": result.summary, "duration_s": round(result.duration_s, 3)}),
            ]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return str(path)
        except Exception:
            return ""

    def run(
        self,
        task: str,
        *,
        steps: list[StepSpec] | None = None,
        provider: str = "",
        ollama_base_url: str | None = None,
        computer_step_fn: Callable[[StepSpec, str], StepEvidence] | None = None,
        cancel_fn: Callable[[], bool] | None = None,
        on_log: Callable[[str, str], None] | None = None,
        on_checklist: Callable[[list[dict[str, Any]]], None] | None = None,
        on_state: Callable[[str], None] | None = None,
    ) -> HybridResult:
        t0 = time.perf_counter()
        log = on_log or (lambda _k, _m: None)
        set_state = on_state or (lambda _s: None)
        cancelled = cancel_fn or (lambda: False)

        if steps is not None:
            plan = steps
            planner_src = "explicit"
        else:
            plan = HybridPlanner.plan(task, provider=provider, ollama_base_url=ollama_base_url)
            planner_src = HybridPlanner._last_planner_source
        ledger = CompactStepLedger()
        evidences: list[StepEvidence] = []
        checklist_items = [{"step": f"[{s.profile}] {s.title}", "done": False, "note": ""} for s in plan]
        if on_checklist:
            on_checklist(list(checklist_items))
        log("plan", f"Hybrid plan ({planner_src}): " + " | ".join(f"[{s.profile}:{s.action}] {s.title}" for s in plan))

        status: Literal["succeeded", "failed", "stopped"] = "succeeded"
        for idx, step in enumerate(plan):
            if cancelled():
                status = "stopped"
                break
            set_state("acting" if step.profile != "computer" else "thinking")
            log("cmd", f"Step {step.id}/{len(plan)} [{step.profile}:{step.action}] {step.title}")

            if step.profile == "computer":
                if computer_step_fn is None:
                    ev = StepEvidence(step.id, "computer", False, "No computer executor configured for this step.", {})
                else:
                    ev = computer_step_fn(step, ledger.render())
            else:
                ev = self._execute_profile(step)
                if not ev.ok and computer_step_fn is not None and not cancelled():
                    log("warn", f"Profile {step.profile}:{step.action} failed ({ev.summary}); falling back to computer profile.")
                    fallback = StepSpec(
                        step.id,
                        step.title,
                        "computer",
                        "gui_step",
                        {"instruction": step.title},
                        step.verify,
                    )
                    ev = computer_step_fn(fallback, ledger.render())

            evidences.append(ev)
            ledger.add(step, ev)
            checklist_items[idx] = {
                "step": f"[{step.profile}] {step.title}",
                "done": bool(ev.ok),
                "note": ev.summary[:80],
            }
            if on_checklist:
                on_checklist(list(checklist_items))
            log("done" if ev.ok else "warn", ev.summary)
            if not ev.ok:
                status = "stopped" if cancelled() else "failed"
                break

        dt = time.perf_counter() - t0
        if status == "stopped":
            summary = "Stopped by user."
        elif evidences:
            summary = evidences[-1].summary
        else:
            summary = "No steps executed."

        result = HybridResult(status=status, summary=summary, steps=plan, evidence=evidences, duration_s=dt)
        result.log_path = self._write_trace(task, result, planner_source=planner_src)
        set_state("idle")
        return result
