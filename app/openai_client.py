"""Standard OpenAI API client (/v1/models, /v1/responses, and /v1/chat/completions fallback)."""
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
import json
import re
import threading
import time
from urllib.parse import urlsplit, urlunsplit
import uuid

import httpx

from . import db
from .config import CFG
from .errors import SubscriptionError, audit_event, make_subscription_error, sanitize_usage

USAGE_HELP_URL = "https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites"

_SETTING_OPENAI_MODEL = "openai_model"
_SETTING_USAGE_PAUSED = "openai_usage_paused"
_SETTING_REASONING = "openai_reasoning_effort"
# Choices offered in the model dialog; "default" sends no reasoning parameter.
REASONING_CHOICES = ("default", "low", "medium", "high")
_USAGE_LIMIT_CODE = "subscription_sharing_usage_limit_exceeded"

_MODEL_ID_RE = re.compile(r"^[!-~]{1,128}$")
_UPSTREAM_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CLEAR_CATALOG_CODES = frozenset(
    {
        "not_connected",
        "reauth_required",
        "invalid_grant",
        "plan_not_authorized",
        "model_not_available",
        "invalid_client",
        "upstream_unauthorized",
    }
)

_state_lock = threading.Lock()
_catalog_models: list[dict[str, str]] | None = None
_last_error: str = ""


@dataclass
class GenerationResult:
    text: str
    request_id: str
    model: str
    upstream_request_id: str | None = None
    usage: dict[str, int] | None = None
    done_reason: str | None = None
    web_sources: list[dict[str, str]] | None = None


def reset_state() -> None:
    """Clear in-memory OpenAI model catalog and cached error state."""
    global _catalog_models, _last_error
    with _state_lock:
        _catalog_models = None
        _last_error = ""


def _clear_catalog() -> None:
    global _catalog_models
    with _state_lock:
        _catalog_models = None


def _set_last_error(message: str) -> None:
    global _last_error
    with _state_lock:
        _last_error = message


def _is_usage_paused() -> bool:
    return db.get_setting(_SETTING_USAGE_PAUSED).strip() == "paused"


def _mark_usage_paused() -> None:
    db.set_setting(_SETTING_USAGE_PAUSED, "paused")


def _clear_usage_pause() -> None:
    db.delete_setting(_SETTING_USAGE_PAUSED)


def effective_base_url() -> str:
    return (CFG.get("openai_base_url") or "").strip().rstrip("/")


def is_configured() -> bool:
    base = effective_base_url()
    if not base:
        return False
    parsed = urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if (CFG.get("openai_api_key") or "").strip():
        return True
    return parsed.hostname.lower() in _LOOPBACK_HOSTS


def _public_base_url() -> str:
    base = effective_base_url()
    if not base:
        return ""
    parsed = urlsplit(base)
    if not parsed.scheme or not parsed.hostname:
        return ""
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    return urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))


def get_reasoning_effort() -> str:
    """The effort chosen in the model dialog, else LITERATURE_LAB_REASONING_EFFORT; "" = endpoint default."""
    saved = db.get_setting(_SETTING_REASONING).strip()
    if saved == "default":
        return ""
    if saved in REASONING_CHOICES:
        return saved
    return CFG.get("reasoning_effort") or ""


def select_reasoning_effort(effort: str) -> dict:
    effort = (effort or "").strip().lower()
    if effort not in REASONING_CHOICES:
        raise make_subscription_error("invalid_request", http_status=400, action="fix_request",
                                      message="Reasoning effort must be default, low, medium or high.")
    db.set_setting(_SETTING_REASONING, effort)
    return get_status()


def get_selected_model() -> str:
    saved = db.get_setting(_SETTING_OPENAI_MODEL).strip()
    if saved:
        return saved
    return (CFG.get("openai_model") or "").strip()


def _headers(*, accept_sse: bool = False) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if accept_sse:
        headers["Accept"] = "text/event-stream"
    api_key = (CFG.get("openai_api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _client(timeout: float | httpx.Timeout) -> httpx.Client:
    return httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False)


def _sanitize_upstream_id(val: object) -> str | None:
    if isinstance(val, str):
        cleaned = val.strip()
        if _UPSTREAM_ID_RE.fullmatch(cleaned):
            return cleaned
    return None


def _guidance_text(st: dict) -> str:
    if not st["configured"]:
        return (
            "Set OPENAI_BASE_URL and OPENAI_API_KEY in .env or environment variables to enable "
            "OpenAI API generation. Local library, metadata, and page search continue working offline."
        )
    if st.get("usage_paused"):
        return (
            "Usage limit reached. Review your upstream account usage limits, "
            "then confirm Resume before sending new requests."
        )
    if st.get("last_error"):
        return str(st["last_error"])
    if not st["selected_model"]:
        return "Configured. Select a model from /v1/models or enter a model ID below."
    if st["model_valid"] is False:
        return "Saved model was not listed by /v1/models (custom model IDs can still be used if supported)."
    return "OpenAI API endpoint configured and ready."


def get_status() -> dict:
    configured = is_configured()
    selected_model = get_selected_model()
    usage_paused = configured and _is_usage_paused()
    with _state_lock:
        last_error = _last_error if configured else ""
        catalog = list(_catalog_models) if (_catalog_models is not None and configured) else None

    if catalog is None:
        model_valid = None
    else:
        model_valid = bool(selected_model) and any(m["slug"] == selected_model for m in catalog)

    st = {
        "configured": configured,
        "base_url": _public_base_url() if configured else "",
        "selected_model": selected_model,
        "model_valid": model_valid,
        "usage_paused": usage_paused,
        "pause_reason": _USAGE_LIMIT_CODE if usage_paused else None,
        "last_error": last_error,
        "usage_help_url": USAGE_HELP_URL,
        "reasoning_effort": get_reasoning_effort(),
        "reasoning_choices": list(REASONING_CHOICES),
    }
    st["guidance"] = _guidance_text(st)
    return st


def resume_usage() -> dict:
    """Clear local usage pause / error state after explicit user confirmation."""
    _clear_usage_pause()
    _set_last_error("")
    return get_status()


def _extract_error_fields(body: object) -> tuple[str, str | None, str | None]:
    if not isinstance(body, dict):
        return "", None, None
    err_obj = body.get("error") if isinstance(body.get("error"), dict) else body
    code = str(err_obj.get("code") or err_obj.get("type") or body.get("code") or "").strip()
    action = str(err_obj.get("action") or body.get("action") or "").strip() or None
    req_id = _sanitize_upstream_id(err_obj.get("request_id") or body.get("request_id"))
    return code, action, req_id


def _read_error_code(resp: httpx.Response) -> str:
    try:
        resp.read()
        code, _, _ = _extract_error_fields(resp.json())
        return code
    except (httpx.HTTPError, ValueError):
        return ""


def _parse_http_error(
    resp: httpx.Response,
    *,
    request_id: str | None = None,
    for_models: bool = False,
) -> SubscriptionError:
    try:
        resp.read()
    except httpx.HTTPError:
        pass
    upstream_id = _sanitize_upstream_id(resp.headers.get("x-request-id"))
    try:
        body = resp.json()
    except ValueError:
        body = None

    raw_code, raw_action, body_uid = _extract_error_fields(body)
    upstream_id = body_uid or upstream_id

    if raw_code in _CLEAR_CATALOG_CODES:
        _clear_catalog()

    if raw_code == _USAGE_LIMIT_CODE or raw_action == "manage_usage":
        _mark_usage_paused()
        err = make_subscription_error(
            _USAGE_LIMIT_CODE,
            action="manage_usage",
            http_status=429,
            request_id=request_id,
            upstream_request_id=upstream_id,
        )
    elif raw_code == "busy" or resp.status_code == 409:
        err = make_subscription_error(
            "busy",
            action="retry_later",
            http_status=409,
            request_id=request_id,
            upstream_request_id=upstream_id,
        )
    elif raw_code == "model_not_available":
        err = make_subscription_error(
            "model_not_available",
            action="choose_model",
            http_status=404 if resp.status_code == 404 else 400,
            request_id=request_id,
            upstream_request_id=upstream_id,
        )
    elif resp.status_code == 401 or raw_code in ("upstream_unauthorized", "not_connected", "reauth_required"):
        err = make_subscription_error(
            "upstream_unauthorized",
            http_status=401,
            action="check_auth",
            message="OpenAI API rejected authentication (HTTP 401). Check OPENAI_API_KEY.",
            request_id=request_id,
            upstream_request_id=upstream_id,
        )
    elif resp.status_code == 403 or raw_code in ("upstream_forbidden", "plan_not_authorized"):
        err = make_subscription_error(
            "upstream_forbidden",
            http_status=403,
            action="check_permissions",
            message="OpenAI API denied access (HTTP 403). Check key permissions.",
            request_id=request_id,
            upstream_request_id=upstream_id,
        )
    elif resp.status_code == 404:
        target = "/v1/models" if for_models else "Model or OpenAI API endpoint"
        err = make_subscription_error(
            "model_not_available",
            http_status=404,
            action="choose_model",
            message=f"{target} not found (HTTP 404). Verify OPENAI_BASE_URL and selected model.",
            request_id=request_id,
            upstream_request_id=upstream_id,
        )
    elif resp.status_code == 413:
        err = make_subscription_error(
            "payload_too_large",
            http_status=413,
            action="fix_request",
            message="Request exceeds upstream payload size limit (HTTP 413).",
            request_id=request_id,
            upstream_request_id=upstream_id,
        )
    elif resp.status_code == 429:
        err = make_subscription_error(
            "upstream_rate_limited",
            http_status=429,
            action="retry_later",
            message="OpenAI API rate limit reached (HTTP 429). Pause and retry later.",
            request_id=request_id,
            upstream_request_id=upstream_id,
        )
    elif resp.status_code in (400, 422):
        err = make_subscription_error(
            "invalid_request",
            http_status=resp.status_code,
            action="fix_request",
            message=f"OpenAI API rejected the request parameters (HTTP {resp.status_code}).",
            request_id=request_id,
            upstream_request_id=upstream_id,
        )
    else:
        code = "upstream_unavailable" if resp.status_code >= 500 else "upstream_http_error"
        err = make_subscription_error(
            code,
            http_status=resp.status_code if 400 <= resp.status_code < 600 else 502,
            action="retry_later",
            message=f"OpenAI API returned HTTP {resp.status_code}.",
            request_id=request_id,
            upstream_request_id=upstream_id,
        )
    _set_last_error(str(err))
    return err


def fetch_models() -> dict:
    """Fetch generation models from GET <base_url>/models (excluding embedding models)."""
    global _catalog_models
    if not is_configured():
        raise make_subscription_error(
            "service_offline",
            http_status=503,
            action="check_auth",
            message="OpenAI API is not configured. Set OPENAI_BASE_URL and OPENAI_API_KEY.",
        )

    started = time.monotonic()
    url = f"{effective_base_url()}/models"
    try:
        with _client(15.0) as client:
            resp = client.get(url, headers=_headers())
    except httpx.HTTPError:
        err = make_subscription_error(
            "model_catalog_unavailable",
            http_status=502,
            action="retry_later",
            message="Could not reach OpenAI /v1/models endpoint.",
        )
        _set_last_error(str(err))
        audit_event(
            task_type="list_models",
            status="error",
            duration_ms=round((time.monotonic() - started) * 1000, 1),
            error_code="model_catalog_unavailable",
        )
        raise err from None

    if resp.status_code != 200:
        err = _parse_http_error(resp, for_models=True)
        audit_event(
            task_type="list_models",
            status="error",
            duration_ms=round((time.monotonic() - started) * 1000, 1),
            upstream_request_id=err.upstream_request_id,
            error_code=err.code,
        )
        raise err

    try:
        body = resp.json()
        rows = body.get("data") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise ValueError
    except ValueError:
        err = make_subscription_error(
            "invalid_model_catalog",
            http_status=502,
            action="retry_later",
            message="OpenAI /v1/models returned invalid JSON.",
        )
        _set_last_error(str(err))
        raise err from None

    seen: set[str] = set()
    models: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("id")
        if not isinstance(raw_id, str):
            continue
        slug = raw_id.strip()
        if not slug or "embedding" in slug.lower() or not _MODEL_ID_RE.fullmatch(slug) or slug in seen:
            continue
        seen.add(slug)
        display = row.get("name") if isinstance(row.get("name"), str) and row["name"].strip() else slug
        models.append({"slug": slug, "display_name": display})

    models.sort(key=lambda item: item["slug"])
    with _state_lock:
        _catalog_models = models
        _last_error = ""

    selected_model = get_selected_model()
    selected_valid = bool(selected_model) and any(m["slug"] == selected_model for m in models)
    return {
        "models": models,
        "selected_model": selected_model,
        "selected_valid": selected_valid,
    }


def select_model(model: str) -> dict:
    """Validate syntax and persist the active OpenAI model ID."""
    if not is_configured():
        raise make_subscription_error(
            "service_offline",
            http_status=503,
            action="check_auth",
            message="OpenAI API is not configured. Set OPENAI_BASE_URL and OPENAI_API_KEY.",
        )
    cleaned = model.strip()
    if not cleaned or not _MODEL_ID_RE.fullmatch(cleaned):
        raise make_subscription_error(
            "model_not_available",
            http_status=400,
            action="choose_model",
            message="Model ID must be 1–128 visible ASCII characters.",
        )

    db.set_setting(_SETTING_OPENAI_MODEL, cleaned)
    _set_last_error("")
    with _state_lock:
        models = list(_catalog_models) if _catalog_models is not None else []
    return {
        "selected_model": cleaned,
        "selected_valid": True if not models else any(m["slug"] == cleaned for m in models),
        "models": models,
    }


def _extract_usage(raw: object) -> dict[str, int] | None:
    """Normalize both OpenAI Responses API and Chat Completions usage objects."""
    if type(raw) is not dict:
        return None
    mapped: dict[str, int] = {}

    inp = raw.get("input_tokens")
    if type(inp) is not int:
        inp = raw.get("prompt_tokens")
    if type(inp) is int and inp >= 0:
        mapped["input_tokens"] = inp

    out = raw.get("output_tokens")
    if type(out) is not int:
        out = raw.get("completion_tokens")
    if type(out) is int and out >= 0:
        mapped["output_tokens"] = out

    total = raw.get("total_tokens")
    if type(total) is int and total >= 0:
        mapped["total_tokens"] = total
    elif "input_tokens" in mapped and "output_tokens" in mapped:
        mapped["total_tokens"] = mapped["input_tokens"] + mapped["output_tokens"]

    input_details = raw.get("input_tokens_details")
    prompt_details = raw.get("prompt_tokens_details")
    cached = raw.get("cached_tokens")
    if type(cached) is not int and isinstance(input_details, dict):
        cached = input_details.get("cached_tokens")
    if type(cached) is not int and isinstance(prompt_details, dict):
        cached = prompt_details.get("cached_tokens")
    if type(cached) is int and cached >= 0:
        mapped["cached_tokens"] = cached

    output_details = raw.get("output_tokens_details")
    comp_details = raw.get("completion_tokens_details")
    reasoning = raw.get("reasoning_tokens")
    if type(reasoning) is not int and isinstance(output_details, dict):
        reasoning = output_details.get("reasoning_tokens")
    if type(reasoning) is not int and isinstance(comp_details, dict):
        reasoning = comp_details.get("reasoning_tokens")
    if type(reasoning) is int and reasoning >= 0:
        mapped["reasoning_tokens"] = reasoning

    return sanitize_usage(mapped)


def _normalize_messages(messages: list[dict], *, schema: dict | None, request_id: str) -> tuple[str | None, list[dict[str, str]]]:
    system_parts: list[str] = []
    input_messages: list[dict[str, str]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            raise make_subscription_error("invalid_request", request_id=request_id)
        role = msg.get("role")
        raw_content = msg.get("content")
        if role not in ("system", "user", "assistant") or not isinstance(raw_content, str):
            raise make_subscription_error("invalid_request", request_id=request_id)
        content = raw_content.replace("\x00", "")
        if not content.strip():
            continue
        if role == "system":
            system_parts.append(content)
        else:
            input_messages.append({"role": role, "content": content})

    if not input_messages:
        raise make_subscription_error(
            "invalid_request",
            http_status=400,
            action="fix_request",
            message="Request must contain at least one user or assistant message.",
            request_id=request_id,
        )

    if schema is not None:
        system_parts.append(
            "Respond ONLY with a single valid JSON object matching this schema "
            "(no markdown fences or commentary). Inside JSON strings, escape every backslash as \\\\ "
            "(including in LaTeX):\n"
            + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
        )

    instructions = "\n\n".join(system_parts) if system_parts else None
    return instructions, input_messages


def _build_responses_body(
    instructions: str | None,
    input_messages: list[dict[str, str]],
    *,
    model: str,
    tools: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    body: dict[str, object] = {
        "model": model,
        "input": input_messages,
        "store": False,
        "stream": True,
    }
    if instructions:
        body["instructions"] = instructions
    if tools:
        body["tools"] = tools
    if effort := get_reasoning_effort():
        body["reasoning"] = {"effort": effort}
    return body


def _build_chat_completions_body(
    instructions: str | None,
    input_messages: list[dict[str, str]],
    *,
    model: str,
    temperature: float | None,
    include_usage: bool,
) -> dict[str, object]:
    msgs = list(input_messages)
    if instructions:
        msgs.insert(0, {"role": "system", "content": instructions})
    body: dict[str, object] = {
        "model": model,
        "messages": msgs,
        "stream": True,
    }
    if include_usage:
        body["stream_options"] = {"include_usage": True}
    if temperature is not None:
        body["temperature"] = temperature
    if effort := get_reasoning_effort():
        body["reasoning_effort"] = effort
    return body


def _iter_sse_frames(lines: Iterator[str]) -> Iterator[tuple[str, str]]:
    event_name: str | None = None
    data_lines: list[str] = []
    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if line == "":
            if data_lines:
                yield (event_name or "", "\n".join(data_lines))
                event_name = None
                data_lines = []
            else:
                event_name = None
            continue
        if line.startswith(":"):
            continue
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "event":
            event_name = value
        elif field == "data":
            data_lines.append(value)
    if data_lines:
        yield (event_name or "", "\n".join(data_lines))


def sanitize_web_url(raw: object) -> str | None:
    """Allow only safe HTTP(S) URLs with a valid hostname for external citations."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 2048 or any(ord(ch) <= 32 or ord(ch) == 127 for ch in cleaned):
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    return cleaned


def _extract_web_sources(
    output: object,
    extra_annotations: list[dict] | None = None,
) -> list[dict[str, str]]:
    seen: set[str] = set()
    sources: list[dict[str, str]] = []

    def _add(raw_url: object, raw_title: object) -> None:
        url = sanitize_web_url(raw_url)
        if not url or url in seen:
            return
        seen.add(url)
        host = urlsplit(url).hostname or url
        title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else host
        sources.append({"title": title[:240], "url": url})

    def _consume_annotation(ann: object) -> None:
        if not isinstance(ann, dict):
            return
        if ann.get("type") == "url_citation":
            nested = ann.get("url_citation") if isinstance(ann.get("url_citation"), dict) else {}
            _add(ann.get("url") or nested.get("url"), ann.get("title") or nested.get("title"))

    for ann in extra_annotations or ():
        _consume_annotation(ann)

    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        for ann in part.get("annotations") or ():
                            _consume_annotation(ann)
            action = item.get("action")
            if item.get("type") == "web_search_call" and isinstance(action, dict):
                for src in action.get("sources") or ():
                    if isinstance(src, dict):
                        _add(src.get("url"), src.get("title"))

    return sources


def _extract_response_output_text(output: object) -> str:
    if not isinstance(output, list):
        return ""
    texts: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])
    return "".join(texts)


def _extract_chat_delta_text(delta: object) -> str:
    if not isinstance(delta, dict):
        return ""
    content = delta.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return ""


class OpenAIStreamSession:
    """Holds an active /v1/responses or /v1/chat/completions SSE response until closed."""

    def __init__(
        self,
        *,
        stack: ExitStack,
        response: httpx.Response,
        protocol: str,
        request_id: str,
        model: str,
        upstream_request_id: str | None,
        task_type: str,
        started: float,
    ) -> None:
        self._stack = stack
        self._response = response
        self.protocol = protocol
        self.request_id = request_id
        self.model = model
        self.upstream_request_id = upstream_request_id
        self._task_type = task_type
        self._started = started
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._stack.close()

    def __enter__(self) -> "OpenAIStreamSession":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _finish(
        self,
        *,
        text: str,
        usage: dict[str, int] | None,
        done_reason: str | None = None,
        web_sources: list[dict[str, str]] | None = None,
    ) -> dict[str, object]:
        _clear_usage_pause()
        _set_last_error("")
        duration_ms = round((time.monotonic() - self._started) * 1000, 1)
        audit_event(
            task_type=self._task_type,
            status="completed",
            request_id=self.request_id,
            model=self.model,
            duration_ms=duration_ms,
            upstream_request_id=self.upstream_request_id,
            usage=usage,
        )
        db.record_subscription_usage(
            request_id=self.request_id,
            upstream_request_id=self.upstream_request_id,
            task_type=self._task_type,
            model=self.model,
            usage=usage,
            duration_ms=duration_ms,
        )
        payload: dict[str, object] = {
            "request_id": self.request_id,
            "model": self.model,
            "text": text,
        }
        if self.upstream_request_id is not None:
            payload["upstream_request_id"] = self.upstream_request_id
        if usage is not None:
            payload["usage"] = usage
        if done_reason is not None:
            payload["done_reason"] = done_reason
        if web_sources:
            payload["web_sources"] = web_sources
        return payload

    def _raise_stream_error(self, err: SubscriptionError, *, status: str = "error") -> None:
        _set_last_error(str(err))
        audit_event(
            task_type=self._task_type,
            status=status,
            request_id=self.request_id,
            model=self.model,
            duration_ms=round((time.monotonic() - self._started) * 1000, 1),
            upstream_request_id=err.upstream_request_id or self.upstream_request_id,
            error_code=err.code,
        )
        raise err

    def _iter_responses_events(self) -> Iterator[tuple[str, dict[str, object]]]:
        parts: list[str] = []
        seen_annotations: list[dict] = []
        terminal_seen = False

        try:
            for event_name, raw_data in _iter_sse_frames(self._response.iter_lines()):
                if raw_data.strip() == "[DONE]":
                    break
                try:
                    chunk = json.loads(raw_data)
                except ValueError:
                    self._raise_stream_error(
                        make_subscription_error(
                            "invalid_response_stream",
                            http_status=502,
                            action="check_result",
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    )
                if not isinstance(chunk, dict):
                    self._raise_stream_error(
                        make_subscription_error(
                            "invalid_response_stream",
                            http_status=502,
                            action="check_result",
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    )

                ev = str(chunk.get("type") or event_name or "")
                resp_obj = chunk.get("response") if isinstance(chunk.get("response"), dict) else None
                if resp_obj is not None:
                    self.upstream_request_id = _sanitize_upstream_id(resp_obj.get("id")) or self.upstream_request_id
                else:
                    self.upstream_request_id = _sanitize_upstream_id(chunk.get("id")) or self.upstream_request_id

                if ev in ("response.web_search_call.in_progress", "response.web_search_call.searching"):
                    yield "status", {"stage": "web_search", "message": "Searching the web…"}
                elif ev == "response.output_text.annotation.added":
                    ann = chunk.get("annotation")
                    if isinstance(ann, dict):
                        seen_annotations.append(ann)
                elif ev == "response.output_text.delta":
                    delta = chunk.get("delta")
                    if isinstance(delta, str) and delta:
                        parts.append(delta)
                        yield "delta", {"request_id": self.request_id, "text": delta}
                elif ev == "response.output_text.done":
                    if not parts and isinstance(chunk.get("text"), str) and chunk["text"]:
                        parts.append(chunk["text"])
                elif ev == "response.completed":
                    terminal_seen = True
                    usage = _extract_usage((resp_obj or {}).get("usage") or chunk.get("usage"))
                    text = "".join(parts)
                    if not text and resp_obj is not None:
                        text = _extract_response_output_text(resp_obj.get("output"))
                    web_sources = _extract_web_sources((resp_obj or {}).get("output"), seen_annotations)
                    yield "done", self._finish(text=text, usage=usage, web_sources=web_sources)
                    return
                elif ev == "response.incomplete":
                    terminal_seen = True
                    self._raise_stream_error(
                        make_subscription_error(
                            "response_incomplete",
                            http_status=502,
                            action="check_result",
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    )
                elif ev in ("response.failed", "error"):
                    terminal_seen = True
                    err_src = (resp_obj.get("error") if resp_obj else None) or chunk
                    code, action, _ = _extract_error_fields(err_src)
                    code = code or "response_error"
                    if code in _CLEAR_CATALOG_CODES:
                        _clear_catalog()
                    if code == _USAGE_LIMIT_CODE or action == "manage_usage":
                        _mark_usage_paused()
                        err = make_subscription_error(
                            _USAGE_LIMIT_CODE,
                            action="manage_usage",
                            http_status=429,
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    elif code == "busy":
                        err = make_subscription_error(
                            "busy",
                            action="retry_later",
                            http_status=409,
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    elif "rate_limit" in code.lower() or code == "upstream_rate_limited":
                        err = make_subscription_error(
                            "upstream_rate_limited",
                            action="retry_later",
                            http_status=429,
                            message="OpenAI API rate limit reached mid-stream.",
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    else:
                        err = make_subscription_error(
                            code if code != "error" else "response_error",
                            action=action,
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    self._raise_stream_error(err)
        except SubscriptionError:
            raise
        except (httpx.HTTPError, OSError):
            self._raise_stream_error(
                make_subscription_error(
                    "result_unknown",
                    http_status=502,
                    action="check_result",
                    request_id=self.request_id,
                    upstream_request_id=self.upstream_request_id,
                    partial_received=bool(parts),
                ),
                status="result_unknown",
            )

        if not terminal_seen:
            self._raise_stream_error(
                make_subscription_error(
                    "result_unknown",
                    http_status=502,
                    action="check_result",
                    request_id=self.request_id,
                    upstream_request_id=self.upstream_request_id,
                    partial_received=bool(parts),
                ),
                status="result_unknown",
            )

    def _iter_chat_completions_events(self) -> Iterator[tuple[str, dict[str, object]]]:
        parts: list[str] = []
        done_seen = False
        finish_reason: str | None = None
        final_usage: dict[str, int] | None = None

        try:
            for _, raw_data in _iter_sse_frames(self._response.iter_lines()):
                if raw_data.strip() == "[DONE]":
                    done_seen = True
                    break
                try:
                    chunk = json.loads(raw_data)
                except ValueError:
                    self._raise_stream_error(
                        make_subscription_error(
                            "invalid_response_stream",
                            http_status=502,
                            action="check_result",
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    )
                if not isinstance(chunk, dict):
                    self._raise_stream_error(
                        make_subscription_error(
                            "invalid_response_stream",
                            http_status=502,
                            action="check_result",
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    )

                self.upstream_request_id = _sanitize_upstream_id(chunk.get("id")) or self.upstream_request_id

                if chunk.get("error"):
                    code, action, _ = _extract_error_fields(chunk)
                    if code == _USAGE_LIMIT_CODE or action == "manage_usage":
                        _mark_usage_paused()
                        err = make_subscription_error(
                            _USAGE_LIMIT_CODE,
                            action="manage_usage",
                            http_status=429,
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    elif "rate_limit" in code.lower():
                        err = make_subscription_error(
                            "upstream_rate_limited",
                            http_status=429,
                            action="retry_later",
                            message="OpenAI API rate limit reached mid-stream.",
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    else:
                        err = make_subscription_error(
                            "response_error",
                            http_status=502,
                            action="check_result",
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    self._raise_stream_error(err)

                if chunk.get("usage") is not None:
                    parsed_usage = _extract_usage(chunk.get("usage"))
                    if parsed_usage is not None:
                        final_usage = parsed_usage

                choices = chunk.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                first = choices[0] if isinstance(choices[0], dict) else {}
                fr = first.get("finish_reason")
                if isinstance(fr, str) and fr.strip():
                    finish_reason = fr.strip()
                text_delta = _extract_chat_delta_text(first.get("delta"))
                if text_delta:
                    parts.append(text_delta)
                    yield "delta", {"request_id": self.request_id, "text": text_delta}
        except SubscriptionError:
            raise
        except (httpx.HTTPError, OSError):
            self._raise_stream_error(
                make_subscription_error(
                    "result_unknown",
                    http_status=502,
                    action="check_result",
                    request_id=self.request_id,
                    upstream_request_id=self.upstream_request_id,
                    partial_received=bool(parts),
                ),
                status="result_unknown",
            )

        if not done_seen and finish_reason is None:
            self._raise_stream_error(
                make_subscription_error(
                    "result_unknown",
                    http_status=502,
                    action="check_result",
                    request_id=self.request_id,
                    upstream_request_id=self.upstream_request_id,
                    partial_received=bool(parts),
                ),
                status="result_unknown",
            )

        yield "done", self._finish(text="".join(parts), usage=final_usage, done_reason=finish_reason)

    def iter_events(self) -> Iterator[tuple[str, dict[str, object]]]:
        """Yield ('delta'|'done', payload); raises SubscriptionError on error or premature EOF."""
        if self.protocol == "responses":
            yield from self._iter_responses_events()
        else:
            yield from self._iter_chat_completions_events()


def _resolve_ready_model(explicit_model: str | None) -> str:
    if not is_configured():
        raise make_subscription_error(
            "service_offline",
            http_status=503,
            action="check_auth",
            message="OpenAI API is not configured. Set OPENAI_BASE_URL and OPENAI_API_KEY.",
        )
    if _is_usage_paused():
        raise make_subscription_error(_USAGE_LIMIT_CODE, action="manage_usage", http_status=429)
    model = (explicit_model or "").strip() or get_selected_model()
    if not model or not _MODEL_ID_RE.fullmatch(model):
        raise make_subscription_error(
            "model_not_available",
            http_status=400,
            action="choose_model",
            message="No OpenAI model is selected. Choose or enter a model ID first.",
        )
    return model


def _should_fallback_to_chat_completions(resp: httpx.Response) -> bool:
    if resp.status_code in (404, 405, 501):
        return True
    if resp.status_code == 400:
        return _read_error_code(resp) == "unsupported_protocol"
    return False


def open_stream_session(
    messages: list[dict],
    *,
    request_id: str | None = None,
    model: str | None = None,
    schema: dict | None = None,
    temperature: float | None = None,
    tools: list[dict[str, object]] | None = None,
    task_type: str = "chat",
    timeout: float = 300.0,
) -> OpenAIStreamSession:
    """Open streaming POST <base_url>/responses, falling back to /chat/completions if unsupported."""
    started = time.monotonic()
    req_id = (request_id or str(uuid.uuid4())).lower()
    resolved_model = _resolve_ready_model(model)
    instructions, input_messages = _normalize_messages(messages, schema=schema, request_id=req_id)
    base = effective_base_url()

    def _open_stream(url: str, body: dict[str, object]):
        stack = ExitStack()
        try:
            client = stack.enter_context(
                _client(httpx.Timeout(connect=5.0, read=timeout, write=30.0, pool=5.0))
            )
            cm = client.stream("POST", url, json=body, headers=_headers(accept_sse=True))
            resp = cm.__enter__()
            stack.push(cm)
            return stack, resp
        except Exception:
            stack.close()
            raise

    protocol = "responses"
    stack: ExitStack | None = None
    try:
        stack, resp = _open_stream(
            f"{base}/responses",
            _build_responses_body(instructions, input_messages, model=resolved_model, tools=tools),
        )
        if resp.status_code != 200 and _should_fallback_to_chat_completions(resp):
            if tools:
                err = make_subscription_error(
                    "unsupported_tool",
                    http_status=400,
                    action="fix_request",
                    message="Web search requires a /v1/responses endpoint that supports built-in web_search.",
                    request_id=req_id,
                )
                _set_last_error(str(err))
                audit_event(
                    task_type=task_type,
                    status="error",
                    request_id=req_id,
                    model=resolved_model,
                    duration_ms=round((time.monotonic() - started) * 1000, 1),
                    error_code=err.code,
                )
                raise err
            stack.close()
            stack = None
            protocol = "chat_completions"
            stack, resp = _open_stream(
                f"{base}/chat/completions",
                _build_chat_completions_body(
                    instructions,
                    input_messages,
                    model=resolved_model,
                    temperature=temperature,
                    include_usage=True,
                ),
            )
            if resp.status_code in (400, 422):
                try:
                    resp.read()
                except httpx.HTTPError:
                    pass
                stack.close()
                stack = None
                stack, resp = _open_stream(
                    f"{base}/chat/completions",
                    _build_chat_completions_body(
                        instructions,
                        input_messages,
                        model=resolved_model,
                        temperature=temperature,
                        include_usage=False,
                    ),
                )

        if resp.status_code != 200:
            err = _parse_http_error(resp, request_id=req_id)
            audit_event(
                task_type=task_type,
                status="error",
                request_id=req_id,
                model=resolved_model,
                duration_ms=round((time.monotonic() - started) * 1000, 1),
                upstream_request_id=err.upstream_request_id,
                error_code=err.code,
            )
            raise err

        upstream_id = _sanitize_upstream_id(resp.headers.get("x-request-id"))
        ctype = resp.headers.get("content-type", "").partition(";")[0].strip().lower()
        if ctype not in ("text/event-stream", ""):
            err = make_subscription_error(
                "invalid_response_stream",
                http_status=502,
                action="check_result",
                message="OpenAI API endpoint did not return an SSE stream.",
                request_id=req_id,
                upstream_request_id=upstream_id,
            )
            _set_last_error(str(err))
            audit_event(
                task_type=task_type,
                status="error",
                request_id=req_id,
                model=resolved_model,
                duration_ms=round((time.monotonic() - started) * 1000, 1),
                upstream_request_id=upstream_id,
                error_code=err.code,
            )
            raise err

        session = OpenAIStreamSession(
            stack=stack,
            response=resp,
            protocol=protocol,
            request_id=req_id,
            model=resolved_model,
            upstream_request_id=upstream_id,
            task_type=task_type,
            started=started,
        )
        stack = None
        return session
    except SubscriptionError:
        if stack is not None:
            stack.close()
        raise
    except httpx.HTTPError as error:
        if stack is not None:
            stack.close()
        if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
            err = make_subscription_error(
                "upstream_unavailable",
                http_status=503,
                action="retry_later",
                message="Cannot reach OpenAI API endpoint.",
                request_id=req_id,
            )
        else:
            err = make_subscription_error(
                "result_unknown",
                http_status=502,
                action="check_result",
                request_id=req_id,
            )
        _set_last_error(str(err))
        audit_event(
            task_type=task_type,
            status="error",
            request_id=req_id,
            model=resolved_model,
            duration_ms=round((time.monotonic() - started) * 1000, 1),
            error_code=err.code,
        )
        raise err from None
    except Exception:
        if stack is not None:
            stack.close()
        raise


def generate_text(
    messages: list[dict],
    *,
    request_id: str | None = None,
    model: str | None = None,
    schema: dict | None = None,
    temperature: float | None = None,
    tools: list[dict[str, object]] | None = None,
    task_type: str = "chat",
    timeout: float = 300.0,
    on_progress: Callable[[int], None] | None = None,
    on_status: Callable[[str, str], None] | None = None,
    on_delta: Callable[[str], None] | None = None,
) -> GenerationResult:
    """Execute one streaming OpenAI request and return only after completion."""
    with open_stream_session(
        messages,
        request_id=request_id,
        model=model,
        schema=schema,
        temperature=temperature,
        tools=tools,
        task_type=task_type,
        timeout=timeout,
    ) as session:
        total_chars = 0
        for kind, payload in session.iter_events():
            if kind == "status":
                if on_status is not None:
                    on_status(str(payload.get("stage") or "status"), str(payload.get("message") or ""))
            elif kind == "delta":
                chunk = str(payload["text"])
                total_chars += len(chunk)
                if on_delta is not None:
                    on_delta(chunk)
                if on_progress is not None:
                    on_progress(total_chars)
            elif kind == "done":
                raw_web = payload.get("web_sources")
                return GenerationResult(
                    text=str(payload["text"]),
                    request_id=session.request_id,
                    model=session.model,
                    upstream_request_id=_sanitize_upstream_id(payload.get("upstream_request_id"))
                    or session.upstream_request_id,
                    usage=sanitize_usage(payload.get("usage")),
                    done_reason=str(payload["done_reason"]) if payload.get("done_reason") else None,
                    web_sources=raw_web if isinstance(raw_web, list) else None,
                )
    raise make_subscription_error("result_unknown", request_id=session.request_id)
