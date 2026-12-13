"""LLM status, privacy-safe audit logging, and generation client."""
import json
import re
import time

import httpx
from jsonschema import Draft202012Validator

from . import embeddings, subscription
from .config import CFG
from .errors import LLMError, SubscriptionError, audit_event, merge_usage, sanitize_usage

__all__ = [
    "LLMError",
    "SubscriptionError",
    "audit_event",
    "chat",
    "chat_json",
    "chat_page",
    "embedding_status",
    "ensure_embed_model",
    "merge_usage",
    "ollama_status",
    "parse_json",
    "sanitize_usage",
    "status",
    "subscription_status",
]


def subscription_status() -> dict:
    """Inspect chatgpt-oauth socket state without triggering model calls or exposing credentials."""
    return subscription.get_status()


def _probe_ollama_tags() -> tuple[bool, list[str]]:
    try:
        r = httpx.get(f"{CFG['ollama_url']}/api/tags", timeout=1.5)
        r.raise_for_status()
        names = [m.get("name", "") for m in r.json().get("models", [])]
        return True, names
    except Exception:  # noqa: BLE001
        return False, []


def embedding_status() -> dict:
    """Report the last observed gateway result without polling external models."""
    if CFG["bridge_base_url"] or CFG["bridge_embedding_model"]:
        return embeddings.status()
    want = (CFG.get("embed_model") or "").strip()
    if not want:
        return {
            "configured": False,
            "mode": "keyword_only",
            "ready": False,
            "model": "",
            "ollama_online": False,
        }
    online, names = _probe_ollama_tags()
    ready = online and (want in names or f"{want}:latest" in names)
    return {
        "configured": True,
        "mode": "hybrid" if ready else "keyword_fallback",
        "ready": ready,
        "model": want,
        "ollama_online": online,
    }


def ollama_status() -> dict:
    """Probe Ollama only when the user explicitly opted into llm_provider == 'ollama'."""
    want = (CFG.get("ollama_model") or CFG.get("model") or "").strip()
    if CFG.get("llm_provider") != "ollama":
        return {
            "ollama": False,
            "model": want,
            "model_available": False,
            "models": [],
            "enabled": False,
        }
    online, names = _probe_ollama_tags()
    available = online and bool(want) and (want in names or f"{want}:latest" in names)
    return {
        "ollama": online,
        "model": want,
        "model_available": available,
        "models": names,
        "enabled": True,
    }


def status() -> dict:
    provider = CFG.get("llm_provider", "subscription")
    emb_status = embedding_status()
    if provider == "ollama":
        ol = ollama_status()
        generation_ready = bool(ol["model_available"])
        return {
            "provider": "ollama",
            "generation_ready": generation_ready,
            "model": ol["model"],
            "subscription": None,
            "ollama": ol["ollama"],
            "model_available": generation_ready,
            "models": ol["models"],
            "embedding": emb_status,
        }

    sub = subscription.get_status()
    model = sub["selected_model"]
    generation_ready = bool(
        sub["service_online"]
        and sub["connection"] == "connected"
        and sub["plan_authorized"]
        and not sub.get("pause_reason")
        and not sub.get("usage_paused")
        and bool(model)
        and sub.get("model_valid") is not False
    )
    return {
        "provider": "subscription",
        "generation_ready": generation_ready,
        "model": model,
        "subscription": sub,
        "ollama": False,
        "model_available": generation_ready,
        "models": [],
        "embedding": emb_status,
    }


def chat(
    messages: list[dict],
    fmt=None,
    temperature: float = 0.2,
    timeout: float = 900,
    on_progress=None,
    meta: dict | None = None,
) -> str:
    """Run text generation when explicitly requested by the user."""
    provider = CFG.get("llm_provider", "subscription")
    if provider != "ollama":
        schema = fmt if isinstance(fmt, dict) else None
        res = subscription.generate_text(
            messages,
            schema=schema,
            task_type=(meta or {}).get("task_type") or "chat",
            request_id=(meta or {}).get("request_id"),
            model=(meta or {}).get("model"),
            timeout=timeout,
            on_progress=on_progress,
        )
        if meta is not None:
            meta["request_id"] = res.request_id
            if res.upstream_request_id:
                meta["upstream_request_id"] = res.upstream_request_id
            if res.usage is not None:
                meta["usage"] = res.usage
        return res.text

    started = time.monotonic()
    model_name = (CFG.get("ollama_model") or CFG.get("model") or "").strip()
    payload = {
        "model": model_name,
        "messages": messages,
        "stream": on_progress is not None,
        "options": {"num_ctx": CFG["num_ctx"], "temperature": temperature},
    }
    if fmt is not None:
        payload["format"] = fmt
    if CFG.get("think") is not None:
        payload["think"] = CFG["think"]
    meta = meta if meta is not None else {}
    try:
        content = _post(payload, timeout, on_progress, meta)
    except LLMError as e:
        if "think" in payload and "think" in str(e).lower():
            payload.pop("think")
            content = _post(payload, timeout, on_progress, meta)
        else:
            audit_event(
                task_type="chat",
                status="error",
                model=model_name or None,
                duration_ms=round((time.monotonic() - started) * 1000, 1),
                error_code="ollama_error",
            )
            raise
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
    audit_event(
        task_type="chat",
        status="ok",
        model=model_name or None,
        duration_ms=round((time.monotonic() - started) * 1000, 1),
    )
    return content


def _post(payload: dict, timeout: float, on_progress, meta: dict) -> str:
    try:
        if not payload["stream"]:
            r = httpx.post(f"{CFG['ollama_url']}/api/chat", json=payload, timeout=timeout)
            if r.status_code != 200:
                raise LLMError(f"Ollama returned HTTP {r.status_code}")
            d = r.json()
            meta["done_reason"] = d.get("done_reason")
            return d.get("message", {}).get("content", "")
        parts = []
        with httpx.stream("POST", f"{CFG['ollama_url']}/api/chat", json=payload, timeout=timeout) as r:
            if r.status_code != 200:
                raise LLMError(f"Ollama returned HTTP {r.status_code}")
            for line in r.iter_lines():
                if not line.strip():
                    continue
                chunk = json.loads(line)
                if chunk.get("error"):
                    raise LLMError("Ollama returned an error")
                parts.append(chunk.get("message", {}).get("content", ""))
                if chunk.get("done"):
                    meta["done_reason"] = chunk.get("done_reason")
                on_progress(sum(len(x) for x in parts))
        return "".join(parts)
    except httpx.ConnectError as e:
        raise LLMError("Cannot reach Ollama. Is it running? (ollama serve)") from e
    except httpx.TimeoutException as e:
        raise LLMError(f"Ollama did not answer within {int(timeout // 60)} minutes.") from e


CUT_OFF = (
    "Model answer was cut off because it ran out of room. Try again with fewer papers or pages, "
    "or raise num_ctx in config.json."
)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("Non-finite JSON number")


def parse_json(raw: str):
    """Never infer missing fields, delimiters, or the end of a truncated answer."""
    return json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant)


def validate_result(data, schema: dict):
    if not isinstance(data, dict) or not Draft202012Validator(schema).is_valid(data):
        raise ValueError("Schema mismatch")
    for key in ("one_line_summary", "body_markdown", "summary"):
        if key in schema.get("required", []) and not data[key].strip():
            raise ValueError("Empty content")
    # Reject unpaired surrogates before persisting the result.
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return data


def chat_json(messages: list[dict], schema: dict, temperature: float = 0.1, on_progress=None,
              *, request_id=None, model=None, task_type: str | None = None,
              meta: dict | None = None) -> dict:
    if CFG.get("llm_provider") == "ollama" and "body_markdown" in (schema.get("properties") or {}):
        try:
            return validate_result(chat_page(messages, temperature, on_progress), schema)
        except ValueError as exc:
            raise LLMError("Invalid or incomplete page response.") from exc
    is_subscription = CFG.get("llm_provider", "subscription") != "ollama"
    max_attempts = 1 if is_subscription else 2
    raw = ""
    call_meta: dict = {}
    for attempt in range(max_attempts):
        call_meta = {"request_id": request_id, "model": model}
        if task_type:
            call_meta["task_type"] = task_type
        msgs = messages if attempt == 0 else messages + [
            {"role": "assistant", "content": raw[:3000]},
            {
                "role": "user",
                "content": (
                    "That answer could not be read as JSON. Answer again with ONLY the JSON object "
                    "described, nothing before or after it, and keep every text field short."
                ),
            },
        ]
        raw = chat(msgs, fmt=schema, temperature=temperature if attempt == 0 else 0.0,
                   on_progress=on_progress, meta=call_meta)
        if meta is not None:
            for k in ("request_id", "upstream_request_id", "usage"):
                if k in call_meta:
                    meta[k] = call_meta[k]
        try:
            return validate_result(parse_json(raw), schema)
        except (ValueError, RecursionError):
            pass
        audit_event(
            task_type=task_type or "chat_json",
            status="invalid_json",
            request_id=call_meta.get("request_id"),
            upstream_request_id=call_meta.get("upstream_request_id"),
            error_code=f"attempt_{attempt + 1}",
        )
    if is_subscription:
        raise LLMError("Invalid or incomplete structured response. Review before retrying.")
    raise LLMError(
        "Model answer could not be parsed as valid JSON on retry. "
        + (CUT_OFF if call_meta.get("done_reason") == "length" else "Try again or simplify the request.")
    )


PAGE_FORMAT = (
    "\n\nANSWER FORMAT: reply in plain markdown, NOT JSON and not in a code block. First write the complete "
    "page body. Then, on the very last line, write `SUMMARY:` followed by one sentence."
)


def chat_page(messages: list[dict], temperature: float = 0.2, on_progress=None) -> dict:
    """Request a markdown wiki page with a trailing SUMMARY line. Returns {body_markdown, summary}."""
    msgs = [dict(m) for m in messages]
    sys_i = next((i for i, m in enumerate(msgs) if m["role"] == "system"), None)
    if sys_i is None:
        msgs.insert(0, {"role": "system", "content": PAGE_FORMAT.strip()})
    else:
        msgs[sys_i]["content"] += PAGE_FORMAT
    meta: dict = {}
    raw = chat(msgs, temperature=temperature, on_progress=on_progress, meta=meta)
    if meta.get("done_reason") == "length":
        audit_event(task_type="chat_page", status="error", error_code="output_cut_off")
        raise LLMError(CUT_OFF)
    t = re.sub(r"^```(?:markdown|md)?\s*\n|\n```\s*$", "", raw.strip())
    if t.startswith("{"):
        try:
            d = parse_json(t)
            if isinstance(d, dict) and d.get("body_markdown"):
                return {"body_markdown": d["body_markdown"], "summary": d.get("summary", "")}
        except (ValueError, RecursionError):
            pass
        raise LLMError("Invalid structured page response.")
    summary = ""
    m = list(re.finditer(r"^\s*\**SUMMARY\**\s*:\**\s*(.+)$", t, re.M | re.I))
    if m:
        summary = m[-1].group(1).strip()
        t = t[: m[-1].start()].rstrip()
    t = re.sub(r"\n-{3,}\s*$", "", t).rstrip()
    if not t:
        audit_event(
            task_type="chat_page",
            status="error",
            request_id=meta.get("request_id"),
            upstream_request_id=meta.get("upstream_request_id"),
            error_code="empty_page",
        )
        raise LLMError("Model returned an empty page. Try again.")
    return {"body_markdown": t, "summary": summary}


def ensure_embed_model() -> str:
    """Check or optionally pull the local embedding model. Returns 'keyword-only' when unconfigured."""
    want = (CFG.get("embed_model") or "").strip()
    if not want:
        return "keyword-only"
    st = embedding_status()
    if not st["ollama_online"]:
        return "ollama-offline"
    if st["ready"]:
        return "ready"
    if not CFG.get("auto_pull_embed_model", False):
        return "missing"
    print(f"[llm] Downloading embedding model {want} (one time)...")
    try:
        r = httpx.post(f"{CFG['ollama_url']}/api/pull", json={"model": want, "stream": False}, timeout=3600)
        ok = r.status_code == 200
        print(f"[llm] Embedding model download {'finished' if ok else 'failed'}")
        return "ready" if ok else "failed"
    except Exception as e:  # noqa: BLE001
        print(f"[llm] Embedding model download failed: {e}")
        return "failed"
