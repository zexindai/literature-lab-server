"""Shared LLM/subscription errors and sanitized audit event logging."""
from datetime import datetime, timezone
import json
import sys


class LLMError(RuntimeError):
    pass


_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_tokens",
    "reasoning_tokens",
)


def sanitize_usage(raw: object) -> dict[str, int] | None:
    """Keep only non-negative integer token usage fields recognized from chatgpt-oauth."""
    if type(raw) is not dict:
        return None
    cleaned: dict[str, int] = {}
    for key in _USAGE_KEYS:
        val = raw.get(key)
        if type(val) is int and val >= 0:
            cleaned[key] = val
    return cleaned or None


def merge_usage(*items: object) -> dict[str, int] | None:
    """Sum sanitized token usage counts across multiple calls."""
    merged: dict[str, int] = {}
    for item in items:
        clean = sanitize_usage(item)
        if not clean:
            continue
        for key, val in clean.items():
            merged[key] = merged.get(key, 0) + val
    return merged or None


def audit_event(
    *,
    task_type: str,
    status: str,
    request_id: str | None = None,
    model: str | None = None,
    duration_ms: float | None = None,
    upstream_request_id: str | None = None,
    error_code: str | None = None,
    usage: object = None,
) -> None:
    """Emit a single sanitized JSON audit event without paper text, prompts, outputs, or credentials."""
    event: dict[str, object] = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "task_type": task_type,
        "status": status,
    }
    if request_id:
        event["request_id"] = request_id
    if model:
        event["model"] = model
    if duration_ms is not None:
        event["duration_ms"] = duration_ms
    if upstream_request_id:
        event["upstream_request_id"] = upstream_request_id
    if error_code:
        event["error_code"] = error_code
    clean_usage = sanitize_usage(usage)
    if clean_usage is not None:
        event["usage"] = clean_usage
    try:
        sys.stderr.write(json.dumps(event, separators=(",", ":")) + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass


_ERROR_INFO: dict[str, tuple[int, str, str]] = {
    "service_offline": (
        503,
        "start_oauth_service",
        "Subscription service is offline or unavailable; local library features remain active.",
    ),
    "not_connected": (
        401,
        "authorize",
        "ChatGPT subscription is not connected. Complete authorization on the chatgpt-oauth server.",
    ),
    "reauth_required": (
        401,
        "reauthorize",
        "ChatGPT subscription requires re-authorization on the chatgpt-oauth server.",
    ),
    "invalid_grant": (
        401,
        "reauthorize",
        "ChatGPT session expired or was revoked. Re-authorize on the chatgpt-oauth server.",
    ),
    "invalid_refresh_token": (
        401,
        "reauthorize",
        "ChatGPT session expired or was revoked. Re-authorize on the chatgpt-oauth server.",
    ),
    "token_expired": (
        401,
        "reauthorize",
        "ChatGPT session expired or was revoked. Re-authorize on the chatgpt-oauth server.",
    ),
    "refresh_token_expired": (
        401,
        "reauthorize",
        "ChatGPT session expired or was revoked. Re-authorize on the chatgpt-oauth server.",
    ),
    "refresh_token_invalidated": (
        401,
        "reauthorize",
        "ChatGPT session expired or was revoked. Re-authorize on the chatgpt-oauth server.",
    ),
    "refresh_token_reused": (
        401,
        "reauthorize",
        "ChatGPT session expired or was revoked. Re-authorize on the chatgpt-oauth server.",
    ),
    "access_token_expired": (
        401,
        "reauthorize",
        "ChatGPT session expired or was revoked. Re-authorize on the chatgpt-oauth server.",
    ),
    "signed_out": (
        401,
        "reauthorize",
        "ChatGPT subscription is signed out. Re-authorize on the chatgpt-oauth server.",
    ),
    "upstream_unauthorized": (
        401,
        "check_auth",
        "Upstream rejected subscription authorization. Check connection on chatgpt-oauth.",
    ),
    "refresh_uncertain": (
        503,
        "reauthorize",
        "Token refresh outcome was uncertain. Re-authorize on the chatgpt-oauth server.",
    ),
    "invalid_client": (
        401,
        "check_client",
        "OAuth client registration is invalid. Check registration on the chatgpt-oauth server.",
    ),
    "plan_not_authorized": (
        403,
        "authorize_plan",
        "ChatGPT account is signed in without subscription sharing permission.",
    ),
    "subscription_sharing_user_not_eligible": (
        403,
        "check_account",
        "This ChatGPT account or workspace is not eligible for subscription sharing.",
    ),
    "subscription_sharing_invalid_user": (
        403,
        "check_account",
        "ChatGPT user account could not be verified for subscription sharing.",
    ),
    "upstream_forbidden": (
        403,
        "check_account",
        "Upstream denied access for this ChatGPT account.",
    ),
    "subscription_sharing_route_not_supported": (
        403,
        "check_permissions",
        "Subscription sharing route is not supported for this request.",
    ),
    "subscription_sharing_unsupported_capability": (
        403,
        "check_permissions",
        "Subscription sharing does not support the requested capability.",
    ),
    "chatpass_v2_scope_not_authorized": (
        403,
        "check_permissions",
        "Subscription scope is not authorized for text generation.",
    ),
    "chatpass_v2_invalid_authorization_context": (
        403,
        "check_permissions",
        "Subscription authorization context is invalid.",
    ),
    "subscription_sharing_usage_limit_exceeded": (
        429,
        "manage_usage",
        "ChatGPT subscription usage limit reached. Review ChatGPT usage settings and confirm before resuming.",
    ),
    "manage_usage": (
        429,
        "manage_usage",
        "ChatGPT subscription usage limit reached. Review ChatGPT usage settings and confirm before resuming.",
    ),
    "busy": (
        409,
        "retry_later",
        "Another subscription generation request is already in flight. Try again shortly.",
    ),
    "subscription_sharing_usage_unavailable": (
        503,
        "retry_later",
        "Subscription usage service is temporarily unavailable; please retry later.",
    ),
    "subscription_sharing_user_unavailable": (
        503,
        "retry_later",
        "Subscription user lookup is temporarily unavailable; please retry later.",
    ),
    "upstream_unavailable": (
        503,
        "retry_later",
        "Upstream subscription service is temporarily unavailable; please retry later.",
    ),
    "upstream_rate_limited": (
        429,
        "retry_later",
        "Upstream rate limit encountered; pause and retry later.",
    ),
    "retry_later": (
        503,
        "retry_later",
        "Subscription service asked to retry later.",
    ),
    "model_catalog_unavailable": (
        502,
        "retry_later",
        "Could not load the available model list from ChatGPT.",
    ),
    "invalid_model_catalog": (
        502,
        "retry_later",
        "Received an invalid model catalog from chatgpt-oauth.",
    ),
    "upstream_http_error": (
        502,
        "retry_later",
        "Upstream returned an unexpected HTTP error.",
    ),
    "invalid_id_token": (
        502,
        "retry_later",
        "Identity token validation failed upstream.",
    ),
    "jwks_unavailable": (
        502,
        "retry_later",
        "Identity signing keys are temporarily unavailable.",
    ),
    "payload_too_large": (
        413,
        "fix_request",
        "Request exceeds chatgpt-oauth message or character limits; split the input into smaller parts.",
    ),
    "model_not_available": (
        400,
        "choose_model",
        "Selected model is missing or unavailable for the connected account; choose an available model.",
    ),
    "invalid_request": (
        400,
        "fix_request",
        "Subscription request payload is invalid.",
    ),
    "invalid_arguments": (
        400,
        "fix_request",
        "Subscription request arguments are invalid.",
    ),
    "forbidden_header": (
        400,
        "fix_request",
        "Subscription request included a forbidden header.",
    ),
    "result_unknown": (
        502,
        "check_result",
        "Stream ended before completion was confirmed; outcome is unknown (retrying may re-consume quota).",
    ),
    "invalid_response_stream": (
        502,
        "check_result",
        "Subscription response stream was malformed; outcome is unknown.",
    ),
    "response_error": (
        502,
        "check_result",
        "Subscription response failed mid-stream; outcome is unknown.",
    ),
    "response_failed": (
        502,
        "check_result",
        "Subscription response reported failure; outcome is unknown.",
    ),
    "response_incomplete": (
        502,
        "check_result",
        "Subscription response was incomplete; outcome is unknown.",
    ),
    "insecure_storage": (
        503,
        "check_storage",
        "chatgpt-oauth credential storage permissions are invalid.",
    ),
    "invalid_storage": (
        503,
        "check_storage",
        "chatgpt-oauth credential storage is invalid.",
    ),
    "storage_error": (
        503,
        "check_storage",
        "chatgpt-oauth credential storage is unavailable.",
    ),
    "invalid_app": (
        503,
        "check_storage",
        "chatgpt-oauth application configuration is invalid.",
    ),
}


class SubscriptionError(LLMError):
    """Structured error mapped from the chatgpt-oauth Unix-socket contract."""

    def __init__(
        self,
        code: str,
        action: str,
        http_status: int,
        message: str,
        *,
        request_id: str | None = None,
        upstream_request_id: str | None = None,
        partial_received: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.action = action
        self.http_status = http_status
        self.request_id = request_id
        self.upstream_request_id = upstream_request_id
        self.partial_received = partial_received

    def to_dict(self) -> dict[str, object]:
        return {
            "detail": str(self),
            "code": self.code,
            "action": self.action,
            "request_id": self.request_id,
            "upstream_request_id": self.upstream_request_id,
            "partial_received": self.partial_received,
        }


def make_subscription_error(
    code: str,
    *,
    action: str | None = None,
    http_status: int | None = None,
    message: str | None = None,
    request_id: str | None = None,
    upstream_request_id: str | None = None,
    partial_received: bool = False,
) -> SubscriptionError:
    default_status, default_action, default_msg = _ERROR_INFO.get(
        code,
        (502, "retry_later", f"Subscription request failed ({code})."),
    )
    return SubscriptionError(
        code=code,
        action=action or default_action,
        http_status=http_status or default_status,
        message=message or default_msg,
        request_id=request_id,
        upstream_request_id=upstream_request_id,
        partial_received=partial_received,
    )
