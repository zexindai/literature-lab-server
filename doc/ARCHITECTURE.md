# Literature Lab Architecture & API Design

English | [简体中文](ARCHITECTURE.zh-CN.md)

**Scope**　Self-hosted academic literature manager and Markdown Wiki server

Built on [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab), preserving FastAPI, SQLite, PyMuPDF PDF parsing, page-grounded search, local Markdown Wiki storage, and optional local Ollama support. Uploading and organizing papers run locally by default. For remote generation or semantic indexing, Literature Lab implements a vendor-neutral **Standard OpenAI HTTP API** client (`/v1/models`, `/v1/responses` with `/v1/chat/completions` fallback, and optional `/v1/embeddings`) requiring an explicit `OPENAI_BASE_URL` (no built-in default host or OAuth flow): any Standard OpenAI API endpoint can be configured in principle, while the verified deployment path uses a self-hosted **`llm-bridge`** gateway (required when connecting an OpenAI/ChatGPT subscription).

## 1. System Boundaries

```mermaid
flowchart LR
    B["Browser"] -->|"HTTPS"| N["HTTPS Proxy & Basic Auth"]
    N -->|"127.0.0.1:8765"| L["Literature Lab · FastAPI"]
    L --> P["PDF Parsing & Metadata"]
    P -->|"Optional DOI or Title"| C["Crossref"]
    P --> D["Local PDFs & SQLite"]
    D -->|"Optional Batch Queue"| V["Vector Worker · app/embeddings.py"]
    V <-->|"HTTP/HTTPS /v1/embeddings"| E["Standard OpenAI Embeddings Endpoint"]
    D --> R["Page Search · SQLite FTS5 + Optional RRF Hybrid"]
    R <-->|"Optional Semantic Recall"| V
    R <-->|"User-triggered Expand / Rank"| A
    R --> J["Q&A & Wiki Tasks"]
    L -->|"User-initiated"| J
    J <-->|"Checkpoints, Citations & Usage"| D
    J -->|"Atomic Write After Validation"| W["Markdown Wiki"]
    J <--> A["OpenAI Client · app/openai_client.py"]
    A <-->|"HTTP/HTTPS /v1/responses or /chat/completions"| G["Standard OpenAI API Endpoint (e.g., llm-bridge)"]
```

- **Browser** accesses only the Literature Lab web UI and never handles upstream API credentials. The app does not implement multi-user accounts or frontend password checks; it binds strictly to `127.0.0.1:8765` and relies on a host HTTPS reverse proxy (e.g., Nginx `auth_basic` with bcrypt passwords) to protect `/` and all `/api/*` routes while stripping the forwarded `Authorization` header. Never expose the backend port directly without authentication.
- **Literature Lab** owns PDF extraction, local retrieval, prompt construction, citation validation, Wiki step checkpoints, and file writes. Upstream model servers never mount the PDF library.
- **Standard OpenAI Client (`app/openai_client.py`)**: Upstream API keys (`OPENAI_API_KEY`) stay server-side in host `.env` or container environment variables and are never sent to the browser or exposed in `/api/status`. Requests use `httpx.Client(trust_env=False, follow_redirects=False)` so proxy variables or HTTP redirects cannot leak bearer tokens. Without a configured external endpoint or key (except loopback test URLs), browsing, PDF uploads, metadata editing, and keyword search operate offline.
- **Independent Embedding Channel (`app/embeddings.py`, Optional)**: Normalized vectors are persisted locally in SQLite's `passage_vectors` table. `OPENAI_EMBEDDING_*` can point to a dedicated embedding gateway and key completely independent of text-generation rate limits or usage pauses. When unconfigured or unreachable, search automatically falls back to local SQLite keyword matching.

## 2. External API Contracts

### 2.1 Standard OpenAI Text Generation (`app/openai_client.py`)

| Upstream Endpoint | Usage in Literature Lab |
|---|---|
| `GET /v1/models` | Fetches visible models, filters out `embedding` entries for the UI picker, and supports custom model IDs |
| `POST /v1/responses` | **Primary path**: sends `model`, `instructions`, `input`, `store: false`, and `stream: true`; consumes standard SSE `response.output_text.delta` and `response.completed` |
| `POST /v1/chat/completions` | **Automatic fallback**: triggered once before streaming only if `/v1/responses` returns `404`/`405`/`501` or `400 unsupported_protocol`; streams with `stream_options.include_usage` (falling back cleanly once without `stream_options` on HTTP `400`/`422`) |

- **SSE stream integrity & safety**: Output is committed only after explicit stream completion (`response.completed` in Responses API, or `[DONE]` / non-null `finish_reason` in Chat Completions). If upstream returns `subscription_sharing_usage_limit_exceeded` or `action=manage_usage` either pre-stream or mid-stream, the app latches a local usage pause until the user confirms **Resume** (`POST /api/llm/resume`). If a connection drops after partial text without terminal confirmation, the step is recorded as `result_unknown` (`partial_received=true`) without overwriting existing Wiki files or auto-replaying.
- **Structured JSON validation**: Structured Wiki and search-ranking calls inject compact JSON Schema rules into `instructions` instead of forcing `response_format: json_schema` (maximizing gateway compatibility). Completed responses are strictly checked by duplicate-key-rejecting `parse_json` and `Draft202012Validator` in a single attempt so invalid outputs never silently burn extra quota.
- **Token usage normalization**: Normalizes both Responses API fields (`input_tokens`, `output_tokens`, `total_tokens`, `input_tokens_details.cached_tokens`, `output_tokens_details.reasoning_tokens`) and Chat Completions fields (`prompt_tokens`, `completion_tokens`, `prompt_tokens_details`, `completion_tokens_details`), persisting counts into `subscription_usage` and `chats.usage` (served via `GET /api/llm/usage` and `GET /api/status`).

### 2.2 Remote Semantic Embeddings & Hybrid Search (`app/embeddings.py`, Optional)

- Background indexing runs in `vector_q` in batches of `8` passages against `POST /v1/embeddings` (supporting `google/gemini-embedding-2`, `google/gemini-embedding-001`, `text-embedding-3-small`, `text-embedding-3-large`, and configurable dimensions). Completed batches commit independently to `passage_vectors`; interrupted jobs mark papers as `paused` on startup and can be resumed via `POST /api/projects/{id}/vectors`.
- Search modes stay clearly separated:
  - `GET /api/projects/{id}/search`: 100% local SQLite FTS5 + CJK/phrase substring search.
  - `POST /api/projects/{id}/search/hybrid`: combines local keyword hits and remote semantic neighbors using Reciprocal Rank Fusion (RRF).
  - `POST /api/projects/{id}/search/assisted`: optionally uses semantic recall alongside up to 6 bilingual AI-expanded terms, then asks the model to rank up to 16 local candidates and returns up to 12 verified local excerpts (skips ranking if there are no candidates).
  - `POST /api/projects/{id}/ask`: accepts independent `semantic` and `assisted` flags, isolates the 2-turn conversation window to matching source mode/papers/notes scope, and includes notes only when marked as sources with `include_notes=true`.

## 3. Upstream Module Adaptations

| Upstream Module | Adaptation |
|---|---|
| [app/llm.py](https://github.com/DriesFaems/literature_lab/blob/main/app/llm.py) (with `app/openai_client.py`, `app/errors.py`) | Keeps `chat`, `chat_json`, and `chat_page` contracts; routes remote generation to the Standard OpenAI client with sanitized error mapping and audit logging, cleanly separated from retrieval health |
| [app/metadata.py](https://github.com/DriesFaems/literature_lab/blob/main/app/metadata.py) | Preserves local PDF metadata inspection and optional Crossref lookup; missing DOIs wait for manual review instead of auto-sending leading PDF pages to an LLM |
| [app/retrieval.py](https://github.com/DriesFaems/literature_lab/blob/main/app/retrieval.py) (with `app/embeddings.py`) | Keeps SQLite FTS5 and substring fallback; adds optional remote `/v1/embeddings` indexing and RRF fusion; validates Q&A citation bounds and isolates chat history by selected scope |
| [app/worker.py](https://github.com/DriesFaems/literature_lab/blob/main/app/worker.py) & [app/wiki.py](https://github.com/DriesFaems/literature_lab/blob/main/app/wiki.py) (with `app/steps.py`) | Defaults to `auto_ingest=false` and adds `vector_q`; Wiki builds are user-initiated, segment long PDFs, checkpoint per-step SHA-256 input digests, and make concept/overview updates optional |
| [app/static/app.js](https://github.com/DriesFaems/literature_lab/blob/main/app/static/app.js) | Converts suggestion pills to click-triggered; shows OpenAI endpoint status, hybrid toggles, per-request token usage, pause notices, and resume controls |

### User Workflow

1. **Organize papers**: Upload PDFs for local page extraction and SQLite indexing; when semantic indexing is enabled, `vector_q` embeds passages independently via `/v1/embeddings`. Crossref sends only DOIs or titles. Opening projects, browsing papers, and keyword reindexing emit zero generation requests.
2. **Initiate analysis**: Users explicitly select papers or Wiki scope before running Q&A or Wiki generation, with clear UI notices showing what data is sent. Long documents are segmented and tracked with page coverage metadata.
3. **Verify outputs**: JSON schemas and citation numbers are validated before saving, and citation pills jump directly to the referenced PDF pages for human review. Extracted PDF text is always treated as untrusted input.
4. **Recover after interruption**: SQLite `wiki_steps` preserves validated step outputs so resumed jobs skip unchanged completed steps; `result_unknown` items require explicit per-paper confirmation before retrying.

## 4. Scheduling, Usage, and Privacy

`PriorityGate` serializes model turns so interactive user questions (`/ask`, `/search/assisted`) preempt queued background Wiki steps between turns. Pre-generation `busy` rejections (`409`) back off up to 3 bounded retries before pausing the queue.

| Upstream Feedback | Application Behavior |
|---|---|
| `401` / `403` auth or permission error | Records sanitized status advising `OPENAI_API_KEY` review without leaking upstream response text |
| `busy` (`409`) | Releases the gate for bounded retries, then pauses remaining queue items |
| `manage_usage` / usage limit | Latches local pause and pauses queued jobs until the user explicitly confirms Resume |
| `429` rate limit / `5xx` unavailable | Pauses queued Wiki jobs while retaining completed step checkpoints |
| `result_unknown` or dropped stream | Leaves existing Wiki files untouched and disables automatic retry |

**Logging & Privacy**　Stderr audit logs and usage tables store only request IDs, task types, models, latencies, sanitized upstream request IDs, status/error codes, and integer token counts—never prompts, paper text, responses, URL credentials, or bearer keys. Raw failure diagnostic text files from upstream are disabled. External generation or embedding requests transmit selected excerpts, titles, or queries to the configured endpoints; keep restricted documents in local keyword-only mode.

## 5. Deployment & Recovery

| Resource | Literature Lab Container | External Model / Embedding Service (e.g., `llm-bridge`) |
|---|---|---|
| Host port | Loopback only `127.0.0.1:8765` behind authenticated HTTPS proxy | Isolated internally or outbound-only |
| Credentials | Injected via private host `.env`; never baked into images or git | Upstream keys kept strictly on the gateway |
| Runtime hardening | Read-only rootfs, non-root `10002:10002`, `cap_drop: [ALL]` | Separate container or hosted API |
| Literature volume | `literature_data` mounted rw at `/var/lib/literature-lab` | Zero access to paper storage |

No Docker control sockets are mounted. Before upgrades, avoid starting new Wiki jobs, let in-flight requests settle, and back up the `literature_data` volume. Even if external endpoints go offline or pause, local library browsing, keyword search, and exports keep running.

**Reverse Proxy Requirements**　Expose only over HTTPS; protect both `/` and `/api/*` at the Nginx `server` block using `auth_basic` with bcrypt passwords (`0640`), rate limiting (`limit_req`), and `proxy_set_header Authorization "";` so proxy credentials never reach the backend. Set `client_max_body_size 100m` for PDF uploads and disable buffering (`proxy_buffering off;`, `gzip off;`) on `/api/` streaming routes.
