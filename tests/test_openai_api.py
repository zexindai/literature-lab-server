"""Tests for Standard OpenAI API client (/v1/models, /v1/responses, /v1/chat/completions)."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

from fastapi.testclient import TestClient
import pytest

from app import config, db, llm, main, openai_client, retrieval, worker
from test_p0_local import _make_pdf


class MockOpenAIState:
    def __init__(self) -> None:
        self.expected_key = "test-secret-key"
        self.models = [
            {"id": "google/gemini-embedding-001", "object": "model", "owned_by": "google"},
            {"id": "google/gemini-embedding-2", "object": "model", "owned_by": "google"},
            {"id": "chatgpt/gpt-6.3-astra", "object": "model", "owned_by": "openai"},
            {"id": "gpt-5-mini", "object": "model", "owned_by": "openai"},
        ]
        self.generate_calls: list[dict] = []
        self.chat_calls: list[dict] = []
        self.replies: list[str] = []
        self.generate_mode = "normal"
        self.reject_responses_with: tuple[int, dict] | None = None
        self.reject_stream_options = False
        self.next_usage: dict = {
            "input_tokens": 120,
            "input_tokens_details": {"cached_tokens": 32},
            "output_tokens": 18,
            "output_tokens_details": {"reasoning_tokens": 4},
            "total_tokens": 138,
        }
        self.next_web_annotations: list[dict] = []


def _start_mock_openai(state: MockOpenAIState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, status_code: int, payload: dict, *, headers: dict[str, str] | None = None):
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            if not state.expected_key:
                return True
            return self.headers.get("Authorization") == f"Bearer {state.expected_key}"

        def do_GET(self):  # noqa: N802
            if not self._check_auth():
                self._send_json(401, {"error": {"message": f"bad key {state.expected_key}", "code": "invalid_api_key"}})
                return
            if self.path == "/v1/models":
                self._send_json(200, {"object": "list", "data": state.models})
                return
            self._send_json(404, {"error": {"message": "not found", "code": "not_found"}})

        def _write_sse_frame(self, event: str | None, payload: dict | str):
            data_str = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
            frame = ""
            if event:
                frame += f"event: {event}\n"
            frame += f"data: {data_str}\n\n"
            self.wfile.write(frame.encode("utf-8"))
            self.wfile.flush()

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))

            if state.generate_mode == "auth_401" or not self._check_auth():
                self._send_json(
                    401,
                    {"error": {"message": f"secret-leak-{state.expected_key}", "code": "invalid_api_key"}},
                    headers={"X-Request-Id": "req_auth_err"},
                )
                return

            if self.path == "/v1/responses":
                state.generate_calls.append(body)
                if state.reject_responses_with is not None:
                    code, err_body = state.reject_responses_with
                    self._send_json(code, err_body)
                    return

                used_reply = False
                if state.replies:
                    reply_text = state.replies.pop(0)
                    used_reply = True
                elif state.generate_mode == "usage_limit_pre":
                    self._send_json(
                        429,
                        {
                            "error": {
                                "message": "Usage limit reached",
                                "code": "subscription_sharing_usage_limit_exceeded",
                                "action": "manage_usage",
                            }
                        },
                        headers={"X-Request-Id": "req_limit_pre"},
                    )
                    return
                elif state.generate_mode == "busy":
                    self._send_json(
                        409,
                        {"error": {"message": "Busy", "code": "busy", "action": "retry_later"}},
                    )
                    return
                elif state.generate_mode == "rate_429":
                    self._send_json(
                        429,
                        {"error": {"message": "Too many requests", "code": "rate_limit_exceeded"}},
                    )
                    return
                else:
                    reply_text = "Hello from mock OpenAI!"

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.send_header("X-Request-Id", "req_resp_001")
                self.end_headers()
                self.close_connection = True

                self._write_sse_frame(
                    "response.created",
                    {"type": "response.created", "response": {"id": "resp_upstream_01", "status": "in_progress"}},
                )

                if not used_reply and state.generate_mode == "drop_midstream":
                    self._write_sse_frame(
                        "response.output_text.delta",
                        {"type": "response.output_text.delta", "delta": "partial text without completion"},
                    )
                    return

                if not used_reply and state.generate_mode == "usage_limit_mid":
                    self._write_sse_frame(
                        "response.output_text.delta",
                        {"type": "response.output_text.delta", "delta": "partial text"},
                    )
                    self._write_sse_frame(
                        "response.failed",
                        {
                            "type": "response.failed",
                            "response": {
                                "id": "resp_upstream_01",
                                "error": {
                                    "code": "subscription_sharing_usage_limit_exceeded",
                                    "action": "manage_usage",
                                },
                            },
                        },
                    )
                    return

                tools = body.get("tools") or []
                has_web_tool = any(isinstance(t, dict) and t.get("type") == "web_search" for t in tools)
                if has_web_tool:
                    self._write_sse_frame(
                        "response.web_search_call.in_progress",
                        {"type": "response.web_search_call.in_progress"},
                    )
                    self._write_sse_frame(
                        "response.web_search_call.searching",
                        {"type": "response.web_search_call.searching"},
                    )

                mid = max(1, len(reply_text) // 2)
                for part in (reply_text[:mid], reply_text[mid:]):
                    if part:
                        self._write_sse_frame(
                            "response.output_text.delta",
                            {"type": "response.output_text.delta", "delta": part},
                        )

                completed_resp: dict = {
                    "id": "resp_upstream_01",
                    "status": "completed",
                    "model": body.get("model"),
                    "usage": state.next_usage,
                }
                if has_web_tool and state.next_web_annotations:
                    completed_resp["output"] = [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": reply_text,
                                    "annotations": list(state.next_web_annotations),
                                }
                            ],
                        }
                    ]
                self._write_sse_frame(
                    "response.completed",
                    {"type": "response.completed", "response": completed_resp},
                )
                return

            if self.path == "/v1/chat/completions":
                state.chat_calls.append(body)
                if state.reject_stream_options and "stream_options" in body:
                    self._send_json(400, {"error": {"message": "Unknown parameter: stream_options", "code": "invalid_request"}})
                    return

                reply_text = state.replies.pop(0) if state.replies else "Fallback completion!"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.send_header("X-Request-Id", "req_chat_001")
                self.end_headers()
                self.close_connection = True

                mid = max(1, len(reply_text) // 2)
                for idx, part in enumerate((reply_text[:mid], reply_text[mid:])):
                    if not part:
                        continue
                    self._write_sse_frame(
                        None,
                        {
                            "id": "chatcmpl_up_01",
                            "choices": [{"index": 0, "delta": {"content": part}, "finish_reason": None}],
                        },
                    )
                self._write_sse_frame(
                    None,
                    {
                        "id": "chatcmpl_up_01",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    },
                )
                self._write_sse_frame(
                    None,
                    {
                        "id": "chatcmpl_up_01",
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 50,
                            "completion_tokens": 10,
                            "total_tokens": 60,
                            "prompt_tokens_details": {"cached_tokens": 8},
                            "completion_tokens_details": {"reasoning_tokens": 2},
                        },
                    },
                )
                self._write_sse_frame(None, "[DONE]")
                return

            self._send_json(404, {"error": {"message": "unknown path", "code": "not_found"}})

        def log_message(self, format, *args):  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture()
def openai_env(tmp_path, monkeypatch):
    state = MockOpenAIState()
    server, thread = _start_mock_openai(state)
    base_url = f"http://127.0.0.1:{server.server_port}/v1"

    monkeypatch.setenv("LITERATURE_LAB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("LITERATURE_LAB_CROSSREF_ENABLED", "false")
    monkeypatch.setenv("LITERATURE_LAB_AUTO_INGEST", "false")
    monkeypatch.setenv("LITERATURE_LAB_ALLOW_LLM_METADATA", "false")
    monkeypatch.setenv("LITERATURE_LAB_LLM_PROVIDER", "openai")
    monkeypatch.setenv("LITERATURE_LAB_EMBED_MODEL", "")
    monkeypatch.setenv("OPENAI_BASE_URL", base_url)
    monkeypatch.setenv("OPENAI_API_KEY", state.expected_key)
    monkeypatch.setenv("OPENAI_MODEL", "")

    config.reload_config()
    openai_client.reset_state()
    db.reset_conn()
    retrieval.reset_embed_check()
    main._suggest_cache.clear()

    try:
        with TestClient(main.app) as client:
            yield client, state, tmp_path / "data", base_url
            assert worker.wait_idle(timeout=10.0)
            db.reset_conn()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    events = []
    for block in raw.strip().split("\n\n"):
        if not block.strip():
            continue
        ev = "message"
        data = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        if data:
            events.append((ev, json.loads(data)))
    return events


def test_openai_models_filter_embeddings_persistence_and_no_secret_leak(openai_env):
    client, state, _, _ = openai_env

    st = client.get("/api/status").json()
    assert st["provider"] == "openai"
    assert st["generation_ready"] is False
    assert st["openai"]["configured"] is True
    assert state.expected_key not in json.dumps(st)

    r_models = client.get("/api/llm/models")
    assert r_models.status_code == 200
    slugs = [m["slug"] for m in r_models.json()["models"]]
    assert slugs == ["chatgpt/gpt-6.3-astra", "gpt-5-mini"]
    assert all("embedding" not in s for s in slugs)

    r_sel = client.put("/api/llm/model", json={"model": "chatgpt/gpt-6.3-astra"})
    assert r_sel.status_code == 200
    assert r_sel.json()["selected_model"] == "chatgpt/gpt-6.3-astra"

    # Model selection persists in SQLite across connection reset
    db.reset_conn()
    st2 = client.get("/api/status").json()
    assert st2["generation_ready"] is True
    assert st2["model"] == "chatgpt/gpt-6.3-astra"
    assert openai_client.get_selected_model() == "chatgpt/gpt-6.3-astra"


def test_openai_responses_streaming_usage_and_persistence(openai_env, capsys):
    client, state, data_root, _ = openai_env
    assert client.put("/api/llm/model", json={"model": "chatgpt/gpt-6.3-astra"}).status_code == 200
    state.replies = ["2010–2019 [1]"]

    with client.stream(
        "POST",
        "/api/llm/test-stream",
        json={"prompt": "What years?", "instructions": "Cite [1]."},
    ) as resp:
        assert resp.status_code == 200
        body = resp.read().decode("utf-8")

    events = _parse_sse(body)
    assert [e[0] for e in events if e[0] == "delta"] == ["delta", "delta"]
    done_ev, done_payload = events[-1]
    assert done_ev == "done"
    assert done_payload["text"] == "2010–2019 [1]"
    assert done_payload["upstream_request_id"] == "resp_upstream_01"
    assert done_payload["usage"] == {
        "input_tokens": 120,
        "output_tokens": 18,
        "total_tokens": 138,
        "cached_tokens": 32,
        "reasoning_tokens": 4,
    }

    sent = state.generate_calls[0]
    assert sent["model"] == "chatgpt/gpt-6.3-astra"
    assert sent["store"] is False
    assert sent["stream"] is True
    assert "temperature" not in sent
    assert sent["instructions"] == "Cite [1]."
    assert sent["input"] == [{"role": "user", "content": "What years?"}]

    usage = client.get("/api/llm/usage", params={"limit": 5}).json()
    assert usage["totals"]["requests"] == 1
    assert usage["totals"]["total_tokens"] == 138
    assert usage["recent"][0]["task_type"] == "test_stream"

    # Ask chat also records per-chat usage
    proj = client.post("/api/projects", json={"name": "Usage Test"}).json()
    pid = proj["id"]
    pdf = _make_pdf("Intro page", "Empirical sample spans 2010 to 2019.")
    assert client.post(f"/api/projects/{pid}/upload", files=[("files", ("p.pdf", pdf, "application/pdf"))]).is_success
    assert worker.wait_idle()

    state.replies = ["The sample covers 2010–2019 [1]."]
    r_ask = client.post(f"/api/projects/{pid}/ask", json={"question": "Empirical sample"})
    assert r_ask.status_code == 200
    assert r_ask.json()["usage"]["total_tokens"] == 138
    chats = client.get(f"/api/projects/{pid}/chats").json()
    assert chats[0]["usage"]["total_tokens"] == 138

    # Audit log on stderr must never expose prompt, paper text, or API key
    err_out = capsys.readouterr().err
    assert "test-secret-key" not in err_out
    assert "What years?" not in err_out
    assert "Empirical sample spans" not in err_out
    assert not (data_root / "logs" / "llm-problems.log").exists()


def test_openai_fallback_to_chat_completions_and_stream_options(openai_env):
    client, state, _, _ = openai_env
    assert client.put("/api/llm/model", json={"model": "gpt-5-mini"}).status_code == 200

    # Simulate an endpoint where /v1/responses rejects with unsupported_protocol and
    # /v1/chat/completions initially rejects stream_options with 400.
    state.reject_responses_with = (
        400,
        {"error": {"message": "unsupported protocol", "code": "unsupported_protocol"}},
    )
    state.reject_stream_options = True
    state.replies = ["Fallback works cleanly."]

    with client.stream("POST", "/api/llm/test-stream", json={"prompt": "Say hello."}) as resp:
        assert resp.status_code == 200
        events = _parse_sse(resp.read().decode("utf-8"))

    assert events[-1][0] == "done"
    assert events[-1][1]["text"] == "Fallback works cleanly."
    assert events[-1][1]["usage"] == {
        "input_tokens": 50,
        "output_tokens": 10,
        "total_tokens": 60,
        "cached_tokens": 8,
        "reasoning_tokens": 2,
    }
    assert len(state.generate_calls) == 1
    assert len(state.chat_calls) == 2
    assert "stream_options" in state.chat_calls[0]
    assert "stream_options" not in state.chat_calls[1]


def test_openai_errors_limit_latch_and_midstream_drop(openai_env):
    client, state, _, _ = openai_env
    assert client.put("/api/llm/model", json={"model": "chatgpt/gpt-6.3-astra"}).status_code == 200

    # 1. HTTP 401 never leaks upstream raw error message or API key
    state.generate_mode = "auth_401"
    r_auth = client.post("/api/llm/test-stream", json={"prompt": "hi"})
    assert r_auth.status_code == 401
    assert "secret-leak" not in r_auth.text
    assert state.expected_key not in r_auth.text

    # 2. HTTP 429 rate limit sets action=retry_later and pauses Wiki queue cleanly
    state.generate_mode = "rate_429"
    r_429 = client.post("/api/llm/test-stream", json={"prompt": "hi"})
    assert r_429.status_code == 429
    assert r_429.json()["action"] == "retry_later"

    # 3. Usage limit pause latches and requires POST /api/llm/resume
    state.generate_mode = "usage_limit_pre"
    r_lim = client.post("/api/llm/test-stream", json={"prompt": "hi"})
    assert r_lim.status_code == 429
    assert r_lim.json()["action"] == "manage_usage"
    st = client.get("/api/status").json()
    assert st["openai"]["usage_paused"] is True
    assert st["generation_ready"] is False

    # Blocked without issuing another upstream call while usage_paused
    before_calls = len(state.generate_calls)
    assert client.post("/api/llm/test-stream", json={"prompt": "blocked"}).status_code == 429
    assert len(state.generate_calls) == before_calls

    state.generate_mode = "normal"
    res = client.post("/api/llm/resume")
    assert res.status_code == 200
    assert res.json()["openai"]["usage_paused"] is False
    assert res.json()["generation_ready"] is True

    # 4. Midstream drop ends as result_unknown (partial_received=True)
    state.generate_mode = "drop_midstream"
    with client.stream("POST", "/api/llm/test-stream", json={"prompt": "drop"}) as resp:
        assert resp.status_code == 200
        events = _parse_sse(resp.read().decode("utf-8"))
    err_ev, err_payload = events[-1]
    assert err_ev == "error"
    assert err_payload["code"] == "result_unknown"
    assert err_payload["partial_received"] is True


def test_openai_requires_explicit_base_url(tmp_path, monkeypatch):
    monkeypatch.setenv("LITERATURE_LAB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("LITERATURE_LAB_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-only")
    monkeypatch.setenv("OPENAI_MODEL", "")

    config.reload_config()
    openai_client.reset_state()
    db.reset_conn()

    try:
        assert not hasattr(openai_client, "DEFAULT_OPENAI_BASE_URL")
        assert openai_client.effective_base_url() == ""
        assert openai_client.is_configured() is False
    finally:
        db.reset_conn()


def test_ask_stream_emits_status_deltas_and_saves_citations(openai_env):
    client, state, _, _ = openai_env
    assert client.put("/api/llm/model", json={"model": "chatgpt/gpt-6.3-astra"}).status_code == 200

    proj = client.post("/api/projects", json={"name": "Stream Ask Test"}).json()
    pid = proj["id"]
    pdf = _make_pdf("Intro page", "Team cohesion improves remote creativity.")
    assert client.post(f"/api/projects/{pid}/upload", files=[("files", ("team.pdf", pdf, "application/pdf"))]).is_success
    assert worker.wait_idle()

    expected_reply = "The study evaluates team cohesion in remote teams [1]."
    state.replies = [expected_reply]
    with client.stream(
        "POST",
        f"/api/projects/{pid}/ask/stream",
        json={"question": "team cohesion", "mode": "papers"},
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        events = _parse_sse(resp.read().decode("utf-8"))

    statuses = [p for ev, p in events if ev == "status"]
    deltas = [p["text"] for ev, p in events if ev == "delta"]
    assert any(s.get("stage") in ("searching", "generating") for s in statuses)
    assert len(deltas) >= 2
    assert "".join(deltas) == expected_reply

    done_ev, done_payload = events[-1]
    assert done_ev == "done"
    assert done_payload["id"]
    assert 'class="cite"' in done_payload["html"]
    assert any(c.get("used") for c in done_payload["citations"])
    assert done_payload["usage"]["total_tokens"] == 138

    chats = client.get(f"/api/projects/{pid}/chats").json()
    assert len(chats) == 1
    assert chats[0]["id"] == done_payload["id"]
    assert chats[0]["usage"]["total_tokens"] == 138


def test_ask_stream_rejects_invalid_citation_and_midstream_drop(openai_env):
    client, state, _, _ = openai_env
    assert client.put("/api/llm/model", json={"model": "chatgpt/gpt-6.3-astra"}).status_code == 200

    proj = client.post("/api/projects", json={"name": "Stream Error Test"}).json()
    pid = proj["id"]
    pdf = _make_pdf("Intro page", "Team cohesion improves remote creativity.")
    assert client.post(f"/api/projects/{pid}/upload", files=[("files", ("team.pdf", pdf, "application/pdf"))]).is_success
    assert worker.wait_idle()

    state.replies = ["Unsupported claim [99]."]
    with client.stream(
        "POST",
        f"/api/projects/{pid}/ask/stream",
        json={"question": "team cohesion", "mode": "papers"},
    ) as resp:
        assert resp.status_code == 200
        events_invalid = _parse_sse(resp.read().decode("utf-8"))
    assert events_invalid[-1][0] == "error"
    assert events_invalid[-1][1]["code"] == "ask_error"
    assert client.get(f"/api/projects/{pid}/chats").json() == []

    state.generate_mode = "drop_midstream"
    with client.stream(
        "POST",
        f"/api/projects/{pid}/ask/stream",
        json={"question": "team cohesion", "mode": "papers"},
    ) as resp:
        assert resp.status_code == 200
        events_drop = _parse_sse(resp.read().decode("utf-8"))
    assert events_drop[-1][0] == "error"
    assert events_drop[-1][1]["code"] == "result_unknown"
    assert events_drop[-1][1]["partial_received"] is True
    assert client.get(f"/api/projects/{pid}/chats").json() == []


def test_ask_stream_web_search_sends_tools_and_sanitizes_citations(openai_env):
    client, state, _, _ = openai_env
    assert client.put("/api/llm/model", json={"model": "chatgpt/gpt-6.3-astra"}).status_code == 200

    proj = client.post("/api/projects", json={"name": "Web Search Test"}).json()
    pid = proj["id"]
    pdf = _make_pdf("Intro page", "Team cohesion improves remote creativity.")
    assert client.post(f"/api/projects/{pid}/upload", files=[("files", ("team.pdf", pdf, "application/pdf"))]).is_success
    assert worker.wait_idle()

    # 1. Local-only Ask omits built-in tools
    state.replies = ["Team cohesion improves remote creativity [1]."]
    with client.stream(
        "POST",
        f"/api/projects/{pid}/ask/stream",
        json={"question": "team cohesion", "mode": "papers", "web_search": False},
    ) as resp:
        assert resp.status_code == 200
        _parse_sse(resp.read().decode("utf-8"))
    assert "tools" not in state.generate_calls[-1]

    # 2. Web search + local source sends tools=[{"type": "web_search"}] and filters unsafe URLs
    state.next_web_annotations = [
        {"type": "url_citation", "url": "https://example.org/paper", "title": "External Paper"},
        {"type": "url_citation", "url": "javascript:alert(1)", "title": "XSS"},
    ]
    state.replies = ["Team cohesion is supported locally [1] and externally."]
    with client.stream(
        "POST",
        f"/api/projects/{pid}/ask/stream",
        json={"question": "team cohesion", "mode": "papers", "web_search": True},
    ) as resp:
        assert resp.status_code == 200
        events = _parse_sse(resp.read().decode("utf-8"))

    assert state.generate_calls[-1]["tools"] == [{"type": "web_search"}]
    assert any(p.get("stage") == "web_search" for ev, p in events if ev == "status")
    done_ev, done_payload = events[-1]
    assert done_ev == "done"
    web_cits = [c for c in done_payload["citations"] if c["type"] == "web"]
    local_cits = [c for c in done_payload["citations"] if c["type"] == "paper" and c.get("used")]
    assert len(local_cits) == 1
    assert [c["url"] for c in web_cits] == ["https://example.org/paper"]
    assert web_cits[0]["title"] == "External Paper"
    assert all("javascript:" not in c.get("url", "") for c in done_payload["citations"])

    chats = client.get(f"/api/projects/{pid}/chats").json()
    assert len(chats) == 2
    assert any(c.get("url") == "https://example.org/paper" for c in chats[1]["citations"])

    # 3. Web search with zero local papers still runs and attaches web citations
    state.next_web_annotations = [
        {"type": "url_citation", "url": "https://example.org/overview", "title": "Remote Teams Overview"},
    ]
    state.replies = ["Recent surveys discuss remote team coordination."]
    with client.stream(
        "POST",
        f"/api/projects/{pid}/ask/stream",
        json={"question": "latest remote team research", "mode": "papers", "paper_ids": [], "web_search": True},
    ) as resp:
        assert resp.status_code == 200
        web_only_events = _parse_sse(resp.read().decode("utf-8"))

    assert state.generate_calls[-1]["tools"] == [{"type": "web_search"}]
    done_ev2, done_payload2 = web_only_events[-1]
    assert done_ev2 == "done"
    assert [c["url"] for c in done_payload2["citations"] if c["type"] == "web"] == ["https://example.org/overview"]
