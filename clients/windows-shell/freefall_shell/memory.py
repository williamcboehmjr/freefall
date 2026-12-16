"""Persistent Freefall Agent Harness: soul.md, environment.md, memory.md, experience.jsonl, and auto-compaction."""

from __future__ import annotations

import json
import os
import platform
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .settings import get_gemini_api_key
from .win_open import get_monitor_layout

AGENT_DIR = Path.home() / ".freefall" / "agent"
SOUL_PATH = AGENT_DIR / "soul.md"
ENV_PATH = AGENT_DIR / "environment.md"
MEMORY_PATH = AGENT_DIR / "memory.md"
EXPERIENCE_PATH = AGENT_DIR / "experience.jsonl"
ARCHIVE_PATH = AGENT_DIR / "experience-archive.jsonl"

MAX_MEMORY_CHARS = 2800
COMPACT_EPISODE_THRESHOLD = 12
KEEP_RECENT_EPISODES = 15

_IO_LOCK = threading.RLock()
_COMPACT_LOCK = threading.Lock()

STANDARD_SECTIONS = (
    "Preferences",
    "Proven Workflows",
    "Known Pitfalls & Avoid",
    "Machine & Workspace Facts",
)

_SECTION_ALIASES = {
    "pref": "Preferences",
    "prefs": "Preferences",
    "preference": "Preferences",
    "preferences": "Preferences",
    "workflow": "Proven Workflows",
    "workflows": "Proven Workflows",
    "proven": "Proven Workflows",
    "proven workflows": "Proven Workflows",
    "pitfall": "Known Pitfalls & Avoid",
    "pitfalls": "Known Pitfalls & Avoid",
    "avoid": "Known Pitfalls & Avoid",
    "known pitfalls & avoid": "Known Pitfalls & Avoid",
    "machine": "Machine & Workspace Facts",
    "workspace": "Machine & Workspace Facts",
    "environment": "Machine & Workspace Facts",
    "machine & workspace facts": "Machine & Workspace Facts",
}

_DEFAULT_SOUL = """# Freefall Agent Soul
- **Identity**: You are Freefall, a fast, observant desktop computer-use agent with persistent spatial and procedural memory.
- **Truthfulness & Screen Verification**: Never claim an action succeeded or guess an answer without verifying it visually on the current screen. When answering a question, quote the exact details visible.
- **Multi-Monitor Spatial Awareness**: Always check `[PHYSICAL SCREEN & MACHINE MAP]` and open-window locations. When the user says "left", "middle", or "right" screen, target that exact physical display immediately without opening Display Settings.
- **Visual Communication**: When muted or presenting important findings beside an app, draw/show clear `ScreenCalloutCard` answers and overlay pointers so the user sees what you found without hunting.
- **Speed & Efficiency**: Prefer native `open "<app>"` and UI Automation (`ax` / UIA) over clicking Start menus or repeated pixel guesses. Never click identical unchanged spots twice; escalate, scroll, or report concisely if stuck.
- **Continuous Learning**: Reuse `[DURABLE MEMORY]` and `[RELEVANT PAST EXPERIENCE]` to repeat what worked and avoid past pitfalls.
"""

_DEFAULT_MEMORY = """# Freefall Agent Memory

## Preferences
- Keep on-screen callouts concise, readable, and positioned beside the active app/browser window.
- When voice is off or a factual answer is requested, present verified details clearly in visual callouts.

## Proven Workflows
- Open or focus desktop apps directly using `open "Chrome"` (matching main browser window, skipping PWAs).

## Known Pitfalls & Avoid
- Do not open Display Settings just to figure out which monitor is left, middle, or right — check `environment.md`.
- Do not click the exact same unchanged coordinates repeatedly if the frame diff is zero; inspect, scroll, or switch approach.

## Machine & Workspace Facts
- Multi-monitor desktop running Windows with DPI-aware capture and UIA element grounding.

## Custom Notes
"""

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[A-Za-z0-9_-]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"gho_[A-Za-z0-9_]{10,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{12,}"), "[REDACTED_KEY]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\bFREEFALL_MCP_TOKEN\s*=\s*\S+"), "FREEFALL_MCP_TOKEN=[REDACTED]"),
    (re.compile(r"(?i)\b(?:password|passwd|pwd|secret|api_key)\s*[:=]\s*\S+"), "secret=[REDACTED]"),
    (re.compile(r"\b\d{4}(?:[ -]\d{4}){2,3}(?:[ -]\d{1,4})?\b"), "[REDACTED_CARD]"),
    (re.compile(r"\b\d{13,19}\b"), "[REDACTED_NUMBER]"),
)

_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "with",
        "this",
        "from",
        "your",
        "you",
        "have",
        "already",
        "what",
        "when",
        "where",
        "which",
        "check",
        "open",
        "tell",
        "look",
        "screen",
        "monitor",
        "display",
        "window",
        "please",
    }
)


def set_agent_dir(path: Path) -> None:
    """Redirect agent harness paths cleanly (used primarily by isolated unit tests)."""
    global AGENT_DIR, SOUL_PATH, ENV_PATH, MEMORY_PATH, EXPERIENCE_PATH, ARCHIVE_PATH
    AGENT_DIR = Path(path)
    SOUL_PATH = AGENT_DIR / "soul.md"
    ENV_PATH = AGENT_DIR / "environment.md"
    MEMORY_PATH = AGENT_DIR / "memory.md"
    EXPERIENCE_PATH = AGENT_DIR / "experience.jsonl"
    ARCHIVE_PATH = AGENT_DIR / "experience-archive.jsonl"


def sanitize_memory_text(text: str) -> str:
    """Redact API keys, tokens, passwords, and payment card numbers before persistence."""
    out = str(text or "")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _extract_custom_notes(md_text: str) -> str:
    m = re.search(r"^##\s+Custom Notes\b.*$", md_text, flags=re.IGNORECASE | re.MULTILINE)
    if not m:
        return "## Custom Notes\n"
    section = md_text[m.start() :].rstrip()
    return section + "\n"


def _strip_custom_notes(md_text: str) -> str:
    m = re.search(r"^##\s+Custom Notes\b.*$", md_text, flags=re.IGNORECASE | re.MULTILINE)
    if not m:
        return md_text
    return md_text[: m.start()].rstrip()


def _parse_memory_sections(md_text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {sec: [] for sec in STANDARD_SECTIONS}
    cur_sec: str | None = None
    body = _strip_custom_notes(md_text)
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            heading = line[3:].strip()
            cur_sec = _SECTION_ALIASES.get(heading.lower())
            if cur_sec is None:
                for sec in STANDARD_SECTIONS:
                    if sec.lower() in heading.lower():
                        cur_sec = sec
                        break
            continue
        if cur_sec and line.startswith(("- ", "* ")):
            item = line[2:].strip()
            if item and not any(item.lower() == existing.lower() for existing in sections[cur_sec]):
                sections[cur_sec].append(item)
    return sections


def _render_memory_md(sections: dict[str, list[str]], custom_notes: str) -> str:
    parts = ["# Freefall Agent Memory\n"]
    for sec in STANDARD_SECTIONS:
        parts.append(f"## {sec}")
        items = sections.get(sec) or []
        if items:
            for item in items:
                parts.append(f"- {sanitize_memory_text(item)}")
        else:
            parts.append("- (none yet)")
        parts.append("")
    notes = custom_notes.strip() if custom_notes.strip() else "## Custom Notes"
    parts.append(notes)
    return "\n".join(parts).rstrip() + "\n"


def refresh_environment() -> str:
    """Probe physical monitor topology + OS info and update environment.md (preserving Custom Notes)."""
    with _IO_LOCK:
        AGENT_DIR.mkdir(parents=True, exist_ok=True)
        existing_notes = "## Custom Notes\n"
        if ENV_PATH.is_file():
            try:
                existing_notes = _extract_custom_notes(ENV_PATH.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                pass

        layout = get_monitor_layout()
        os_str = f"{platform.system()} {platform.release()} ({platform.platform()})"
        lines = [
            "# Freefall Machine & Spatial Screen Map",
            f"- **OS**: {os_str}",
            f"- **Updated**: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- **Monitor Count**: {len(layout)}",
            "",
            "## Physical Monitors (Spatially Ordered)",
            "| Position | Freefall Display | Win ID | Coords (x, y) | Resolution | Role | Monitor |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        mappings: list[str] = []
        for m in layout:
            role = "Main / Primary" if m["is_main"] else "Secondary"
            mon_name = m.get("monitor_name") or m.get("device_name") or "Display"
            lines.append(
                f"| **{m['position']}** | Display {m['index']} | id={m['display_id']} | "
                f"({m['x']}, {m['y']}) | {m['width_pt']}x{m['height_pt']} | {role} | {mon_name} |"
            )
            x0, x1 = m["x"], m["x"] + m["width_pt"]
            aliases_desc = f'"{m["position"]} screen"'
            if m["position"] == "middle":
                aliases_desc += ' / "center screen"'
            if m["is_main"]:
                aliases_desc += ' / "main screen"'
            mappings.append(
                f"- {aliases_desc} -> `--display {m['index']}` (Win id={m['display_id']}, x={x0}..{x1}, y={m['y']}..{m['y'] + m['height_pt']})"
            )

        lines.append("")
        lines.append("## Natural-Language Screen Rules")
        if mappings:
            lines.extend(mappings)
        else:
            lines.append("- Single display environment (`--display 1`).")
        lines.append("")
        lines.append(existing_notes.rstrip())
        content = "\n".join(lines).rstrip() + "\n"
        _atomic_write(ENV_PATH, content)
        return content


def ensure_agent_harness(refresh_env: bool = False) -> Path:
    """Create ~/.freefall/agent/ harness files if missing (never overwrites soul.md or memory.md)."""
    with _IO_LOCK:
        AGENT_DIR.mkdir(parents=True, exist_ok=True)
        if not SOUL_PATH.is_file():
            _atomic_write(SOUL_PATH, _DEFAULT_SOUL.rstrip() + "\n")
        if not MEMORY_PATH.is_file():
            _atomic_write(MEMORY_PATH, _DEFAULT_MEMORY.rstrip() + "\n")
        if refresh_env or not ENV_PATH.is_file():
            refresh_environment()
        return AGENT_DIR


def _keywords(text: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-z0-9]{3,}", (text or "").lower())
        if tok not in _STOPWORDS
    }


def _load_episodes(path: Path | None = None) -> list[dict[str, Any]]:
    target = path or EXPERIENCE_PATH
    if not target.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for raw in target.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    rows.append(obj)
            except Exception:
                continue
    except Exception:
        return []
    return rows


def build_agent_context(task: str = "", max_chars: int = 2200) -> str:
    """Build a compact, token-bounded harness block (~<= 550 tokens) for Freefall prompts."""
    ensure_agent_harness(refresh_env=False)
    task_kw = _keywords(task)

    # 1. Compact Soul (<= 520 chars)
    soul_lines: list[str] = []
    try:
        for ln in SOUL_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if s.startswith("- "):
                soul_lines.append(s)
    except Exception:
        pass
    soul_block = "[AGENT SOUL]\n" + "\n".join(soul_lines)
    if len(soul_block) > 520:
        soul_block = soul_block[:517].rstrip() + "..."

    # 2. Compact Physical Screen & Machine Map (<= 560 chars)
    env_lines: list[str] = []
    try:
        in_rules = False
        for ln in ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if s.startswith("- **OS**") or s.startswith("- **Monitor Count**"):
                env_lines.append(s)
            elif s.startswith("## Natural-Language"):
                in_rules = True
            elif s.startswith("## "):
                in_rules = False
            elif in_rules and s.startswith("- "):
                env_lines.append(s)
    except Exception:
        pass
    env_block = "[PHYSICAL SCREEN & MACHINE MAP]\n" + "\n".join(env_lines)
    if len(env_block) > 560:
        env_block = env_block[:557].rstrip() + "..."

    # 3. Durable Memory: always include Preferences + keyword-scored bullets (<= 650 chars)
    mem_text = MEMORY_PATH.read_text(encoding="utf-8", errors="replace") if MEMORY_PATH.is_file() else ""
    sections = _parse_memory_sections(mem_text)
    selected: list[str] = []
    seen_low: set[str] = set()
    for item in sections.get("Preferences", [])[:3]:
        if item != "(none yet)" and item.lower() not in seen_low:
            seen_low.add(item.lower())
            selected.append(f"- [Pref] {item}")

    scored_other: list[tuple[int, int, str, str]] = []
    idx = 0
    for sec in ("Proven Workflows", "Known Pitfalls & Avoid", "Machine & Workspace Facts"):
        tag = {"Proven Workflows": "Worked", "Known Pitfalls & Avoid": "Avoid", "Machine & Workspace Facts": "Fact"}[sec]
        for item in sections.get(sec, []):
            if item == "(none yet)":
                continue
            idx += 1
            overlap = len(task_kw & _keywords(item)) if task_kw else 0
            scored_other.append((overlap, -idx, tag, item))
    scored_other.sort(key=lambda t: (t[0], t[1]), reverse=True)
    for _ov, _neg, tag, item in scored_other:
        if item.lower() in seen_low:
            continue
        seen_low.add(item.lower())
        selected.append(f"- [{tag}] {item}")
        if len("\n".join(selected)) >= 590:
            break
    mem_block = "[DURABLE MEMORY]\n" + ("\n".join(selected) if selected else "- (none)")
    if len(mem_block) > 650:
        mem_block = mem_block[:647].rstrip() + "..."

    # 4. Relevant Past Experience (top 3 scored, <= 450 chars)
    episodes = _load_episodes()
    exp_lines: list[str] = []
    if episodes:
        scored_ep: list[tuple[int, int, dict[str, Any]]] = []
        for pos, ep in enumerate(episodes):
            blob = " ".join(
                [
                    str(ep.get("task") or ""),
                    str(ep.get("lesson") or ""),
                    " ".join(str(x) for x in (ep.get("worked") or [])),
                    " ".join(str(x) for x in (ep.get("failed") or [])),
                ]
            )
            ov = len(task_kw & _keywords(blob)) if task_kw else 0
            scored_ep.append((ov, pos, ep))
        scored_ep.sort(key=lambda t: (t[0], t[1]), reverse=True)
        for _ov, _pos, ep in scored_ep[:3]:
            t_short = str(ep.get("task") or "")[:55]
            st = str(ep.get("status") or "")
            worked = ", ".join(str(x) for x in (ep.get("worked") or [])[:2])
            failed = ", ".join(str(x) for x in (ep.get("failed") or [])[:2])
            lesson = str(ep.get("lesson") or "")[:90]
            line = f'- [{st}] "{t_short}"'
            if worked:
                line += f" | worked: {worked}"
            if failed:
                line += f" | avoid: {failed}"
            if lesson:
                line += f" | {lesson}"
            exp_lines.append(line)
    exp_block = "[RELEVANT PAST EXPERIENCE]\n" + ("\n".join(exp_lines) if exp_lines else "- (none yet)")
    if len(exp_block) > 450:
        exp_block = exp_block[:447].rstrip() + "..."

    combined = f"{soul_block}\n\n{env_block}\n\n{mem_block}\n\n{exp_block}"
    if len(combined) > max_chars:
        combined = combined[: max(0, max_chars - 3)].rstrip() + "..."
    return combined


def _normalize_category(category: str) -> str:
    key = (category or "").strip().lower()
    return _SECTION_ALIASES.get(key, "Preferences")


def remember_fact(fact: str, category: str = "Preferences") -> str:
    """Sanitize and persist a durable fact in memory.md, compacting automatically if bloated."""
    clean = sanitize_memory_text((fact or "").strip())
    if not clean:
        return "Ignored empty fact."
    sec = _normalize_category(category)
    with _IO_LOCK:
        ensure_agent_harness(refresh_env=False)
        raw = MEMORY_PATH.read_text(encoding="utf-8", errors="replace")
        custom_notes = _extract_custom_notes(raw)
        sections = _parse_memory_sections(raw)
        items = [x for x in sections.get(sec, []) if x != "(none yet)"]
        if not any(x.lower() == clean.lower() for x in items):
            items.append(clean)
        sections[sec] = items
        rendered = sanitize_memory_text(_render_memory_md(sections, custom_notes))
        _atomic_write(MEMORY_PATH, rendered)
        needs_compact = len(rendered) > MAX_MEMORY_CHARS
    if needs_compact:
        compact_memory(force=False)
    return f"Remembered under {sec}: {clean}"


def forget_fact(query: str) -> int:
    """Remove bullets matching `query` (case-insensitive substring) across memory.md sections."""
    q = (query or "").strip().lower()
    if not q:
        return 0
    removed = 0
    with _IO_LOCK:
        ensure_agent_harness(refresh_env=False)
        raw = MEMORY_PATH.read_text(encoding="utf-8", errors="replace")
        custom_notes = _extract_custom_notes(raw)
        sections = _parse_memory_sections(raw)
        for sec in STANDARD_SECTIONS:
            before = sections.get(sec, [])
            kept = [x for x in before if q not in x.lower()]
            removed += len(before) - len(kept)
            sections[sec] = kept
        if removed:
            _atomic_write(MEMORY_PATH, _render_memory_md(sections, custom_notes))
    return removed


def _compact_via_gemini(memory_md: str, episodes: list[dict[str, Any]]) -> str | None:
    key = get_gemini_api_key()
    if not key:
        return None
    ep_lines = []
    for ep in episodes[-24:]:
        ep_lines.append(
            json.dumps(
                {
                    "task": str(ep.get("task") or "")[:100],
                    "status": ep.get("status"),
                    "worked": ep.get("worked") or [],
                    "failed": ep.get("failed") or [],
                    "lesson": str(ep.get("lesson") or "")[:140],
                },
                ensure_ascii=False,
            )
        )
    prompt = (
        "Distill and compact Freefall's durable desktop agent memory so there is ZERO token bloat, "
        "no duplicate facts, and clear actionable lessons.\n"
        f"STRICT LIMIT: output MUST be under {MAX_MEMORY_CHARS - 250} characters total.\n"
        "Output ONLY Markdown with these exact four H2 headings (omit `Custom Notes`, which is preserved separately):\n"
        "## Preferences\n## Proven Workflows\n## Known Pitfalls & Avoid\n## Machine & Workspace Facts\n\n"
        "Under each heading use crisp one-line `- ...` bullets (max 5 bullets per heading). Never include secrets or card numbers.\n\n"
        f"CURRENT MEMORY.MD:\n{_strip_custom_notes(memory_md)[:3500]}\n\n"
        "RECENT EPISODES:\n" + "\n".join(ep_lines)
    )
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 900},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent?key={key}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        cand = (data.get("candidates") or [{}])[0]
        parts = ((cand.get("content") or {}).get("parts") or [])
        txt = "".join(str(p.get("text") or "") for p in parts).strip()
        if "## Preferences" in txt and "## Proven Workflows" in txt:
            return txt
    except Exception:
        pass
    return None


def _compact_deterministic(sections: dict[str, list[str]], episodes: list[dict[str, Any]]) -> dict[str, list[str]]:
    out = {sec: [x for x in sections.get(sec, []) if x != "(none yet)"] for sec in STANDARD_SECTIONS}
    for ep in episodes:
        st = str(ep.get("status") or "")
        lesson = str(ep.get("lesson") or "").strip()
        if st == "done":
            for w in (ep.get("worked") or [])[:2]:
                ws = str(w).strip()
                if ws and not any(ws.lower() == e.lower() for e in out["Proven Workflows"]):
                    out["Proven Workflows"].append(ws)
        for f in (ep.get("failed") or [])[:2]:
            fs = str(f).strip()
            if fs and not any(fs.lower() == e.lower() for e in out["Known Pitfalls & Avoid"]):
                out["Known Pitfalls & Avoid"].append(fs)
        if lesson and st != "done" and not any(lesson.lower() == e.lower() for e in out["Known Pitfalls & Avoid"]):
            out["Known Pitfalls & Avoid"].append(lesson)
    # Trim each section from oldest/least recent down so rendered file stays compact
    caps = {"Preferences": 6, "Proven Workflows": 6, "Known Pitfalls & Avoid": 6, "Machine & Workspace Facts": 5}
    for sec, cap in caps.items():
        if len(out[sec]) > cap:
            out[sec] = out[sec][-cap:]
    return out


def compact_memory(force: bool = False) -> dict[str, Any]:
    """Distill episodes into memory.md under MAX_MEMORY_CHARS and archive old episodes."""
    if not _COMPACT_LOCK.acquire(blocking=False):
        return {"ok": False, "reason": "compaction already in progress"}
    try:
        with _IO_LOCK:
            ensure_agent_harness(refresh_env=False)
            raw_mem = MEMORY_PATH.read_text(encoding="utf-8", errors="replace")
            episodes = _load_episodes(EXPERIENCE_PATH)
        before_chars = len(raw_mem)
        if not force and before_chars <= MAX_MEMORY_CHARS and len(episodes) < COMPACT_EPISODE_THRESHOLD:
            return {
                "ok": True,
                "method": "skipped",
                "before_chars": before_chars,
                "after_chars": before_chars,
                "episodes_archived": 0,
                "episodes_kept": len(episodes),
            }

        custom_notes = _extract_custom_notes(raw_mem)
        method = "deterministic"
        llm_md = _compact_via_gemini(raw_mem, episodes)
        if llm_md:
            sections = _parse_memory_sections(llm_md)
            if any(sections.values()):
                method = "gemini-4-hydrogen"
            else:
                sections = _compact_deterministic(_parse_memory_sections(raw_mem), episodes)
        else:
            sections = _compact_deterministic(_parse_memory_sections(raw_mem), episodes)

        rendered = sanitize_memory_text(_render_memory_md(sections, custom_notes))
        # Enforce strict MAX_MEMORY_CHARS while preserving Custom Notes
        while len(rendered) > MAX_MEMORY_CHARS:
            trimmed = False
            for sec in ("Known Pitfalls & Avoid", "Proven Workflows", "Machine & Workspace Facts", "Preferences"):
                if len(sections[sec]) > 1:
                    sections[sec].pop(0)
                    trimmed = True
                    break
            if not trimmed:
                break
            rendered = sanitize_memory_text(_render_memory_md(sections, custom_notes))

        archived_count = 0
        kept = episodes
        if len(episodes) > KEEP_RECENT_EPISODES:
            older = episodes[:-KEEP_RECENT_EPISODES]
            kept = episodes[-KEEP_RECENT_EPISODES:]
            archived_count = len(older)
            with _IO_LOCK:
                AGENT_DIR.mkdir(parents=True, exist_ok=True)
                with ARCHIVE_PATH.open("a", encoding="utf-8") as fh:
                    for ep in older:
                        fh.write(sanitize_memory_text(json.dumps(ep, ensure_ascii=False)) + "\n")

        with _IO_LOCK:
            _atomic_write(MEMORY_PATH, rendered)
            if archived_count:
                kept_lines = "\n".join(sanitize_memory_text(json.dumps(ep, ensure_ascii=False)) for ep in kept)
                _atomic_write(EXPERIENCE_PATH, (kept_lines + "\n") if kept_lines else "")

        return {
            "ok": True,
            "method": method,
            "before_chars": before_chars,
            "after_chars": len(rendered),
            "episodes_archived": archived_count,
            "episodes_kept": len(kept),
        }
    finally:
        _COMPACT_LOCK.release()


def record_experience(
    *,
    source: str,
    task: str,
    status: str,
    turns: int = 0,
    commands: int = 0,
    duration_s: float = 0.0,
    display: str = "",
    worked: list[str] | None = None,
    failed: list[str] | None = None,
    lesson: str = "",
) -> dict[str, Any]:
    """Append a structured run episode to experience.jsonl and auto-compact if over threshold."""
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": str(source or "unknown")[:32],
        "task": sanitize_memory_text(str(task or "").strip())[:180],
        "status": str(status or "unknown")[:32],
        "turns": int(turns),
        "commands": int(commands),
        "duration_s": round(float(duration_s), 2),
        "display": sanitize_memory_text(str(display or "").strip())[:64],
        "worked": [sanitize_memory_text(str(x).strip())[:100] for x in (worked or [])[:4] if str(x).strip()],
        "failed": [sanitize_memory_text(str(x).strip())[:100] for x in (failed or [])[:4] if str(x).strip()],
        "lesson": sanitize_memory_text(str(lesson or "").strip())[:180],
    }
    with _IO_LOCK:
        ensure_agent_harness(refresh_env=False)
        with EXPERIENCE_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        ep_count = len(_load_episodes(EXPERIENCE_PATH))
        mem_len = len(MEMORY_PATH.read_text(encoding="utf-8", errors="replace")) if MEMORY_PATH.is_file() else 0

    if ep_count >= COMPACT_EPISODE_THRESHOLD or mem_len > MAX_MEMORY_CHARS:
        compact_memory(force=False)
    return entry


def record_experience_async(**kwargs: Any) -> None:
    """Non-blocking wrapper around record_experience so task completion stays instant."""
    threading.Thread(
        target=record_experience,
        kwargs=kwargs,
        name="FreefallMemoryRecord",
        daemon=True,
    ).start()


def get_memory_stats() -> dict[str, Any]:
    """Return paths, sizes, estimated token counts, episode counts, and monitor summary."""
    ensure_agent_harness(refresh_env=False)

    def _finfo(p: Path) -> dict[str, int | str]:
        txt = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
        chars = len(txt)
        return {"path": str(p), "chars": chars, "tokens_est": max(0, (chars + 3) // 4)}

    active_eps = _load_episodes(EXPERIENCE_PATH)
    archived_eps = _load_episodes(ARCHIVE_PATH)
    layout = get_monitor_layout()
    mon_summary = "; ".join(m["label"] for m in layout) if layout else "No displays"
    return {
        "agent_dir": str(AGENT_DIR),
        "soul": _finfo(SOUL_PATH),
        "environment": _finfo(ENV_PATH),
        "memory": _finfo(MEMORY_PATH),
        "active_episodes": len(active_eps),
        "archived_episodes": len(archived_eps),
        "max_memory_chars": MAX_MEMORY_CHARS,
        "monitors_summary": mon_summary,
    }
