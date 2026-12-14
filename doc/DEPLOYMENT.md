# Deployment & Configuration Guide

English | [简体中文](DEPLOYMENT.zh-CN.md)

The Literature Lab container binds strictly to host loopback `127.0.0.1:8765` and never exposes public ports directly. External access must go through an authenticated HTTPS reverse proxy on the host.

## 1. Environment Setup & Docker Compose

1. Copy `.env.example` to `.env` and configure your Standard OpenAI API endpoint (such as `llm-bridge` when connecting an OpenAI/ChatGPT subscription) as needed:

```sh
cp .env.example .env
```

2. Build and start the hardened container (read-only root filesystem, non-root `10002:10002`, all Linux capabilities dropped):

```sh
docker compose up -d --build
docker compose ps
```

> `compose.yaml` builds `literature-lab:local` locally by default. Alternatively, prebuilt multi-arch images (`linux/amd64`, `linux/arm64`) are published to `ghcr.io/zexindai/literature-lab-server:latest`.

3. Verify local health and loopback-only binding (`127.0.0.1:8765`):

```sh
curl -fsS http://127.0.0.1:8765/healthz
curl -fsS http://127.0.0.1:8765/api/status
```

## 2. bcrypt Password File & HTTPS Reverse Proxy (Nginx)

1. Generate a bcrypt (`$2b$`) htpasswd file using `htpasswd -B` (`apache2-utils`) or the bundled stdlib script [generate_htpasswd.py](../scripts/generate_htpasswd.py) (prompts securely without passing passwords in CLI arguments) and restrict permissions to `0640` readable only by the Nginx worker group:

```sh
# Option A: standard /etc/nginx/literature-lab.htpasswd
sudo python3 scripts/generate_htpasswd.py --output /etc/nginx/literature-lab.htpasswd
sudo chown root:www-data /etc/nginx/literature-lab.htpasswd
sudo chmod 0640 /etc/nginx/literature-lab.htpasswd

# Option B: repo-local deploy/auth/literature-lab.htpasswd (excluded by .gitignore)
sudo python3 scripts/generate_htpasswd.py
sudo chown <your-user>:www-data deploy/auth
sudo chmod 0750 deploy/auth
sudo chown root:www-data deploy/auth/literature-lab.htpasswd
sudo chmod 0640 deploy/auth/literature-lab.htpasswd
```

(With `apache2-utils`, you can also run `sudo htpasswd -B -c /etc/nginx/literature-lab.htpasswd <username>`.)

2. Copy [deploy/nginx.conf.example](../deploy/nginx.conf.example) to `/etc/nginx/conf.d/literature-lab.conf` and replace the server domain, TLS certificate/key paths, and `auth_basic_user_file`:

```sh
sudo cp deploy/nginx.conf.example /etc/nginx/conf.d/literature-lab.conf
sudo chmod 0644 /etc/nginx/conf.d/literature-lab.conf
```

   Key reverse-proxy rules:
   - Serve over HTTPS only (omit the port-80 server block if `/etc/nginx/nginx.conf` already redirects port 80 globally)
   - Apply server-level `auth_basic` across both `/` and `/api/*` with `limit_req` (`429`)
   - Clear proxy auth headers with `proxy_set_header Authorization "";`
   - Set `proxy_buffering off;`, `proxy_request_buffering off;`, `gzip off;` on `/api/`, and `client_max_body_size 100m;`
   - **Never** expose unauthenticated loopback ports or private `.env` files

3. Validate and reload Nginx:

```sh
sudo nginx -t && sudo systemctl reload nginx
```

## 3. Data Backup & Restore

All uploaded PDFs, the SQLite database (`library.db`), and generated Markdown Wiki files reside in the named Docker volume `literature_data` (mounted at `/var/lib/literature-lab` inside the container). Pause new background jobs before exporting backups from this volume.

## 4. Standard OpenAI API / `llm-bridge` Setup

Configure `OPENAI_BASE_URL` to any Standard OpenAI API endpoint—or point it at a self-hosted **`llm-bridge`** gateway to connect an OpenAI/ChatGPT subscription (and optional Gemini embeddings):

| Environment Variable | Description |
|---|---|
| `LITERATURE_LAB_LLM_PROVIDER` | Defaults to `openai` |
| `OPENAI_BASE_URL` | Required explicit Standard OpenAI API base URL (no default; e.g. `http://<llm-bridge-host>:4000/v1`) |
| `OPENAI_API_KEY` | Bearer key stored solely in private `.env` (never committed or baked into images) |
| `OPENAI_MODEL` | Optional default model ID (can also be picked or entered in **OpenAI model & status…**) |
| `OPENAI_EMBEDDING_BASE_URL` | Optional dedicated base URL for embeddings (defaults to `OPENAI_BASE_URL` if unset) |
| `OPENAI_EMBEDDING_API_KEY` | Optional dedicated bearer key for embeddings (defaults to `OPENAI_API_KEY` if unset) |
| `OPENAI_EMBEDDING_MODEL` | Optional model such as `google/gemini-embedding-2`, `google/gemini-embedding-001`, `text-embedding-3-small`, or `text-embedding-3-large` |
| `OPENAI_EMBEDDING_DIMENSIONS` | Optional vector dimensions (e.g. `3072` or `1536` for `google/gemini-embedding-2`) |

> Keep the legacy Ollama-only variable `LITERATURE_LAB_EMBED_MODEL` empty when using `/v1/embeddings`. If using plaintext HTTP for a gateway URL, restrict it to loopback or a trusted private LAN.

Verify end-to-end connectivity against a running instance with synthetic text:

```sh
# Verify /v1/models, model persistence, /v1/responses (or /v1/chat/completions) streaming, and token usage
.venv/bin/python scripts/verify_openai.py --base-url http://127.0.0.1:8765

# Verify /v1/embeddings ingestion and cross-lingual hybrid search (reads .env)
.venv/bin/python -m scripts.verify_embeddings
```

## 5. Optional Local Ollama Mode

To run generation and embeddings completely locally via Ollama, set in `.env`:

```sh
LITERATURE_LAB_LLM_PROVIDER=ollama
LITERATURE_LAB_OLLAMA_URL=http://127.0.0.1:11434
LITERATURE_LAB_OLLAMA_MODEL=gemma4:26b
```
