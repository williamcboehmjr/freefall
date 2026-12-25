"""Dynamic OpenCode active-model resolver & Ollama-to-OpenAI-compatible chat adapter.

Lets Freefall's NOCA Planner, Clicker (Step Executor), Budget Extender, Assessor,
Local Chat, and Demo Learner reuse whatever model OpenCode is currently using —
with zero extra GPU VRAM usage.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import httpx

OPENCODE_DB_PATH = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
OPENCODE_CFG_PATH = Path.home() / ".config" / "opencode" / "opencode.json"

FALLBACK_BASE_URL = "http://127.0.0.1:8081/v1"
FALLBACK_MODEL = "qwen4-35b-a3b-custom-qwen4-35b-a3b-unbound"
FALLBACK_API_KEY = "strata-local"

_API_KEYS_BY_BASE_URL: dict[str, str] = {
    FALLBACK_BASE_URL.rstrip("/").lower(): FALLBACK_API_KEY,
}


def register_api_key(base_url: str, api_key: str) -> None:
    if base_url and api_key:
        _API_KEYS_BY_BASE_URL[base_url.rstrip("/").lower()] = api_key


def _lookup_api_key(base_url: str, explicit: str | None = None) -> str:
    if explicit:
        return explicit
    norm = (base_url or "").rstrip("/").lower()
    if norm in _API_KEYS_BY_BASE_URL:
        return _API_KEYS_BY_BASE_URL[norm]
    return os.environ.get("FREEFALL_OPENAI_API_KEY") or FALLBACK_API_KEY


def is_opencode_or_openai_provider(provider: str | None) -> bool:
    low = (provider or "").strip().lower()
    if not low:
        return False
    return (
        low == "opencode"
        or low == "opencode:active"
        or low.startswith("opencode:")
        or low.startswith("strata:")
        or low.startswith("openai:")
    )


def is_noca_provider(provider: str | None) -> bool:
    low = (provider or "").strip().lower()
    return low.startswith("ollama:") or is_opencode_or_openai_provider(low)


def _read_opencode_config() -> dict[str, Any]:
    if not OPENCODE_CFG_PATH.is_file():
        return {}
    try:
        return json.loads(OPENCODE_CFG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _read_latest_session_model() -> tuple[str, str, str]:
    """Return (provider_id, model_id, variant) from OpenCode's latest session_v2 row."""
    if not OPENCODE_DB_PATH.is_file():
        return "", "", ""
    try:
        uri = f"file:{OPENCODE_DB_PATH.as_posix()}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            row = con.execute(
                "SELECT model FROM session_v2 WHERE model IS NOT NULL AND model != '' "
                "ORDER BY time_updated DESC LIMIT 1"
            ).fetchone()
        finally:
            con.close()
        if not row or not row[0]:
            return "", "", ""
        raw = row[0]
        obj = json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, dict) else {})
        if not isinstance(obj, dict):
            return "", "", ""
        return (
            str(obj.get("providerID") or "").strip(),
            str(obj.get("id") or "").strip(),
            str(obj.get("variant") or "").strip(),
        )
    except Exception:
        return "", "", ""


def _resolve_provider_endpoint(cfg: dict[str, Any], provider_id: str) -> tuple[str, str]:
    providers = cfg.get("providers") or {}
    if not isinstance(providers, dict):
        return "", ""
    pinfo = providers.get(provider_id) or {}
    if not isinstance(pinfo, dict):
        return "", ""
    settings = pinfo.get("settings") or pinfo.get("options") or {}
    if not isinstance(settings, dict):
        settings = {}
    base_url = str(settings.get("baseURL") or settings.get("base_url") or "").strip().rstrip("/")
    api_key = str(settings.get("apiKey") or settings.get("api_key") or "").strip()
    return base_url, api_key


def resolve_opencode_active_model() -> dict[str, str]:
    """Resolve the model & endpoint OpenCode is currently using."""
    env_base = (os.environ.get("FREEFALL_OPENAI_BASE_URL") or "").strip().rstrip("/")
    env_model = (os.environ.get("FREEFALL_OPENAI_MODEL") or "").strip()
    env_key = (os.environ.get("FREEFALL_OPENAI_API_KEY") or "").strip()
    if env_base and env_model:
        key = env_key or FALLBACK_API_KEY
        register_api_key(env_base, key)
        return {
            "provider_id": "env",
            "model": env_model,
            "base_url": env_base,
            "api_key": key,
            "variant": "",
            "source": "env",
        }

    cfg = _read_opencode_config()
    provider_id, model_id, variant = _read_latest_session_model()
    source = "session_v2"

    if not model_id or not provider_id:
        default_spec = str(cfg.get("model") or "").strip()
        if "/" in default_spec:
            provider_id, model_id = default_spec.split("/", 1)
            provider_id, model_id = provider_id.strip(), model_id.strip()
            source = "opencode.json"

    base_url, api_key = _resolve_provider_endpoint(cfg, provider_id) if provider_id else ("", "")

    if not base_url:
        base_url = FALLBACK_BASE_URL
        if not api_key:
            api_key = FALLBACK_API_KEY
        if source != "session_v2":
            source = "fallback"
    if not model_id:
        model_id = FALLBACK_MODEL
        if not provider_id:
            provider_id = "strata"
        source = "fallback"
    if not api_key:
        api_key = env_key or FALLBACK_API_KEY

    register_api_key(base_url, api_key)
    return {
        "provider_id": provider_id or "strata",
        "model": model_id,
        "base_url": base_url,
        "api_key": api_key,
        "variant": variant,
        "source": source,
    }


def resolve_openai_target(provider: str) -> tuple[str, str, str]:
    """Resolve (base_url, model, api_key) for opencode:*, strata:*, or openai:* specs."""
    active = resolve_opencode_active_model()
    clean = (provider or "").strip()
    low = clean.lower()

    if low in ("", "opencode", "opencode:active"):
        return active["base_url"], active["model"], active["api_key"]

    if low.startswith("strata:"):
        model = clean.split(":", 1)[1].strip() or active["model"]
        cfg = _read_opencode_config()
        b_url, key = _resolve_provider_endpoint(cfg, "strata")
        base_url = b_url or FALLBACK_BASE_URL
        api_key = key or FALLBACK_API_KEY
        register_api_key(base_url, api_key)
        return base_url, model, api_key

    if low.startswith("opencode:") or low.startswith("openai:"):
        model = clean.split(":", 1)[1].strip()
        if not model or model.lower() == "active":
            return active["base_url"], active["model"], active["api_key"]
        return active["base_url"], model, active["api_key"]

    return active["base_url"], active["model"], active["api_key"]


def _convert_messages_ollama_to_openai(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    pending_call_ids: list[str] = []
    call_seq = 1

    for msg in messages:
        role = str(msg.get("role") or "user")
        raw_content = msg.get("content")
        images = msg.get("images") or []
        tcalls = msg.get("tool_calls") or []

        if role == "assistant" and tcalls:
            oai_calls: list[dict[str, Any]] = []
            for tc in tcalls:
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                name = str(fn.get("name") or "")
                args = fn.get("arguments")
                if isinstance(args, str):
                    args_str = args
                else:
                    args_str = json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False)
                cid = str(tc.get("id") or f"call_{call_seq}")
                call_seq += 1
                pending_call_ids.append(cid)
                oai_calls.append(
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": name, "arguments": args_str},
                    }
                )
            entry: dict[str, Any] = {
                "role": "assistant",
                "content": "" if raw_content is None else str(raw_content),
                "tool_calls": oai_calls,
            }
            out.append(entry)
            continue

        if role == "tool":
            cid = str(msg.get("tool_call_id") or "")
            if not cid and pending_call_ids:
                cid = pending_call_ids.pop(0)
            if not cid:
                cid = f"call_{call_seq}"
                call_seq += 1
            content_str = (
                raw_content
                if isinstance(raw_content, str)
                else json.dumps(raw_content, ensure_ascii=False)
            )
            out.append({"role": "tool", "tool_call_id": cid, "content": content_str})
            continue

        if images:
            parts: list[dict[str, Any]] = []
            if raw_content:
                parts.append({"type": "text", "text": str(raw_content)})
            for b64 in images:
                b64_s = str(b64 or "").strip()
                if not b64_s:
                    continue
                if b64_s.startswith("data:image/"):
                    url = b64_s
                else:
                    url = f"data:image/jpeg;base64,{b64_s}"
                parts.append({"type": "image_url", "image_url": {"url": url}})
            out.append({"role": role, "content": parts})
            continue

        out.append({"role": role, "content": "" if raw_content is None else str(raw_content)})

    return out


def _convert_response_openai_to_ollama(data: dict[str, Any]) -> dict[str, Any]:
    choices = data.get("choices") or []
    msg = (choices[0].get("message") or {}) if choices else {}
    raw_content = msg.get("content")
    if isinstance(raw_content, list):
        content_str = "".join(
            str(p.get("text") or "") for p in raw_content if isinstance(p, dict)
        )
    else:
        content_str = "" if raw_content is None else str(raw_content)

    thinking = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
    out_msg: dict[str, Any] = {
        "role": "assistant",
        "content": content_str,
    }
    if thinking:
        out_msg["thinking"] = thinking

    raw_calls = msg.get("tool_calls") or []
    if raw_calls:
        parsed_calls: list[dict[str, Any]] = []
        for tc in raw_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            fname = str(fn.get("name") or "")
            fargs = fn.get("arguments")
            if isinstance(fargs, str):
                try:
                    parsed_args = json.loads(fargs) if fargs.strip() else {}
                except Exception:
                    parsed_args = {}
            elif isinstance(fargs, dict):
                parsed_args = fargs
            else:
                parsed_args = {}
            if not isinstance(parsed_args, dict):
                parsed_args = {}
            parsed_calls.append({"function": {"name": fname, "arguments": parsed_args}})
        out_msg["tool_calls"] = parsed_calls

    return {"message": out_msg}


def openai_chat_as_ollama(
    base_url: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    api_key: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    fmt: Any = None,
    think: bool = False,
    num_predict: int = 512,
    timeout: float = 90.0,
) -> dict[str, Any]:
    """Call an OpenAI-compatible /chat/completions endpoint using Ollama's /api/chat contract."""
    oai_messages = _convert_messages_ollama_to_openai(messages)
    url = f"{base_url.rstrip('/')}/chat/completions"
    key = _lookup_api_key(base_url, api_key)
    max_tok = max(int(num_predict), 768 if think else int(num_predict))

    payload: dict[str, Any] = {
        "model": model,
        "messages": oai_messages,
        "temperature": 0.0,
        "max_tokens": max_tok,
        "stream": False,
        "enable_thinking": bool(think),
        "reasoning_effort": "low" if think else "off",
    }
    if tools is not None:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    elif fmt is not None:
        payload["response_format"] = {"type": "json_object"}
        # Ensure JSON instruction is present for strict OpenAI-compatible validators
        has_json_word = any("json" in str(m.get("content") or "").lower() for m in oai_messages if m.get("role") == "system")
        if not has_json_word:
            oai_messages.insert(0, {"role": "system", "content": "Respond with valid JSON only."})

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    }

    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, json=payload, headers=headers)
        if resp.status_code in (400, 422) and "response_format" in payload:
            payload.pop("response_format", None)
            resp = client.post(url, json=payload, headers=headers)

    if resp.status_code >= 400:
        raise RuntimeError(f"OpenAI-compat HTTP {resp.status_code} ({url}): {resp.text[:260]}")

    return _convert_response_openai_to_ollama(resp.json())
