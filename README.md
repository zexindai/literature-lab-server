# Literature Lab

English | [简体中文](README.zh-CN.md)

A self-hosted, server-ready academic literature manager and Markdown Wiki adapted from [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab) (MIT License, pinned commit `5bb5220`).

This repository retains the FastAPI backend, SQLite (FTS5), PyMuPDF page-aware PDF parser, and local project Markdown Wiki, while hardening the server boundary and decoupling text generation and semantic embeddings into isolated external services.

> **Repository scope**: Neither the external `chatgpt-oauth` service nor the `gcp-llm-bridge` gateway is bundled in this repository—this repository contains the application itself and its client-side adapters (`app/subscription.py`, `app/embeddings.py`, `compose.oauth.yaml`). Without external services attached, local library management and SQLite keyword search still work completely offline.

Detailed architecture boundaries, API contracts, and security rules are documented in [ARCHITECTURE.md](ARCHITECTURE.md).

## Current Status & Highlights

P0 (local foundation, Docker & Nginx auth isolation) and P1 (external subscription adapter & per-request token usage tracking) have passed verification. P2 (hybrid/assisted retrieval, page-cited Q&A, segmented single-paper analysis) and P3 (SQLite-checkpointed resumable batch Wiki generation) are implemented and verified with synthetic PDFs and a mock OAuth socket; real-subscription review with public papers remains pending (see [TASKS.md](TASKS.md) and [ACCEPTANCE.md](ACCEPTANCE.md)).

- **Local-first library & metadata**: Project CRUD (soft-delete to `trash`), PDF deduplication, local metadata inspection with optional Crossref lookup (`auto_ingest=false`, `allow_llm_metadata_extract=false`—missing DOIs never silently send paper text to an LLM).
- **Page-grounded search**: SQLite FTS5 + CJK/phrase substring fallback with per-paper filtering, exact PDF page links, and manual reindexing.
- **Offline-safe defaults**: Opening projects, browsing papers, reindexing, loading `GET /api/projects/{id}/suggestions`, and offline structure checks (`use_llm=false`) never trigger inference when `chatgpt-oauth` is offline.
- **External subscription adapter (P1)**: Connects over `/run/chatgpt-oauth/app.sock` to an independent `chatgpt-oauth` container with visible model selection & persistence, a single in-flight request lock, SSE streaming with midstream `result_unknown` protection, `manage_usage` pause with explicit user resume, per-request token usage persistence (`GET /api/subscription/usage`), and a **Subscription & model…** status/probe dialog.
- **Server hardening & proxy boundary**: Container runs with a read-only root filesystem, non-root `10002:10002`, dropped Linux capabilities, and loopback-only binding (`127.0.0.1:8765`), fronted by an HTTPS + bcrypt Basic Auth Nginx template that strips `Authorization` before forwarding.

## Why Gemini Embeddings?

Literature Lab intentionally separates **semantic vector indexing** from **ChatGPT subscription text generation** and uses Gemini embeddings (`google/gemini-embedding-2` by default via an OpenAI-compatible gateway such as `gcp-llm-bridge`) for four practical reasons:

1. **ChatGPT subscription limitation**: OpenAI's subscription token-sharing preview exposes text generation (`POST /v1/generate`) and does not provide an embeddings endpoint or managed File Search.
2. **Lightweight self-hosted servers**: Offloading embeddings avoids running a heavyweight local Ollama or GPU inference stack just to build semantic search, while local SQLite FTS5 keyword search remains available with zero external dependencies.
3. **Cross-lingual retrieval & quota isolation**: `google/gemini-embedding-2` handles cross-lingual academic queries (e.g., Chinese questions retrieving English paper passages), supports task-specific document/query formatting and configurable dimensions (e.g., `3072` or `1536`), keeps upstream Google API keys isolated inside the gateway, and runs independently of ChatGPT's usage window—uploading PDFs and building vector indexes continue to work even when ChatGPT generation is usage-paused.
4. **Cost fit with Google AI Pro**: A Google AI Pro subscription includes a monthly **$10 / €8 credit** usable in Google AI Studio, which pairs cleanly with a ChatGPT subscription and easily covers embedding costs for a personal academic library.

## Search & Analysis Modes

| UI Control | Scope & Retrieval Path | External Requests |
|---|---|---|
| `Papers → Search pages` | Current project's extracted PDF pages via local SQLite FTS5 & substring index | None (100% local) |
| `Papers → Hybrid search` | Combines local keyword hits with Gemini semantic vectors (requires semantic index) | Sends query to embedding gateway; no ChatGPT quota |
| `Papers → Search with ChatGPT` | Expands query in Chinese/English, fetches local candidates, and ranks up to 16 excerpts | Up to 2 ChatGPT requests (also embeds query via Google if semantic index is enabled) |
| `Ask → Hybrid search (sends question to Google)` | Adds Gemini semantic retrieval over selected papers before generating the cited answer | Embedding gateway + 1 ChatGPT request |
| `Ask → Expand PDF search with ChatGPT (+1 request)` | Uses ChatGPT to expand keywords across selected PDFs before cited Q&A (notes require opting into `Include notes marked as sources`; Wiki mode uses project Wiki pages) | +1 ChatGPT request on top of the Q&A turn |

Semantic indexing and ChatGPT-assisted search are optional. Retrieval-augmented answers still depend on matched local excerpts and link directly back to PDF page numbers for human verification.

Wiki builds are triggered manually from **Build wiki for pending** or single-paper details (with toggles for related links and overview updates). Long papers are segmented to respect payload limits, pause cleanly on rate/usage limits, reuse validated checkpoints on resume, and require explicit per-paper confirmation to retry an interrupted `result_unknown` step.

## Quick Start

### 1. Docker Compose (Recommended)

Run locally (library, PDF parsing, keyword search, and optional Gemini embeddings via `.env`):

```sh
cp .env.example .env   # optional: configure bridge settings for Gemini hybrid search
docker compose up -d --build
```

Attach an already-authorized external `chatgpt-oauth` service (mounted read-only on `app_socket`):

```sh
export OAUTH_PROJECT=chatgpt-oauth
docker compose -f compose.yaml -f compose.oauth.yaml up -d --build
```

Then open the app behind your HTTPS reverse proxy and select your model under **Subscription & model…**.

### 2. HTTPS Reverse Proxy (Nginx + Basic Auth)

The container listens only on `127.0.0.1:8765`. Always place it behind HTTPS with authentication covering both `/` and `/api/*`. See [deploy/README.md](deploy/README.md), the hardened template [deploy/nginx.conf.example](deploy/nginx.conf.example), and the stdlib bcrypt generator [scripts/generate_htpasswd.py](scripts/generate_htpasswd.py).

### 3. Local Development & Tests

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest -v
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
```

- Live embedding gateway smoke test (uses `.env`): `.venv/bin/python -m scripts.verify_embeddings`
- Live subscription adapter streaming probe: `.venv/bin/python scripts/verify_p1_live.py --base-url http://127.0.0.1:8765`
- Optional local podcast TTS dependencies live in `requirements-podcast.txt` (excluded from the core Docker image by default).

## Documentation & License

- [README.zh-CN.md](README.zh-CN.md) — Simplified Chinese README
- [ARCHITECTURE.md](ARCHITECTURE.md) — Architecture boundaries, data privacy rules, and acceptance criteria *(Simplified Chinese)*
- [TASKS.md](TASKS.md) — P0–P3 implementation checklist *(Simplified Chinese)*
- [ACCEPTANCE.md](ACCEPTANCE.md) — Test & verification records *(Simplified Chinese)*
- [deploy/README.md](deploy/README.md) — Docker, Nginx HTTPS Basic Auth, `chatgpt-oauth`, and `gcp-llm-bridge` setup *(Simplified Chinese)*
- [LICENSE](LICENSE) — MIT License (Copyright 2026 Dries Faems)
