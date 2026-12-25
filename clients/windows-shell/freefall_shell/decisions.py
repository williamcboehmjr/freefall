"""Google Gemini Decisions API (`gemini-decision-1`) client, dynamic budgeter, and Freefall Decider."""

from __future__ import annotations

import base64
import time
from typing import Any, Sequence

import httpx

from freefall.decide.base import Answer, Decider, Question
from freefall.decide.local import LocalDecider
from freefall.types import Frame

from .sensenova_client import get_sensenova_client
from .settings import get_gemini_api_key, load_settings

DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DECISION_MODEL = "gemini-decision-1"
_GEMINI_429_UNTIL: float = 0.0

_COMPLEXITY_BUDGETS: dict[str, int] = {
    "simple": 16,
    "medium": 22,
    "complex": 30,
}


def _headers() -> dict[str, str]:
    api_key = get_gemini_api_key()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY missing")
    return {"x-goog-api-key": api_key, "content-type": "application/json"}


def build_image_block(jpeg: bytes, resolution: str = "medium") -> dict[str, Any]:
    return {
        "type": "image",
        "data": base64.b64encode(jpeg).decode("ascii"),
        "mime_type": "image/jpeg",
        "resolution": resolution,
    }


def decide_sync(
    input_blocks: str | list[dict[str, Any]],
    questions: dict[str, dict[str, Any]],
    *,
    timeout: float = 12.0,
) -> dict[str, Any]:
    global _GEMINI_429_UNTIL
    if time.monotonic() < _GEMINI_429_UNTIL:
        raise RuntimeError("Gemini 429 cooldown")
    payload = {"model": DECISION_MODEL, "input": input_blocks, "questions": questions}
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(DECISIONS_URL, headers=_headers(), json=payload)
    if resp.status_code == 429:
        _GEMINI_429_UNTIL = time.monotonic() + 300.0
    if resp.status_code >= 400:
        raise RuntimeError(f"Decisions API HTTP {resp.status_code}")
    return resp.json()


async def decide_async(
    input_blocks: str | list[dict[str, Any]],
    questions: dict[str, dict[str, Any]],
    *,
    timeout: float = 12.0,
) -> dict[str, Any]:
    global _GEMINI_429_UNTIL
    if time.monotonic() < _GEMINI_429_UNTIL:
        raise RuntimeError("Gemini 429 cooldown")
    payload = {"model": DECISION_MODEL, "input": input_blocks, "questions": questions}
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(DECISIONS_URL, headers=_headers(), json=payload)
    if resp.status_code == 429:
        _GEMINI_429_UNTIL = time.monotonic() + 300.0
    if resp.status_code >= 400:
        raise RuntimeError(f"Decisions API HTTP {resp.status_code}")
    return resp.json()


def _sensenova_decide_sync(
    state_text: str,
    questions: dict[str, dict[str, Any]],
    jpeg: bytes | None = None,
    *,
    timeout: float = 15.0,
) -> dict[str, Any] | None:
    """Try local SenseNova-Decision-4B first when enabled & installed; returns None on fallback."""
    try:
        s = load_settings()
        if not getattr(s, "sensenova_enabled", True):
            return None
        client = get_sensenova_client(s)
        if not client.is_available():
            return None
        sn_q: dict[str, dict[str, Any]] = {}
        noul_keys: set[str] = set()
        for qk, qv in questions.items():
            qtype = str(qv.get("type") or "")
            if qtype == "noul":
                noul_keys.add(qk)
                sn_q[qk] = {
                    "type": "choice",
                    "instructions": str(qv.get("instructions") or ""),
                    "criteria": {"yes": "True / yes", "no": "False / no"},
                }
            else:
                sn_q[qk] = dict(qv)
        data = client.decide_sync(state_text, sn_q, jpeg_bytes=jpeg, timeout=timeout)
        answers = dict(data.get("answers") or {})
        for qk in noul_keys:
            row = dict(answers.get(qk) or {})
            probs = row.get("probabilities") or {}
            if isinstance(probs, dict) and "yes" in probs:
                row["noul"] = float(probs["yes"])
            else:
                row["noul"] = 1.0 if row.get("choice") == "yes" else 0.0
            answers[qk] = row
        data["answers"] = answers
        data["_backend"] = "sensenova-decision-4b"
        return data
    except Exception:
        return None


def estimate_initial_budget(
    task: str,
    jpeg: bytes | None = None,
    *,
    skip_cloud: bool = False,
) -> tuple[int, str]:
    """Use local SenseNova-Decision-4B (preferred) or gemini-decision-1 for dynamic turn budgets (16..30)."""
    questions = {
        "complexity": {
            "type": "choice",
            "instructions": "Estimate how many GUI observe-act turns this desktop task requires.",
            "criteria": {
                "simple": "1-3 straightforward actions on already visible UI (open app, click a visible item, scroll).",
                "medium": "Multi-step navigation across a website or app (~5-12 actions: open tab, search/navigate, click submenu, read/report).",
                "complex": "Long workflow across multiple apps, forms, auth/redirects, image creation, or deep verification (12+ actions).",
            },
        }
    }
    sn_data = _sensenova_decide_sync(f"Desktop task: {task}", questions, jpeg=jpeg, timeout=10.0)
    if sn_data is not None:
        ans = (sn_data.get("answers") or {}).get("complexity") or {}
        choice = str(ans.get("choice") or "medium")
        budget = _COMPLEXITY_BUDGETS.get(choice, 18)
        return max(16, budget), f"{choice} (sensenova)"

    if skip_cloud:
        return 18, "local"
    blocks: str | list[dict[str, Any]]
    if jpeg:
        blocks = [
            {"type": "text", "text": f"Desktop task: {task}"},
            build_image_block(jpeg, resolution="low"),
        ]
    else:
        blocks = f"Desktop task: {task}"
    try:
        data = decide_sync(blocks, questions, timeout=8.0)
        ans = (data.get("answers") or {}).get("complexity") or {}
        choice = str(ans.get("choice") or "medium")
        budget = _COMPLEXITY_BUDGETS.get(choice, 18)
        return max(16, budget), choice
    except Exception:
        return 18, "default"


async def evaluate_progress(
    task: str,
    recent_actions: list[str],
    turns_used: int,
    budget: int,
    jpeg: bytes,
    *,
    skip_cloud: bool = False,
) -> dict[str, Any]:
    """Evaluate completion, forward progress, and dynamic budget extension via gemini-decision-1."""
    if skip_cloud:
        return {
            "task_complete": 0.0,
            "making_progress": 0.0,
            "budget_action": "finish_and_report",
            "confidence": 0.0,
            "source": "local",
        }
    hist = "; ".join(recent_actions[-8:]) or "(none)"
    blocks: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"Task: {task}\n"
                f"Turns used: {turns_used}/{budget}\n"
                f"Recent actions: {hist}"
            ),
        },
        build_image_block(jpeg, resolution="medium"),
    ]
    questions = {
        "task_complete": {
            "type": "noul",
            "instructions": (
                "Look at the screenshot. Is the user's goal already visibly achieved or is the answer clearly shown on screen?"
            ),
        },
        "making_progress": {
            "type": "noul",
            "instructions": (
                "Based on the screenshot and recent actions, is the agent close to finishing on the right track (not stuck or lost)?"
            ),
        },
        "budget_action": {
            "type": "choice",
            "instructions": "Should the turn budget be extended, finished now and reported, or stopped as stuck?",
            "criteria": {
                "finish_and_report": "The requested page/state or answer is already visible on screen.",
                "extend": "Clearly on the right path and a few more turns will reach/confirm the goal.",
                "stuck": "Blocked by error/login/wrong screen with no forward progress.",
            },
        },
    }
    import asyncio

    state_txt = f"Task: {task}\nTurns used: {turns_used}/{budget}\nRecent actions: {hist}"
    sn_data = await asyncio.to_thread(_sensenova_decide_sync, state_txt, questions, jpeg, timeout=12.0)
    if sn_data is not None:
        answers = sn_data.get("answers") or {}
        tc = float((answers.get("task_complete") or {}).get("noul") or 0.0)
        mp = float((answers.get("making_progress") or {}).get("noul") or 0.0)
        ba = str((answers.get("budget_action") or {}).get("choice") or "finish_and_report")
        conf = float((answers.get("budget_action") or {}).get("confidence") or 0.5)
        return {
            "task_complete": tc,
            "making_progress": mp,
            "budget_action": ba,
            "confidence": conf,
            "source": "sensenova-decision-4b",
        }
    try:
        data = await decide_async(blocks, questions, timeout=10.0)
        answers = data.get("answers") or {}
        tc = float((answers.get("task_complete") or {}).get("noul") or 0.0)
        mp = float((answers.get("making_progress") or {}).get("noul") or 0.0)
        ba = str((answers.get("budget_action") or {}).get("choice") or "finish_and_report")
        conf = float((answers.get("budget_action") or {}).get("confidence") or 0.5)
        return {
            "task_complete": tc,
            "making_progress": mp,
            "budget_action": ba,
            "confidence": conf,
            "source": DECISION_MODEL,
        }
    except Exception:
        return {
            "task_complete": 0.0,
            "making_progress": 0.0,
            "budget_action": "finish_and_report",
            "confidence": 0.0,
            "source": "fallback",
        }


class GeminiDecider(Decider):
    """Freefall Decider backed by Google Gemini Decisions API (`gemini-decision-1`)."""

    name = f"gemini:{DECISION_MODEL}"

    def __init__(self, spec: str = "", config: Any = None) -> None:
        self._fallback = LocalDecider()

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: Sequence[Frame] = (),
        state: dict | None = None,
    ) -> list[Answer]:
        if not questions:
            return []
        t0 = time.perf_counter()
        blocks: list[dict[str, Any]] = []
        if text or state:
            ctx = text or ""
            if state:
                ctx = f"{ctx}\nState: {state}".strip()
            blocks.append({"type": "text", "text": ctx})
        for fr in images:
            if getattr(fr, "jpeg", None):
                blocks.append(build_image_block(fr.jpeg, resolution="medium"))
        if not blocks:
            blocks.append({"type": "text", "text": "(no context)"})

        q_map: dict[str, dict[str, Any]] = {}
        choice_lookup: dict[str, dict[str, str]] = {}
        for q in questions:
            if q.kind == "predicate":
                q_map[q.name] = {"type": "noul", "instructions": q.instructions}
            elif q.kind == "choice":
                opts = list(q.options or [])
                if len(opts) < 2:
                    return await self._fallback.decide(questions, text=text, images=images, state=state)
                id_to_opt = {f"opt_{i:03d}": opt for i, opt in enumerate(opts)}
                choice_lookup[q.name] = id_to_opt
                q_map[q.name] = {
                    "type": "choice",
                    "instructions": q.instructions,
                    "criteria": {k: v for k, v in id_to_opt.items()},
                }
            elif q.kind == "score":
                lvls = max(2, min(10, int(q.levels or 5)))
                q_map[q.name] = {
                    "type": "score",
                    "instructions": q.instructions,
                    "criteria": [f"Level {i} on scale 0..{lvls - 1}" for i in range(lvls)],
                }

        import asyncio

        first_jpeg = next((fr.jpeg for fr in images if getattr(fr, "jpeg", None)), None)
        sn_ctx = text or ""
        if state:
            sn_ctx = f"{sn_ctx}\nState: {state}".strip()
        sn_data = await asyncio.to_thread(_sensenova_decide_sync, sn_ctx or "(no context)", q_map, first_jpeg, timeout=12.0)
        if sn_data is not None:
            raw_answers = sn_data.get("answers") or {}
            ms = (time.perf_counter() - t0) * 1000.0
            out = []
            for q in questions:
                row = raw_answers.get(q.name) or {}
                ans = Answer(q.name, q.kind, backend="sensenova:decision-4b", latency_ms=ms)
                ans.confidence = float(row["confidence"]) if row.get("confidence") is not None else None
                if q.kind == "predicate":
                    ans.probability = float(row.get("noul") if row.get("noul") is not None else 0.5)
                elif q.kind == "choice":
                    id_map = choice_lookup[q.name]
                    chosen_id = str(row.get("choice") or "")
                    ans.choice = id_map.get(chosen_id)
                    raw_probs = row.get("probabilities") or {}
                    ans.probabilities = {id_map[k]: float(v) for k, v in raw_probs.items() if k in id_map}
                elif q.kind == "score":
                    ans.score = float(row.get("score") or 0.0)
                out.append(ans)
            return out

        try:
            data = await decide_async(blocks, q_map, timeout=10.0)
            raw_answers = data.get("answers") or {}
            ms = (time.perf_counter() - t0) * 1000.0
            out: list[Answer] = []
            for q in questions:
                row = raw_answers.get(q.name) or {}
                ans = Answer(q.name, q.kind, backend=self.name, latency_ms=ms)
                ans.confidence = float(row["confidence"]) if row.get("confidence") is not None else None
                if q.kind == "predicate":
                    ans.probability = float(row.get("noul") if row.get("noul") is not None else 0.5)
                elif q.kind == "choice":
                    id_map = choice_lookup[q.name]
                    chosen_id = str(row.get("choice") or "")
                    ans.choice = id_map.get(chosen_id)
                    raw_probs = row.get("probabilities") or {}
                    ans.probabilities = {id_map[k]: float(v) for k, v in raw_probs.items() if k in id_map}
                elif q.kind == "score":
                    ans.score = float(row.get("score") or 0.0)
                out.append(ans)
            return out
        except Exception:
            return await self._fallback.decide(questions, text=text, images=images, state=state)
