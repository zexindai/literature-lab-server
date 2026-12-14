# Literature Lab

English | [简体中文](doc/README.zh-CN.md)

A self-hosted, server-ready academic literature manager and Markdown Wiki adapted from [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab) (MIT License, pinned commit `5bb5220`).

This repository retains the FastAPI backend, SQLite (FTS5), PyMuPDF page-aware PDF parser, and local project Markdown Wiki, while hardening the server boundary and adding a vendor-neutral **Standard OpenAI API client** (`/v1/models`, `/v1/responses` with `/v1/chat/completions` fallback, and optional `/v1/embeddings`, alongside optional local Ollama support). `OPENAI_BASE_URL` has no built-in vendor default: any Standard OpenAI API endpoint can be configured in principle, while this repository is developed and tested against a self-hosted **`llm-bridge`** gateway (not live-tested against the official OpenAI API). Because the app includes no built-in OAuth or subscription login, connecting an **OpenAI/ChatGPT subscription** requires routing through `llm-bridge`. Without an external endpoint configured, library management and keyword search run offline.

> **Repository scope**: This repository implements only a vendor-neutral Standard OpenAI API client (plus optional local Ollama mode) and bundles no external model gateway, OpenAI subscription adapter, or inference service (such as `llm-bridge` or Ollama). Using an OpenAI/ChatGPT subscription requires deploying `llm-bridge` separately. Without an external endpoint configured, PDF management, metadata lookup/editing, and SQLite page-level keyword search continue working offline.

Detailed architecture boundaries, API behavior, and security rules are documented in [doc/ARCHITECTURE.md](doc/ARCHITECTURE.md).

## Features

- **Standard OpenAI API client**: Connects over standard HTTP(S) (`GET /v1/models`, `POST /v1/responses` with automatic pre-stream fallback to `POST /v1/chat/completions`, plus per-request token usage normalization and persistence). Optional local `ollama` mode is also supported via `LITERATURE_LAB_LLM_PROVIDER=ollama`.
- **Local-first library & metadata**: Project CRUD (soft-delete to `trash`), PDF deduplication, local metadata inspection with optional Crossref lookup (`auto_ingest=false`, `allow_llm_metadata_extract=false`—missing DOIs never silently send paper text to an LLM).
- **Page-grounded search**: SQLite FTS5 + CJK/phrase substring fallback with per-paper filtering, exact PDF page links, and manual reindexing.
- **Offline-safe defaults**: Opening projects, browsing papers, reindexing, loading `GET /api/projects/{id}/suggestions`, and offline structure checks (`use_llm=false`) never emit external model calls when unconfigured.
- **Resumable Wiki & cited Q&A**: Schema-validated Markdown Wiki generation with long-paper segmentation, page-citation verification, SQLite step checkpoints for resuming rate-limited or interrupted jobs, and optional concept/overview batch updates.
- **Model status, usage & safety**: In-app **OpenAI model & status…** dialog for listing `/v1/models` (filtering out embedding models) or entering custom model IDs, streaming synthetic probes (`POST /api/llm/test-stream`), pause/resume handling on rate/usage limits (`POST /api/llm/resume`), per-request token tracking (`GET /api/llm/usage`), and `result_unknown` protection on midstream drops.
- **Server hardening & proxy boundary**: Container runs with a read-only root filesystem, non-root `10002:10002`, dropped Linux capabilities, and loopback-only binding (`127.0.0.1:8765`), fronted by an HTTPS + bcrypt Basic Auth Nginx template that strips `Authorization` before forwarding.

## Why Gemini Embeddings?

Literature Lab decouples **semantic vector indexing** (`/v1/embeddings`) from **chat/Wiki text generation** (`/v1/responses` or `/v1/chat/completions`), and uses Gemini embeddings (`google/gemini-embedding-2` by default) with a Standard OpenAI API gateway such as `llm-bridge` (while also supporting standard `text-embedding-3-small` / `text-embedding-3-large`) for four practical reasons:

1. **Upstream capability split**: When using an OpenAI/ChatGPT subscription through `llm-bridge`, the subscription text channel exposes `/v1/responses` without providing `/v1/embeddings`. Separating the embedding config (`OPENAI_EMBEDDING_*`) lets text generation and semantic embeddings route to independent backends.
2. **Lightweight self-hosted servers**: Offloading embeddings avoids running a heavyweight local Ollama or GPU inference stack just to build semantic search, while local SQLite FTS5 keyword search remains available with zero external dependencies.
3. **Cross-lingual retrieval & rate-limit isolation**: `google/gemini-embedding-2` handles cross-lingual academic queries (e.g., Chinese questions retrieving English paper passages), supports task-specific formatting and configurable dimensions (`3072` or `1536`), keeps upstream Google API keys isolated server-side, and lets PDF vector indexing continue even if text generation hits a rate limit.
4. **Cost fit with Google AI Pro**: Google AI Pro includes a monthly **$10 / €8 credit** usable in Google AI Studio, easily covering embedding costs for a personal academic literature library.

## Search & Analysis Modes

| UI Control | Scope & Retrieval Path | External Requests |
|---|---|---|
| `Papers → Search pages` | Current project's extracted PDF pages via local SQLite FTS5 & substring index | None (100% local) |
| `Papers → Hybrid search` | Combines local keyword hits with remote semantic vectors (requires semantic index) | Queries `/v1/embeddings` only; zero generation tokens |
| `Papers → AI search & rank` | Expands query in Chinese/English, fetches local candidates, and ranks up to 16 excerpts | Up to 2 generation requests (also queries `/v1/embeddings` if enabled) |
| `Ask → Hybrid search (uses embedding endpoint)` | Adds semantic retrieval over selected papers before generating the cited answer | `/v1/embeddings` + 1 generation request |
| `Ask → Expand PDF search with AI (+1 request)` | Expands keywords across selected PDFs before cited Q&A (notes require opting into `Include notes marked as sources`; Wiki mode uses project Wiki pages) | +1 generation request on top of the Q&A turn |

Semantic indexing and AI query expansion are optional. Retrieval-augmented answers still depend on matched local excerpts and link directly back to PDF page numbers for human verification.

Wiki builds are triggered manually from **Build wiki for pending** or single-paper details (with toggles for related links and overview updates). Long papers are segmented cleanly, pause on rate/usage limits, reuse validated SQLite checkpoints on resume, and require explicit per-paper confirmation to retry an interrupted `result_unknown` step.

## Quick Start

### 1. Docker Compose

Configure your Standard OpenAI API endpoint (for example, `llm-bridge` if you are connecting an OpenAI/ChatGPT subscription) and run cleanly in a hardened container:

```sh
cp .env.example .env   # set OPENAI_BASE_URL, OPENAI_API_KEY, and optional OPENAI_EMBEDDING_*
docker compose up -d --build
```

Then open the app behind your HTTPS reverse proxy and select or enter your model under **OpenAI model & status…**.

### 2. HTTPS Reverse Proxy (Nginx + Basic Auth)

The container listens only on `127.0.0.1:8765`. Always place it behind HTTPS with authentication covering both `/` and `/api/*`. See [doc/DEPLOYMENT.md](doc/DEPLOYMENT.md), the hardened template [deploy/nginx.conf.example](deploy/nginx.conf.example), and the stdlib bcrypt generator [scripts/generate_htpasswd.py](scripts/generate_htpasswd.py).

### 3. Local Development & Tests

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest -v
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
```

- End-to-end generation probe against a running instance: `.venv/bin/python scripts/verify_openai.py --base-url http://127.0.0.1:8765`
- Live embedding gateway smoke test (reads `.env`): `.venv/bin/python -m scripts.verify_embeddings`
- Optional local podcast TTS dependencies live in `requirements-podcast.txt` (excluded from the core Docker image by default).

## Documentation & License

- [doc/ARCHITECTURE.md](doc/ARCHITECTURE.md) ([简体中文](doc/ARCHITECTURE.zh-CN.md)) — System architecture, data boundaries, and privacy/security design
- [doc/DEPLOYMENT.md](doc/DEPLOYMENT.md) ([简体中文](doc/DEPLOYMENT.zh-CN.md)) — Docker, Nginx HTTPS Basic Auth, Standard OpenAI API / `llm-bridge`, and optional Ollama setup
- [doc/README.zh-CN.md](doc/README.zh-CN.md) — Simplified Chinese README
- [LICENSE](LICENSE) — MIT License (Copyright 2026 Dries Faems)
