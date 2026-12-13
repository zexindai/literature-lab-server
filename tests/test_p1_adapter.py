"""P1 adapter tests against a mock chatgpt-oauth Unix-socket server."""
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import shutil
from socketserver import ThreadingMixIn, UnixStreamServer
import tempfile
import threading
import time
from uuid import UUID

from fastapi.testclient import TestClient
import pymupdf
import pytest

from app import config, db, llm, main, retrieval, subscription, worker
from app.errors import LLMError, SubscriptionError


class _UnixServer(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True


class MockOAuthState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.health_ok = True
        self.status_code = 200
        self.status_payload: dict[str, object] = {
            "connection": "connected",
            "plan_authorized": True,
            "pause_reason": None,
            "action": "none",
        }
        self.models_status = 200
        self.models_payload: dict[str, object] = {
            "models": [
                {"slug": "gpt-5-mini", "display_name": "GPT-5 Mini"},
                {"slug": "gpt-5", "display_name": "GPT-5"},
            ]
        }
        self.models_calls = 0
        self.generate_calls: list[dict] = []
        self.replies: list[str] = []
        self.generate_mode = "ok"  # ok | json_ok | invalid_json | pre_error | busy | usage_limit_pre | usage_limit_mid | retry_later_503 | payload_413 | drop_midstream | bad_request_id | slow | forbidden_account | forbidden_scope
        self.pre_error_status = 403
        self.pre_error_body: dict[str, object] = {}
        self.upstream_request_id = "req_upstream_mock_123"
        self.done_usage: object = {
            "input_tokens": 25,
            "output_tokens": 10,
            "total_tokens": 35,
            "cached_tokens": 5,
            "reasoning_tokens": 2,
        }
        self.slow_release = threading.Event()
        self.slow_entered = threading.Event()


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        ev = "message"
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((ev, json.loads("\n".join(data_lines))))
    return events


def _start_mock_oauth(sock_path: Path, state: MockOAuthState) -> tuple[_UnixServer, threading.Thread]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def address_string(self) -> str:
            return "local"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, body: dict, *, upstream_id: str | None = None) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if upstream_id:
                self.send_header("X-Upstream-Request-Id", upstream_id)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/healthz":
                if state.health_ok:
                    self._send_json(200, {"ok": True})
                else:
                    self._send_json(503, {"code": "storage_error", "action": "check_storage"})
                return
            if self.path == "/v1/status":
                self._send_json(state.status_code, state.status_payload)
                return
            if self.path == "/v1/models":
                with state.lock:
                    state.models_calls += 1
                self._send_json(state.models_status, state.models_payload)
                return
            self._send_json(404, {"code": "not_found", "action": "fix_request"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/v1/generate":
                self._send_json(404, {"code": "not_found", "action": "fix_request"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            req_id = body.get("request_id")
            with state.lock:
                state.generate_calls.append(body)
                reply = state.replies.pop(0) if state.replies else None
                mode = state.generate_mode
                if reply is not None:
                    mode = "scripted"
                upstream_id = state.upstream_request_id
                done_usage = state.done_usage

            if mode == "busy":
                self._send_json(409, {"code": "busy", "action": "retry_later", "request_id": req_id})
                return
            if mode == "usage_limit_pre":
                with state.lock:
                    state.status_payload["pause_reason"] = "subscription_sharing_usage_limit_exceeded"
                    state.status_payload["action"] = "manage_usage"
                self._send_json(
                    429,
                    {
                        "code": "subscription_sharing_usage_limit_exceeded",
                        "action": "manage_usage",
                        "request_id": req_id,
                        "upstream_request_id": upstream_id,
                    },
                    upstream_id=upstream_id,
                )
                return
            if mode == "retry_later_503":
                self._send_json(
                    503,
                    {
                        "code": "subscription_sharing_usage_unavailable",
                        "action": "retry_later",
                        "request_id": req_id,
                        "upstream_request_id": upstream_id,
                    },
                    upstream_id=upstream_id,
                )
                return
            if mode == "payload_413":
                self._send_json(413, {"code": "payload_too_large", "action": "fix_request"})
                return
            if mode == "forbidden_account":
                self._send_json(
                    403,
                    {
                        "code": "subscription_sharing_user_not_eligible",
                        "action": "check_account",
                        "request_id": req_id,
                        "upstream_request_id": upstream_id,
                    },
                    upstream_id=upstream_id,
                )
                return
            if mode == "forbidden_scope":
                self._send_json(
                    403,
                    {
                        "code": "chatpass_v2_scope_not_authorized",
                        "action": "check_permissions",
                        "request_id": req_id,
                        "upstream_request_id": upstream_id,
                    },
                    upstream_id=upstream_id,
                )
                return
            if mode == "pre_error":
                self._send_json(state.pre_error_status, state.pre_error_body, upstream_id=upstream_id)
                return

            # SSE streaming responses
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("X-Upstream-Request-Id", upstream_id)
            self.send_header("Connection", "close")
            self.end_headers()

            def send_sse(ev: str, payload: dict) -> None:
                frame = f"event: {ev}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()

            def send_done() -> None:
                payload: dict[str, object] = {"request_id": req_id, "upstream_request_id": upstream_id}
                if done_usage is not None:
                    payload["usage"] = done_usage
                send_sse("done", payload)

            if mode == "scripted":
                send_sse("delta", {"request_id": req_id, "text": reply})
                send_done()
            elif mode == "ok":
                send_sse("delta", {"request_id": req_id, "text": "hello "})
                send_sse("delta", {"request_id": req_id, "text": "world"})
                with state.lock:
                    if state.status_payload.get("action") == "manage_usage":
                        state.status_payload["pause_reason"] = None
                        state.status_payload["action"] = "none"
                send_done()
            elif mode == "json_ok":
                send_sse("delta", {"request_id": req_id, "text": '{"questions":["Q1?","Q2?"]}'})
                send_done()
            elif mode == "invalid_json":
                send_sse("delta", {"request_id": req_id, "text": "Sorry, I did not format JSON."})
                send_done()
            elif mode == "usage_limit_mid":
                send_sse("delta", {"request_id": req_id, "text": "partial "})
                with state.lock:
                    state.status_payload["pause_reason"] = "subscription_sharing_usage_limit_exceeded"
                    state.status_payload["action"] = "manage_usage"
                send_sse(
                    "error",
                    {
                        "request_id": req_id,
                        "code": "subscription_sharing_usage_limit_exceeded",
                        "action": "manage_usage",
                        "upstream_request_id": upstream_id,
                    },
                )
            elif mode == "drop_midstream":
                send_sse("delta", {"request_id": req_id, "text": "partial without done"})
                # Drop connection abruptly without terminal done/error
            elif mode == "bad_request_id":
                send_sse("delta", {"request_id": "00000000-0000-4000-8000-000000000000", "text": "wrong id"})
            elif mode == "slow":
                send_sse("delta", {"request_id": req_id, "text": "first "})
                state.slow_entered.set()
                state.slow_release.wait(timeout=5.0)
                send_sse("delta", {"request_id": req_id, "text": "second"})
                send_sse("done", {"request_id": req_id, "upstream_request_id": upstream_id})

    server = _UnixServer(str(sock_path), Handler)
    os.chmod(sock_path, 0o660)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture()
def p1_env(tmp_path: Path, monkeypatch):
    sock_dir = Path(tempfile.mkdtemp(prefix="llp1-", dir="/tmp"))
    sock_path = sock_dir / "a.sock"
    data_root = tmp_path / "data"

    monkeypatch.setenv("LITERATURE_LAB_DATA_DIR", str(data_root))
    monkeypatch.setenv("LITERATURE_LAB_CROSSREF_ENABLED", "false")
    monkeypatch.setenv("LITERATURE_LAB_AUTO_INGEST", "false")
    monkeypatch.setenv("LITERATURE_LAB_ALLOW_LLM_METADATA", "false")
    monkeypatch.setenv("LITERATURE_LAB_LLM_PROVIDER", "subscription")
    monkeypatch.setenv("LITERATURE_LAB_EMBED_MODEL", "")
    monkeypatch.setenv("CHATGPT_OAUTH_APP_SOCKET", str(sock_path))

    config.reload_config()
    db.reset_conn()
    subscription.reset_state()
    retrieval.reset_embed_check()
    main._suggest_cache.clear()
    main.LINT_JOBS.clear()

    state = MockOAuthState()
    server, thread = _start_mock_oauth(sock_path, state)
    with TestClient(main.app) as client:
        yield client, state, sock_path, data_root
        assert worker.wait_idle(timeout=10.0)
        db.reset_conn()
        subscription.reset_state()
    server.shutdown()
    server.server_close()
    shutil.rmtree(sock_dir, ignore_errors=True)


def test_p1_offline_and_auth_states(p1_env):
    client, state, sock_path, _ = p1_env

    # Local routes still work even if socket disappears
    sock_path.unlink()
    st = client.get("/api/status").json()
    assert st["subscription"]["service_online"] is False
    assert st["subscription"]["connection"] == "offline"
    assert client.post("/api/projects", json={"name": "Offline Check"}).status_code == 200

    r_mod_off = client.get("/api/subscription/models")
    assert r_mod_off.status_code == 503
    assert r_mod_off.json()["code"] == "service_offline"

    r_str_off = client.post("/api/subscription/test-stream", json={"prompt": "hi"})
    assert r_str_off.status_code == 503
    assert r_str_off.json()["code"] == "service_offline"

    # Bring socket back in disconnected state
    server2, _ = _start_mock_oauth(sock_path, state)
    try:
        state.status_payload = {
            "connection": "disconnected",
            "plan_authorized": False,
            "pause_reason": None,
            "action": "none",
        }
        r_disc = client.get("/api/subscription/models")
        assert r_disc.status_code == 401
        assert r_disc.json()["code"] == "not_connected"
        assert r_disc.json()["action"] == "authorize"
        assert client.post("/api/subscription/test-stream", json={"prompt": "hi"}).status_code == 401

        # Connected but plan not authorized -> 403 plan_not_authorized
        state.status_payload = {
            "connection": "connected",
            "plan_authorized": False,
            "pause_reason": "plan_not_authorized",
            "action": "authorize_plan",
        }
        r_unauth_plan = client.post("/api/subscription/test-stream", json={"prompt": "hi"})
        assert r_unauth_plan.status_code == 403
        assert r_unauth_plan.json()["code"] == "plan_not_authorized"
        assert r_unauth_plan.json()["action"] == "authorize_plan"

        # Connected & authorized -> fetch models, then switch to reauth_required -> catalog cleared
        state.status_payload = {
            "connection": "connected",
            "plan_authorized": True,
            "pause_reason": None,
            "action": "none",
        }
        assert client.get("/api/subscription/models").status_code == 200
        assert client.put("/api/subscription/model", json={"model": "gpt-5-mini"}).status_code == 200

        state.status_payload = {
            "connection": "reauth_required",
            "plan_authorized": True,
            "pause_reason": "invalid_grant",
            "action": "reauthorize",
        }
        r_reauth = client.post("/api/subscription/test-stream", json={"prompt": "hi"})
        assert r_reauth.status_code == 401
        assert r_reauth.json()["code"] == "reauth_required"
        assert r_reauth.json()["action"] == "reauthorize"
        st_after = client.get("/api/status").json()
        assert st_after["subscription"]["model_valid"] is None
        assert state.generate_calls == []

        # Upstream 403 account eligibility & scope errors
        state.status_payload = {
            "connection": "connected",
            "plan_authorized": True,
            "pause_reason": None,
            "action": "none",
        }
        state.generate_mode = "forbidden_account"
        r_acc = client.post("/api/subscription/test-stream", json={"prompt": "hi"})
        assert r_acc.status_code == 403
        assert r_acc.json()["code"] == "subscription_sharing_user_not_eligible"
        assert r_acc.json()["action"] == "check_account"

        state.generate_mode = "forbidden_scope"
        r_scope = client.post("/api/subscription/test-stream", json={"prompt": "hi"})
        assert r_scope.status_code == 403
        assert r_scope.json()["code"] == "chatpass_v2_scope_not_authorized"
        assert r_scope.json()["action"] == "check_permissions"
    finally:
        server2.shutdown()
        server2.server_close()


def test_p1_models_persistence_and_account_switch(p1_env):
    client, state, _, _ = p1_env

    # Initial model catalog shows needs_selection=True
    r_cat = client.get("/api/subscription/models")
    assert r_cat.status_code == 200
    cat = r_cat.json()
    assert len(cat["models"]) == 2
    assert cat["needs_selection"] is True
    assert cat["selected_model"] == ""

    # Generating before selecting a model fails cleanly without hitting /v1/generate
    r_no_model = client.post("/api/subscription/test-stream", json={"prompt": "hello"})
    assert r_no_model.status_code == 400
    assert r_no_model.json()["code"] == "model_not_available"
    assert r_no_model.json()["action"] == "choose_model"
    assert state.generate_calls == []

    # Reject unknown model slug
    r_bad_sel = client.put("/api/subscription/model", json={"model": "nonexistent-slug"})
    assert r_bad_sel.status_code == 400
    assert r_bad_sel.json()["code"] == "model_not_available"

    # Save valid model slug and confirm persistence across db.reset_conn() + subscription.reset_state()
    r_ok_sel = client.put("/api/subscription/model", json={"model": "gpt-5-mini"})
    assert r_ok_sel.status_code == 200
    assert r_ok_sel.json()["selected_model"] == "gpt-5-mini"

    db.reset_conn()
    subscription.reset_state()
    st_reloaded = client.get("/api/status").json()
    assert st_reloaded["model"] == "gpt-5-mini"
    assert st_reloaded["subscription"]["selected_model"] == "gpt-5-mini"

    # Simulate account switch where gpt-5-mini is no longer in visible catalog
    state.models_payload = {"models": [{"slug": "gpt-5-alt", "display_name": "GPT-5 Alt"}]}
    r_cat2 = client.get("/api/subscription/models")
    assert r_cat2.status_code == 200
    assert r_cat2.json()["selected_valid"] is False
    assert r_cat2.json()["needs_selection"] is True

    # Generation is blocked locally after catalog re-validation until user selects a valid model
    r_blocked = client.post("/api/subscription/test-stream", json={"prompt": "hello"})
    assert r_blocked.status_code == 400
    assert r_blocked.json()["code"] == "model_not_available"
    assert state.generate_calls == []


def test_p1_streaming_payload_contract_and_sanitized_audit(p1_env, capsys):
    client, state, _, data_root = p1_env

    assert client.put("/api/subscription/model", json={"model": "gpt-5-mini"}).status_code == 200

    # 1. Synthetic SSE streaming test
    secret_marker = "CONFIDENTIAL_SYNTHETIC_PROMPT_TOKEN_XYZ"
    r_stream = client.post(
        "/api/subscription/test-stream",
        json={"prompt": f"Echo test {secret_marker}", "instructions": "Reply concisely."},
    )
    assert r_stream.status_code == 200
    events = _parse_sse(r_stream.text)
    assert [ev for ev, _ in events] == ["delta", "delta", "done"]
    assert events[0][1]["text"] == "hello "
    assert events[1][1]["text"] == "world"
    req_id = events[2][1]["request_id"]
    assert str(UUID(req_id)) == req_id
    assert events[2][1]["upstream_request_id"] == state.upstream_request_id
    assert events[2][1]["usage"] == state.done_usage

    # Verify wire payload sent to chatgpt-oauth has ZERO Ollama params
    wire = state.generate_calls[-1]
    assert set(wire.keys()) == {"request_id", "model", "instructions", "input", "output"}
    assert wire["model"] == "gpt-5-mini"
    assert wire["output"] == "text"
    assert wire["instructions"] == "Reply concisely."
    assert wire["input"] == [{"role": "user", "content": f"Echo test {secret_marker}"}]
    for forbidden in ("temperature", "num_ctx", "think", "format"):
        assert forbidden not in wire

    # 2. llm.chat & llm.chat_json through adapter
    chat_meta: dict = {}
    text_out = llm.chat(
        [
            {"role": "system", "content": "System guidance"},
            {"role": "user", "content": "User prompt"},
            {"role": "assistant", "content": "Earlier reply"},
            {"role": "user", "content": "Follow-up"},
        ],
        meta=chat_meta,
    )
    assert text_out == "hello world"
    assert chat_meta["usage"] == state.done_usage
    wire2 = state.generate_calls[-1]
    assert wire2["instructions"] == "System guidance"
    assert [m["role"] for m in wire2["input"]] == ["user", "assistant", "user"]

    state.generate_mode = "json_ok"
    parsed = llm.chat_json(
        [{"role": "user", "content": "Give questions"}],
        {"type": "object", "properties": {"questions": {"type": "array"}}, "required": ["questions"]},
    )
    assert parsed == {"questions": ["Q1?", "Q2?"]}
    wire3 = state.generate_calls[-1]
    assert "Respond ONLY with a single valid JSON object" in wire3["instructions"]

    # Verify audit logs contain sanitized metadata only (never prompt/output text) and no llm-problems.log
    captured = capsys.readouterr()
    assert req_id in captured.err
    assert state.upstream_request_id in captured.err
    assert '"usage":{"input_tokens":25,"output_tokens":10,"total_tokens":35,"cached_tokens":5,"reasoning_tokens":2}' in captured.err
    assert secret_marker not in captured.err
    assert "hello world" not in captured.err
    assert not (data_root / "logs" / "llm-problems.log").exists()


def test_p1_usage_limit_pause_and_resume(p1_env):
    client, state, _, _ = p1_env
    assert client.put("/api/subscription/model", json={"model": "gpt-5-mini"}).status_code == 200

    # 1. Pre-stream 429 manage_usage latches local pause
    state.generate_mode = "usage_limit_pre"
    r1 = client.post("/api/subscription/test-stream", json={"prompt": "hi"})
    assert r1.status_code == 429
    assert r1.json()["code"] == "subscription_sharing_usage_limit_exceeded"
    assert r1.json()["action"] == "manage_usage"
    hits_before = len(state.generate_calls)

    # Next request is blocked locally without hitting mock /v1/generate
    r2 = client.post("/api/subscription/test-stream", json={"prompt": "hi again"})
    assert r2.status_code == 429
    assert r2.json()["action"] == "manage_usage"
    assert len(state.generate_calls) == hits_before

    # Status shows usage_paused=True
    st_paused = client.get("/api/status").json()
    assert st_paused["subscription"]["usage_paused"] is True
    assert st_paused["generation_ready"] is False

    # User confirms resume -> next request succeeds and clears limit
    state.generate_mode = "ok"
    r_res = client.post("/api/subscription/resume")
    assert r_res.status_code == 200
    assert r_res.json()["subscription"]["usage_paused"] is False

    r3 = client.post("/api/subscription/test-stream", json={"prompt": "after resume"})
    assert r3.status_code == 200
    assert _parse_sse(r3.text)[-1][0] == "done"
    assert client.get("/api/status").json()["subscription"]["usage_paused"] is False

    # 2. Mid-stream SSE error manage_usage also latches pause
    state.generate_mode = "usage_limit_mid"
    r4 = client.post("/api/subscription/test-stream", json={"prompt": "mid limit"})
    assert r4.status_code == 200
    evs4 = _parse_sse(r4.text)
    assert evs4[-1][0] == "error"
    assert evs4[-1][1]["code"] == "subscription_sharing_usage_limit_exceeded"
    assert evs4[-1][1]["action"] == "manage_usage"
    assert evs4[-1][1]["partial_received"] is True

    hits_mid = len(state.generate_calls)
    r5 = client.post("/api/subscription/test-stream", json={"prompt": "blocked after mid"})
    assert r5.status_code == 429
    assert len(state.generate_calls) == hits_mid


def test_p1_busy_retry_later_and_payload_limits(p1_env):
    client, state, _, _ = p1_env
    assert client.put("/api/subscription/model", json={"model": "gpt-5-mini"}).status_code == 200

    # 1. Server 409 busy
    state.generate_mode = "busy"
    r_busy = client.post("/api/subscription/test-stream", json={"prompt": "hi"})
    assert r_busy.status_code == 409
    assert r_busy.json()["code"] == "busy"
    assert r_busy.json()["action"] == "retry_later"

    # 2. Local single-inflight lock contention returns 409 busy without hitting server twice
    state.generate_mode = "slow"
    state.slow_entered.clear()
    state.slow_release.clear()
    calls_before = len(state.generate_calls)
    holder: list[str] = []

    def _run_slow():
        holder.append(llm.chat([{"role": "user", "content": "slow req"}]))

    t = threading.Thread(target=_run_slow, daemon=True)
    t.start()
    assert state.slow_entered.wait(timeout=3.0)
    try:
        r_conc = client.post("/api/subscription/test-stream", json={"prompt": "concurrent"})
        assert r_conc.status_code == 409
        assert r_conc.json()["code"] == "busy"
        assert len(state.generate_calls) == calls_before + 1
    finally:
        state.slow_release.set()
        t.join(timeout=5.0)
    assert holder == ["first second"]

    # 3. 503 retry_later does NOT stack retries in Literature Lab (exactly 1 request sent)
    state.generate_mode = "retry_later_503"
    before_503 = len(state.generate_calls)
    r_503 = client.post("/api/subscription/test-stream", json={"prompt": "transient"})
    assert r_503.status_code == 503
    assert r_503.json()["code"] == "subscription_sharing_usage_unavailable"
    assert r_503.json()["action"] == "retry_later"
    assert len(state.generate_calls) == before_503 + 1

    # 4. Local pre-flight payload limit validation (zero socket calls)
    before_limits = len(state.generate_calls)
    with pytest.raises(SubscriptionError) as exc_instr:
        llm.chat(
            [
                {"role": "system", "content": "x" * (subscription.MAX_INSTRUCTIONS_CHARS + 1)},
                {"role": "user", "content": "hi"},
            ]
        )
    assert exc_instr.value.http_status == 413
    assert exc_instr.value.code == "payload_too_large"

    with pytest.raises(SubscriptionError) as exc_msgs:
        llm.chat([{"role": "user", "content": "hi"} for _ in range(subscription.MAX_INPUT_MESSAGES + 1)])
    assert exc_msgs.value.http_status == 413

    with pytest.raises(SubscriptionError) as exc_chars:
        llm.chat([{"role": "user", "content": "a" * (subscription.DEFAULT_MAX_TEXT_CHARS + 1)}])
    assert exc_chars.value.http_status == 413
    assert len(state.generate_calls) == before_limits

    # Server 413 mapping
    state.generate_mode = "payload_413"
    r_413 = client.post("/api/subscription/test-stream", json={"prompt": "ok size"})
    assert r_413.status_code == 413
    assert r_413.json()["code"] == "payload_too_large"


def test_p1_midstream_drop_and_single_attempt_json(p1_env):
    client, state, _, data_root = p1_env
    assert client.put("/api/subscription/model", json={"model": "gpt-5-mini"}).status_code == 200

    # 1. Mid-stream EOF without done -> result_unknown, zero auto-replay
    state.generate_mode = "drop_midstream"
    before_drop = len(state.generate_calls)
    with pytest.raises(SubscriptionError) as exc_drop:
        llm.chat([{"role": "user", "content": "stream drop"}])
    assert exc_drop.value.code == "result_unknown"
    assert exc_drop.value.action == "check_result"
    assert exc_drop.value.partial_received is True
    assert len(state.generate_calls) == before_drop + 1

    r_stream_drop = client.post("/api/subscription/test-stream", json={"prompt": "drop via sse"})
    assert r_stream_drop.status_code == 200
    evs = _parse_sse(r_stream_drop.text)
    assert evs[0][0] == "delta"
    assert evs[-1][0] == "error"
    assert evs[-1][1]["code"] == "result_unknown"
    assert evs[-1][1]["partial_received"] is True

    # 2. Mismatched request_id in SSE -> invalid_response_stream
    state.generate_mode = "bad_request_id"
    with pytest.raises(SubscriptionError) as exc_bad_id:
        llm.chat([{"role": "user", "content": "mismatch"}])
    assert exc_bad_id.value.code == "invalid_response_stream"

    # 3. Non-JSON response in chat_json -> fails after 1 attempt (no silent quota-burning retry)
    state.generate_mode = "invalid_json"
    before_json = len(state.generate_calls)
    with pytest.raises(LLMError):
        llm.chat_json(
            [{"role": "user", "content": "return json"}],
            {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
        )
    assert len(state.generate_calls) == before_json + 1
    assert not (data_root / "logs" / "llm-problems.log").exists()


def test_p1_token_usage_persistence_ask_and_edge_cases(p1_env):
    client, state, _, _ = p1_env
    assert client.put("/api/subscription/model", json={"model": "gpt-5-mini"}).status_code == 200

    # 1. Valid usage persisted from test-stream
    state.done_usage = {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16}
    r_stream = client.post("/api/subscription/test-stream", json={"prompt": "ping"})
    assert r_stream.status_code == 200
    evs = _parse_sse(r_stream.text)
    assert evs[-1][0] == "done"
    assert evs[-1][1]["usage"] == {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16}

    st = client.get("/api/status").json()
    assert st["subscription"]["usage_totals"]["requests"] == 1
    assert st["subscription"]["usage_totals"]["total_tokens"] == 16

    # 2. Usage persisted onto Ask chat rows and summary endpoint
    proj = client.post("/api/projects", json={"name": "Usage Ask"}).json()
    pid = proj["id"]
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Empirical sample period is 2010 to 2019 for European firms.")
    up = client.post(
        f"/api/projects/{pid}/upload",
        files=[("files", ("usage.pdf", doc.tobytes(), "application/pdf"))],
    ).json()
    paper_id = up["added"][0]
    assert worker.wait_idle(timeout=10.0)

    state.replies = ["The sample covers 2010 to 2019 [1]."]
    state.done_usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    r_ask = client.post(
        f"/api/projects/{pid}/ask",
        json={"question": "What is the empirical sample period?", "mode": "papers", "paper_ids": [paper_id]},
    )
    assert r_ask.status_code == 200
    assert r_ask.json()["usage"] == {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    chats = client.get(f"/api/projects/{pid}/chats").json()
    assert chats[-1]["usage"] == {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}

    # Persisted across db.reset_conn()
    db.reset_conn()
    summary = client.get("/api/subscription/usage").json()
    assert summary["totals"]["requests"] == 2
    assert summary["totals"]["requests_with_usage"] == 2
    assert summary["totals"]["input_tokens"] == 112
    assert summary["totals"]["output_tokens"] == 24
    assert summary["totals"]["total_tokens"] == 136
    assert summary["last_24h"]["total_tokens"] == 136
    assert summary["recent"][0]["task_type"] == "ask"
    assert summary["recent"][1]["task_type"] == "test_stream"

    # 3. Malformed usage fields are sanitized safely
    state.done_usage = {
        "input_tokens": 8,
        "output_tokens": -5,
        "total_tokens": True,
        "cached_tokens": "bad",
        "extra_field": 999,
    }
    r_mal = client.post("/api/subscription/test-stream", json={"prompt": "malformed usage"})
    assert r_mal.status_code == 200
    evs_mal = _parse_sse(r_mal.text)
    assert evs_mal[-1][0] == "done"
    assert evs_mal[-1][1]["usage"] == {"input_tokens": 8}

    # 4. Omitted usage still records request without incrementing requests_with_usage
    state.done_usage = None
    r_none = client.post("/api/subscription/test-stream", json={"prompt": "no usage"})
    assert r_none.status_code == 200
    evs_none = _parse_sse(r_none.text)
    assert evs_none[-1][0] == "done"
    assert "usage" not in evs_none[-1][1]

    summary2 = client.get("/api/subscription/usage").json()
    assert summary2["totals"]["requests"] == 4
    assert summary2["totals"]["requests_with_usage"] == 3
    assert summary2["totals"]["input_tokens"] == 120
    assert summary2["recent"][0]["usage"] is None
