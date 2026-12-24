# Literature Lab

English | [简体中文](doc/README.zh-CN.md)

A self-hosted literature manager with a Markdown wiki for academic research, adapted from [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab) (MIT). It works with any OpenAI-compatible API (e.g. `llm-bridge` for a ChatGPT subscription) or a local Ollama. Without a model, PDF management, metadata and keyword search still work.

## Features

- **Library**: projects, PDF upload with duplicate detection, metadata from the PDF and Crossref, export to BibTeX, APA and CSV.
- **Search**: page-level keyword search (including Chinese) and optional semantic search; every hit links to its PDF page.
- **Ask**: streamed answers that cite PDF pages, drawing on the PDFs, the wiki, your notes or the web.
- **Wiki**: a source page per paper, concept pages and a project overview; edit, lock, rename, merge and restore pages; health check for broken links and gaps.
- **Writing desk**: notes and generated outputs (comparison table, literature review draft, research gaps, field summary, reading questions, custom).
- **Podcast episodes**: a two-host audio overview of selected papers, using local text-to-speech (optional, see Quick Start).
- **Model use on request**: models are called only when you start an action; token usage is shown in **Model & status…**.

## Search & Analysis Modes

| Action | What it does | External requests |
|---|---|---|
| `Papers → Search pages` | Keyword search over the project's PDF pages | None |
| `Papers → Hybrid search` | Keyword and semantic search combined (needs a semantic index) | Embedding API only |
| `Papers → AI search & rank` | Expands the query in Chinese/English and ranks up to 16 excerpts | Up to 2 model requests (plus the embedding API if enabled) |
| `Ask → Hybrid` | Adds semantic search over the selected papers | Embedding API + 1 model request |
| `Ask → AI expand (+1)` | Expands the search terms before answering | +1 model request |
| `Ask → Web` | Adds web search to the answer (off by default; OpenAI-compatible API only) | 1 model request with web search |

## Quick Start

### Docker Compose

```sh
cp .env.example .env   # set OPENAI_BASE_URL and OPENAI_API_KEY, or configure Ollama
docker compose up -d --build
```

Put the app behind an HTTPS reverse proxy with authentication ([doc/DEPLOYMENT.md](doc/DEPLOYMENT.md)), open it and choose a model in **Model & status…**.

Prebuilt images for `linux/amd64` and `linux/arm64`: `ghcr.io/zexindai/literature-lab-server:latest`.

### Local Development

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
```

Podcast episodes need `pip install -r requirements-podcast.txt` (not included in the Docker image).

## Documentation & License

- [doc/DEPLOYMENT.md](doc/DEPLOYMENT.md): deployment, reverse proxy, backups, model configuration and local Ollama
- [LICENSE](LICENSE): MIT License
