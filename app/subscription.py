"""Adapter for the standalone chatgpt-oauth Unix-socket inference service."""
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
import json
from pathlib import Path
import re
import stat
import threading
import time
import uuid

import httpx

from . import db
from .config import CFG
from .errors import SubscriptionError, audit_event, make_subscription_error, sanitize_usage

MAX_INPUT_MESSAGES = 64
MAX_INSTRUCTIONS_CHARS = 32_768
DEFAULT_MAX_BODY_BYTES = 786_432
DEFAULT_MAX_TEXT_CHARS = 200_000
DEFAULT_APP_SOCKET = "/run/chatgpt-oauth/app.sock"
USAGE_HELP_URL = "https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites"

_SETTING_MODEL = "subscription_model"
_SETTING_USAGE_PAUSED = "subscription_usage_paused"
_USAGE_LIMIT_CODE = "subscription_sharing_usage_limit_exceeded"

_UPSTREAM_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MODEL_SLUG_RE = re.compile(r"^[!-~]{1,128}$")
_CLEAR_CATALOG_CODES = frozenset(
    {
        "not_connected",
        "reauth_required",
        "invalid_grant",
        "invalid_refresh_token",
        "token_expired",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "refresh_token_reused",
        "access_token_expired",
        "signed_out",
        "plan_not_authorized",
        "model_not_available",
        "invalid_client",
        "upstream_unauthorized",
    }
)

_state_lock = threading.Lock()
_inflight_lock = threading.Lock()
_catalog_models: list[dict[str, str]] | None = None


@dataclass
class GenerationResult:
    text: str
    request_id: str
    model: str
    upstream_request_id: str | None = None
    usage: dict[str, int] | None = None


def reset_state() -> None:
    """Clear in-memory cached catalog (used in tests and when switching accounts)."""
    global _catalog_models
    with _state_lock:
        _catalog_models = None


def _clear_catalog() -> None:
    global _catalog_models
    with _state_lock:
        _catalog_models = None


def _socket_path() -> Path:
    raw = (CFG.get("oauth_socket") or DEFAULT_APP_SOCKET).strip()
    return Path(raw or DEFAULT_APP_SOCKET)


def _is_socket(path: Path) -> bool:
    try:
        info = path.stat()
    except OSError:
        return False
    return stat.S_ISSOCK(info.st_mode)


def _client(timeout: float | httpx.Timeout) -> httpx.Client:
    sock_path = _socket_path()
    if not _is_socket(sock_path):
        raise make_subscription_error("service_offline")
    transport = httpx.HTTPTransport(uds=str(sock_path))
    return httpx.Client(transport=transport, base_url="http://localhost", timeout=timeout)


def _sanitize_upstream_id(val: object) -> str | None:
    if isinstance(val, str):
        cleaned = val.strip()
        if _UPSTREAM_ID_RE.fullmatch(cleaned):
            return cleaned
    return None


def _upstream_id_from_headers(headers: httpx.Headers) -> str | None:
    return _sanitize_upstream_id(headers.get("x-upstream-request-id"))


def get_selected_model() -> str:
    saved = db.get_setting(_SETTING_MODEL).strip()
    if saved:
        return saved
    return (CFG.get("model") or "").strip()


def _mark_usage_paused() -> None:
    db.set_setting(_SETTING_USAGE_PAUSED, "paused")


def _clear_usage_pause() -> None:
    db.delete_setting(_SETTING_USAGE_PAUSED)


def _guidance_text(status: dict) -> str:
    if not status["service_online"]:
        return (
            "Start the chatgpt-oauth service (and mount its app_socket volume) to enable subscription generation. "
            "Local library, metadata, and page search continue working offline."
        )
    if status["connection"] in ("disconnected", "reauth_required"):
        return (
            "Authorize this app on the chatgpt-oauth server (authorize / --reauthorize) via browser login. "
            "Never paste OAuth tokens into Literature Lab."
        )
    if not status["plan_authorized"]:
        return (
            "Account is signed in without subscription sharing permission. Re-authorize on chatgpt-oauth "
            "and confirm subscription access."
        )
    if status["usage_paused"]:
        return (
            "Subscription usage limit reached. Review your ChatGPT app usage limits, "
            "then confirm Resume before sending new requests."
        )
    if status.get("pause_reason"):
        return f"Subscription paused ({status['pause_reason']}). Check chatgpt-oauth status."
    if not status["selected_model"]:
        return "Connected. Select an available model for this account."
    if status["model_valid"] is False:
        return "Saved model is not in this account's available catalog. Choose another model."
    return "Subscription connected and ready."


def _offline_status(selected_model: str) -> dict:
    st = {
        "service_online": False,
        "connection": "offline",
        "plan_authorized": False,
        "pause_reason": "service_offline",
        "action": "start_oauth_service",
        "usage_paused": False,
        "selected_model": selected_model,
        "model_valid": None,
        "usage_help_url": USAGE_HELP_URL,
    }
    st["guidance"] = _guidance_text(st)
    return st


def get_status() -> dict:
    """Query chatgpt-oauth /healthz and /v1/status without triggering model generation."""
    selected_model = get_selected_model()
    sock_path = _socket_path()
    if not _is_socket(sock_path):
        _clear_catalog()
        return _offline_status(selected_model)

    try:
        with _client(1.5) as client:
            health = client.get("/healthz")
            if health.status_code != 200:
                _clear_catalog()
                return _offline_status(selected_model)
            resp = client.get("/v1/status")
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            if resp.status_code != 200:
                _clear_catalog()
                st = {
                    "service_online": True,
                    "connection": "error",
                    "plan_authorized": False,
                    "pause_reason": data.get("code") or "status_unavailable",
                    "action": data.get("action") or "check_storage",
                    "usage_paused": False,
                    "selected_model": selected_model,
                    "model_valid": None,
                    "usage_help_url": USAGE_HELP_URL,
                }
                st["guidance"] = _guidance_text(st)
                return st
    except (httpx.HTTPError, ValueError, SubscriptionError):
        _clear_catalog()
        return _offline_status(selected_model)

    connection = data.get("connection") or "disconnected"
    plan_authorized = bool(data.get("plan_authorized"))
    pause_reason = data.get("pause_reason")
    action = data.get("action") or "none"

    if connection != "connected" or not plan_authorized:
        _clear_catalog()

    latch = db.get_setting(_SETTING_USAGE_PAUSED).strip()
    usage_paused = False
    service_limited = action == "manage_usage" or pause_reason == _USAGE_LIMIT_CODE

    if service_limited:
        if latch == "resumed":
            usage_paused = False
            pause_reason = None
            action = "none"
        else:
            if latch != "paused":
                _mark_usage_paused()
            usage_paused = True
            pause_reason = _USAGE_LIMIT_CODE
            action = "manage_usage"
    elif connection == "connected" and plan_authorized and not pause_reason:
        if latch == "resumed":
            _clear_usage_pause()
        elif latch == "paused":
            usage_paused = True
            pause_reason = _USAGE_LIMIT_CODE
            action = "manage_usage"

    with _state_lock:
        catalog = list(_catalog_models) if _catalog_models is not None else None

    model_valid: bool | None
    if catalog is None:
        model_valid = None
    else:
        model_valid = bool(selected_model) and any(m["slug"] == selected_model for m in catalog)

    st = {
        "service_online": True,
        "connection": connection,
        "plan_authorized": plan_authorized,
        "pause_reason": pause_reason,
        "action": action,
        "usage_paused": usage_paused,
        "selected_model": selected_model,
        "model_valid": model_valid,
        "usage_help_url": USAGE_HELP_URL,
    }
    st["guidance"] = _guidance_text(st)
    return st


def resume_usage() -> dict:
    """Confirm user reviewed ChatGPT usage limits and allow the next request through."""
    st = get_status()
    if not st["service_online"] or st["connection"] != "connected" or not st["plan_authorized"]:
        return st
    if st["usage_paused"]:
        db.set_setting(_SETTING_USAGE_PAUSED, "resumed")
    return get_status()


def _parse_http_error(
    resp: httpx.Response,
    *,
    request_id: str | None = None,
    default_code: str = "upstream_http_error",
) -> SubscriptionError:
    try:
        resp.read()
    except httpx.HTTPError:
        pass
    upstream_id = _upstream_id_from_headers(resp.headers)
    code = default_code
    action: str | None = None
    err_req_id = request_id
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        if isinstance(body.get("code"), str) and body["code"].strip():
            code = body["code"].strip()
        if isinstance(body.get("action"), str) and body["action"].strip():
            action = body["action"].strip()
        if isinstance(body.get("request_id"), str) and body["request_id"].strip():
            err_req_id = body["request_id"].strip()
        upstream_id = _sanitize_upstream_id(body.get("upstream_request_id")) or upstream_id

    if code == _USAGE_LIMIT_CODE or action == "manage_usage":
        _mark_usage_paused()
    if code in _CLEAR_CATALOG_CODES:
        _clear_catalog()

    return make_subscription_error(
        code,
        action=action,
        http_status=resp.status_code if 400 <= resp.status_code < 600 else None,
        request_id=err_req_id,
        upstream_request_id=upstream_id,
    )


def fetch_models() -> dict:
    """Fetch visible models from chatgpt-oauth GET /v1/models and validate the saved slug."""
    started = time.monotonic()
    st = get_status()
    if not st["service_online"]:
        raise make_subscription_error("service_offline")
    if st["connection"] != "connected":
        code = "reauth_required" if st["connection"] == "reauth_required" else "not_connected"
        raise make_subscription_error(code, action=st["action"] if st["action"] != "none" else None)
    if not st["plan_authorized"]:
        raise make_subscription_error("plan_not_authorized")

    try:
        with _client(15.0) as client:
            resp = client.get("/v1/models")
    except httpx.HTTPError:
        audit_event(
            task_type="list_models",
            status="error",
            duration_ms=round((time.monotonic() - started) * 1000, 1),
            error_code="model_catalog_unavailable",
        )
        raise make_subscription_error("model_catalog_unavailable") from None

    if resp.status_code != 200:
        err = _parse_http_error(resp, default_code="model_catalog_unavailable")
        audit_event(
            task_type="list_models",
            status="error",
            duration_ms=round((time.monotonic() - started) * 1000, 1),
            upstream_request_id=err.upstream_request_id,
            error_code=err.code,
        )
        raise err

    try:
        data = resp.json()
    except ValueError:
        audit_event(
            task_type="list_models",
            status="error",
            duration_ms=round((time.monotonic() - started) * 1000, 1),
            error_code="invalid_model_catalog",
        )
        raise make_subscription_error("invalid_model_catalog") from None

    raw_models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(raw_models, list):
        raise make_subscription_error("invalid_model_catalog")

    models: list[dict[str, str]] = []
    for item in raw_models:
        if not isinstance(item, dict):
            raise make_subscription_error("invalid_model_catalog")
        slug = item.get("slug")
        display_name = item.get("display_name")
        if not isinstance(slug, str) or not slug.strip() or not isinstance(display_name, str) or not display_name.strip():
            raise make_subscription_error("invalid_model_catalog")
        models.append({"slug": slug.strip(), "display_name": display_name.strip()})

    with _state_lock:
        global _catalog_models
        _catalog_models = list(models)

    selected = get_selected_model()
    selected_valid = bool(selected) and any(m["slug"] == selected for m in models)
    audit_event(
        task_type="list_models",
        status="ok",
        duration_ms=round((time.monotonic() - started) * 1000, 1),
    )
    return {
        "models": models,
        "selected_model": selected,
        "selected_valid": selected_valid,
        "needs_selection": not selected_valid,
    }


def select_model(slug: str) -> dict:
    """Validate slug against the connected account's model list and persist it in SQLite."""
    cleaned = slug.strip()
    if not _MODEL_SLUG_RE.fullmatch(cleaned):
        raise make_subscription_error("invalid_request")
    catalog = fetch_models()
    if not any(m["slug"] == cleaned for m in catalog["models"]):
        raise make_subscription_error("model_not_available")
    db.set_setting(_SETTING_MODEL, cleaned)
    return {
        "selected_model": cleaned,
        "selected_valid": True,
        "models": catalog["models"],
    }


def check_ready_for_generation(explicit_model: str | None = None) -> str:
    """Verify subscription connectivity, authorization, usage latch, and selected model before generation."""
    st = get_status()
    if not st["service_online"]:
        raise make_subscription_error("service_offline")
    if st["connection"] != "connected":
        code = "reauth_required" if st["connection"] == "reauth_required" else "not_connected"
        raise make_subscription_error(code, action=st["action"] if st["action"] != "none" else None)
    if not st["plan_authorized"]:
        raise make_subscription_error("plan_not_authorized")
    if st["usage_paused"]:
        raise make_subscription_error(_USAGE_LIMIT_CODE, action="manage_usage")
    if st.get("pause_reason"):
        raise make_subscription_error(str(st["pause_reason"]), action=str(st.get("action") or "reauthorize"))

    model = (explicit_model or "").strip() or get_selected_model()
    if not model or not _MODEL_SLUG_RE.fullmatch(model):
        raise make_subscription_error("model_not_available")

    with _state_lock:
        catalog = list(_catalog_models) if _catalog_models is not None else None
    if catalog is not None and not any(m["slug"] == model for m in catalog):
        raise make_subscription_error("model_not_available")
    return model


def build_generate_payload(
    messages: list[dict],
    *,
    model: str,
    schema: dict | None = None,
    request_id: str | None = None,
) -> tuple[dict[str, object], bytes]:
    """Map chat messages to the chatgpt-oauth /v1/generate contract and enforce payload budgets."""
    req_id = (request_id or str(uuid.uuid4())).lower()
    system_parts: list[str] = []
    input_messages: list[dict[str, str]] = []

    for msg in messages:
        if not isinstance(msg, dict):
            raise make_subscription_error("invalid_request", request_id=req_id)
        role = msg.get("role")
        raw_content = msg.get("content")
        if not isinstance(raw_content, str):
            raise make_subscription_error("invalid_request", request_id=req_id)
        content = raw_content.replace("\x00", "")
        if not content.strip():
            continue
        if role == "system":
            system_parts.append(content)
        elif role in ("user", "assistant"):
            input_messages.append({"role": role, "content": content})
        else:
            raise make_subscription_error("invalid_request", request_id=req_id)

    if schema is not None:
        system_parts.append(
            "Respond ONLY with a single valid JSON object matching this schema "
            "(no markdown fences or commentary):\n"
            + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
        )

    instructions: str | None = "\n\n".join(system_parts) if system_parts else None
    if not input_messages:
        raise make_subscription_error("invalid_request", request_id=req_id)
    if len(input_messages) > MAX_INPUT_MESSAGES:
        raise make_subscription_error("payload_too_large", request_id=req_id)
    if instructions is not None and len(instructions) > MAX_INSTRUCTIONS_CHARS:
        raise make_subscription_error("payload_too_large", request_id=req_id)

    total_chars = (len(instructions) if instructions is not None else 0) + sum(
        len(m["content"]) for m in input_messages
    )
    max_text_chars = int(CFG.get("oauth_max_text_chars") or DEFAULT_MAX_TEXT_CHARS)
    if total_chars > max_text_chars:
        raise make_subscription_error("payload_too_large", request_id=req_id)

    payload: dict[str, object] = {
        "request_id": req_id,
        "model": model,
        "input": input_messages,
        "output": "text",
    }
    if instructions is not None:
        payload["instructions"] = instructions

    body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    max_body_bytes = int(CFG.get("oauth_max_body_bytes") or DEFAULT_MAX_BODY_BYTES)
    if len(body_bytes) > max_body_bytes:
        raise make_subscription_error("payload_too_large", request_id=req_id)

    return payload, body_bytes


def _iter_sse_frames(lines: Iterator[str]) -> Iterator[tuple[str, str]]:
    event_name: str | None = None
    data_lines: list[str] = []
    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if line == "":
            if data_lines:
                yield (event_name or "message", "\n".join(data_lines))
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


class StreamSession:
    """Holds an active /v1/generate SSE response and single-inflight lock until closed."""

    def __init__(
        self,
        *,
        stack: ExitStack,
        response: httpx.Response,
        request_id: str,
        model: str,
        upstream_request_id: str | None,
        task_type: str,
        started: float,
    ) -> None:
        self._stack = stack
        self._response = response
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

    def __enter__(self) -> "StreamSession":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def iter_events(self) -> Iterator[tuple[str, dict[str, object]]]:
        """Yield ('delta'|'done', payload); raises SubscriptionError on terminal error or premature EOF."""
        parts: list[str] = []
        terminal_seen = False
        try:
            for event_name, raw_data in _iter_sse_frames(self._response.iter_lines()):
                try:
                    data = json.loads(raw_data)
                except ValueError:
                    audit_event(
                        task_type=self._task_type,
                        status="error",
                        request_id=self.request_id,
                        model=self.model,
                        duration_ms=round((time.monotonic() - self._started) * 1000, 1),
                        upstream_request_id=self.upstream_request_id,
                        error_code="invalid_response_stream",
                    )
                    raise make_subscription_error(
                        "invalid_response_stream",
                        request_id=self.request_id,
                        upstream_request_id=self.upstream_request_id,
                        partial_received=bool(parts),
                    ) from None

                if not isinstance(data, dict) or data.get("request_id") != self.request_id:
                    audit_event(
                        task_type=self._task_type,
                        status="error",
                        request_id=self.request_id,
                        model=self.model,
                        duration_ms=round((time.monotonic() - self._started) * 1000, 1),
                        upstream_request_id=self.upstream_request_id,
                        error_code="invalid_response_stream",
                    )
                    raise make_subscription_error(
                        "invalid_response_stream",
                        request_id=self.request_id,
                        upstream_request_id=self.upstream_request_id,
                        partial_received=bool(parts),
                    )

                if event_name == "delta":
                    chunk = data.get("text")
                    if not isinstance(chunk, str):
                        raise make_subscription_error(
                            "invalid_response_stream",
                            request_id=self.request_id,
                            upstream_request_id=self.upstream_request_id,
                            partial_received=bool(parts),
                        )
                    parts.append(chunk)
                    yield "delta", {"request_id": self.request_id, "text": chunk}
                elif event_name == "done":
                    terminal_seen = True
                    final_upstream = _sanitize_upstream_id(data.get("upstream_request_id")) or self.upstream_request_id
                    usage = sanitize_usage(data.get("usage"))
                    duration_ms = round((time.monotonic() - self._started) * 1000, 1)
                    _clear_usage_pause()
                    audit_event(
                        task_type=self._task_type,
                        status="completed",
                        request_id=self.request_id,
                        model=self.model,
                        duration_ms=duration_ms,
                        upstream_request_id=final_upstream,
                        usage=usage,
                    )
                    db.record_subscription_usage(
                        request_id=self.request_id,
                        upstream_request_id=final_upstream,
                        task_type=self._task_type,
                        model=self.model,
                        usage=usage,
                        duration_ms=duration_ms,
                    )
                    done_payload: dict[str, object] = {
                        "request_id": self.request_id,
                        "model": self.model,
                        "text": "".join(parts),
                    }
                    if final_upstream is not None:
                        done_payload["upstream_request_id"] = final_upstream
                    if usage is not None:
                        done_payload["usage"] = usage
                    yield "done", done_payload
                    return
                elif event_name == "error":
                    terminal_seen = True
                    err_code = str(data.get("code") or "response_error")
                    err_action = str(data.get("action") or "") or None
                    err_upstream = _sanitize_upstream_id(data.get("upstream_request_id")) or self.upstream_request_id
                    if err_code == _USAGE_LIMIT_CODE or err_action == "manage_usage":
                        _mark_usage_paused()
                    if err_code in _CLEAR_CATALOG_CODES:
                        _clear_catalog()
                    audit_event(
                        task_type=self._task_type,
                        status="error",
                        request_id=self.request_id,
                        model=self.model,
                        duration_ms=round((time.monotonic() - self._started) * 1000, 1),
                        upstream_request_id=err_upstream,
                        error_code=err_code,
                    )
                    raise make_subscription_error(
                        err_code,
                        action=err_action,
                        request_id=self.request_id,
                        upstream_request_id=err_upstream,
                        partial_received=bool(parts),
                    )
                else:
                    raise make_subscription_error(
                        "invalid_response_stream",
                        request_id=self.request_id,
                        upstream_request_id=self.upstream_request_id,
                        partial_received=bool(parts),
                    )
        except SubscriptionError:
            raise
        except (httpx.HTTPError, OSError):
            audit_event(
                task_type=self._task_type,
                status="result_unknown",
                request_id=self.request_id,
                model=self.model,
                duration_ms=round((time.monotonic() - self._started) * 1000, 1),
                upstream_request_id=self.upstream_request_id,
                error_code="result_unknown",
            )
            raise make_subscription_error(
                "result_unknown",
                request_id=self.request_id,
                upstream_request_id=self.upstream_request_id,
                partial_received=bool(parts),
            ) from None

        if not terminal_seen:
            audit_event(
                task_type=self._task_type,
                status="result_unknown",
                request_id=self.request_id,
                model=self.model,
                duration_ms=round((time.monotonic() - self._started) * 1000, 1),
                upstream_request_id=self.upstream_request_id,
                error_code="result_unknown",
            )
            raise make_subscription_error(
                "result_unknown",
                request_id=self.request_id,
                upstream_request_id=self.upstream_request_id,
                partial_received=bool(parts),
            )


def open_stream_session(
    messages: list[dict],
    *,
    request_id: str | None = None,
    model: str | None = None,
    schema: dict | None = None,
    task_type: str = "chat",
    timeout: float = 300.0,
) -> StreamSession:
    """Validate pre-flight state, acquire the single-inflight lock, and open /v1/generate SSE."""
    started = time.monotonic()
    resolved_model = check_ready_for_generation(model)
    payload, body_bytes = build_generate_payload(messages, model=resolved_model, schema=schema, request_id=request_id)
    request_id = str(payload["request_id"])

    if not _inflight_lock.acquire(blocking=False):
        audit_event(
            task_type=task_type,
            status="busy",
            request_id=request_id,
            model=resolved_model,
            duration_ms=round((time.monotonic() - started) * 1000, 1),
            error_code="busy",
        )
        raise make_subscription_error("busy", request_id=request_id)

    stack = ExitStack()
    stack.callback(_inflight_lock.release)
    try:
        client = stack.enter_context(_client(httpx.Timeout(connect=5.0, read=timeout, write=30.0, pool=5.0)))
        resp = stack.enter_context(
            client.stream(
                "POST",
                "/v1/generate",
                content=body_bytes,
                headers={"Content-Type": "application/json"},
            )
        )
        if resp.status_code != 200:
            err = _parse_http_error(resp, request_id=request_id)
            audit_event(
                task_type=task_type,
                status="error",
                request_id=request_id,
                model=resolved_model,
                duration_ms=round((time.monotonic() - started) * 1000, 1),
                upstream_request_id=err.upstream_request_id,
                error_code=err.code,
            )
            raise err

        upstream_id = _upstream_id_from_headers(resp.headers)
        ctype = resp.headers.get("content-type", "").partition(";")[0].strip().lower()
        if ctype != "text/event-stream":
            audit_event(
                task_type=task_type,
                status="error",
                request_id=request_id,
                model=resolved_model,
                duration_ms=round((time.monotonic() - started) * 1000, 1),
                upstream_request_id=upstream_id,
                error_code="invalid_response_stream",
            )
            raise make_subscription_error(
                "invalid_response_stream",
                request_id=request_id,
                upstream_request_id=upstream_id,
            )

        return StreamSession(
            stack=stack,
            response=resp,
            request_id=request_id,
            model=resolved_model,
            upstream_request_id=upstream_id,
            task_type=task_type,
            started=started,
        )
    except SubscriptionError:
        stack.close()
        raise
    except httpx.HTTPError as error:
        stack.close()
        # The request may already have reached the service before headers arrived.
        code = "service_offline" if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)) else "result_unknown"
        audit_event(
            task_type=task_type,
            status="error",
            request_id=request_id,
            model=resolved_model,
            duration_ms=round((time.monotonic() - started) * 1000, 1),
            error_code=code,
        )
        raise make_subscription_error(code, request_id=request_id) from None
    except Exception:
        stack.close()
        raise


def generate_text(
    messages: list[dict],
    *,
    request_id: str | None = None,
    model: str | None = None,
    schema: dict | None = None,
    task_type: str = "chat",
    timeout: float = 300.0,
    on_progress: Callable[[int], None] | None = None,
    on_delta: Callable[[str], None] | None = None,
) -> GenerationResult:
    """Execute one complete subscription generation request and commit only after SSE done."""
    with open_stream_session(
        messages,
        model=model,
        request_id=request_id,
        schema=schema,
        task_type=task_type,
        timeout=timeout,
    ) as session:
        total_chars = 0
        for kind, payload in session.iter_events():
            if kind == "delta":
                chunk = str(payload["text"])
                total_chars += len(chunk)
                if on_delta is not None:
                    on_delta(chunk)
                if on_progress is not None:
                    on_progress(total_chars)
            elif kind == "done":
                return GenerationResult(
                    text=str(payload["text"]),
                    request_id=session.request_id,
                    model=session.model,
                    upstream_request_id=_sanitize_upstream_id(payload.get("upstream_request_id"))
                    or session.upstream_request_id,
                    usage=sanitize_usage(payload.get("usage")),
                )
    raise make_subscription_error("result_unknown", request_id=session.request_id)
