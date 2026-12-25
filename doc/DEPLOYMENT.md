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

Set `OPENAI_BASE_URL` to any OpenAI-compatible API endpoint (e.g. `llm-bridge` for a ChatGPT subscription). Semantic search can use any OpenAI-compatible embedding endpoint.

| Environment Variable | Description |
|---|---|
| `LITERATURE_LAB_LLM_PROVIDER` | Defaults to `openai` |
| `OPENAI_BASE_URL` | Required explicit Standard OpenAI API base URL (no default; e.g. `http://<llm-bridge-host>:4000/v1`) |
| `OPENAI_API_KEY` | Bearer key stored solely in private `.env` (never committed or baked into images) |
| `OPENAI_MODEL` | Optional default model ID (can also be picked or entered in **Model & status…**) |
| `LITERATURE_LAB_REASONING_EFFORT` | Default reasoning effort (`low`, `medium`, `high`); empty = endpoint default. Can also be chosen in **Model & status…** |
| `LITERATURE_LAB_AUTO_RESUME_MINUTES` | Resume wiki jobs paused by a usage or rate limit after this many minutes (minimum 5); empty = resume in **Model & status…** |
| `OPENAI_EMBEDDING_BASE_URL` | Embedding endpoint (defaults to `OPENAI_BASE_URL`) |
| `OPENAI_EMBEDDING_API_KEY` | Embedding key (defaults to `OPENAI_API_KEY`; leave empty if the endpoint needs none) |
| `OPENAI_EMBEDDING_MODEL` | Embedding model name; empty = semantic search off |
| `OPENAI_EMBEDDING_DIMENSIONS` | The model's output size. Optional for `text-embedding-3-*` and Google Gemini/Vertex embedding models, where a smaller size may be set |

> Keep the local Ollama embedding variable `LITERATURE_LAB_EMBED_MODEL` (§5) empty when using `/v1/embeddings`. If using plaintext HTTP for a gateway URL, restrict it to loopback or a trusted private LAN.

Verify end-to-end connectivity against a running instance with synthetic text:

```sh
# Verify /v1/models, model persistence, /v1/responses (or /v1/chat/completions) streaming, and token usage
.venv/bin/python scripts/verify_openai.py --base-url http://127.0.0.1:8765

# Verify /v1/embeddings ingestion and cross-lingual hybrid search (reads .env)
.venv/bin/python -m scripts.verify_embeddings
```

## 5. Local Ollama Mode

Set these in `.env` (or the environment) and restart. Precedence: environment → `.env` → `config.json` → defaults.

### 5.1 Settings

| Variable | Default | Description |
|---|---|---|
| `LITERATURE_LAB_LLM_PROVIDER` | `openai` | `openai` or `ollama` |
| `LITERATURE_LAB_OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama server; in Docker use `http://host.docker.internal:11434` |
| `LITERATURE_LAB_OLLAMA_MODEL` | `gemma4:26b` | Generation model (`ollama pull <model>` first) |
| `LITERATURE_LAB_NUM_CTX` | `32768` | Context window per request (tokens) |
| `LITERATURE_LAB_THINK` | `false` | Thinking for reasoning models |
| `LITERATURE_LAB_EMBED_MODEL` | *(empty)* | Local embedding model for semantic search, e.g. `bge-m3`; empty = keyword search only |
| `LITERATURE_LAB_AUTO_PULL_EMBED_MODEL` | `false` | Pull the embedding model on startup |

### 5.2 Docker Compose

1. Let Ollama on the host accept connections from containers: `sudo systemctl edit ollama`, add the lines below, then `sudo systemctl restart ollama`. Ollama has no authentication; restrict port `11434` to the host and the Docker bridge with a firewall.

   ```ini
   [Service]
   Environment="OLLAMA_HOST=0.0.0.0"
   ```

   For an Ollama container in the same Compose network, use its service name instead, e.g. `http://ollama:11434`.

2. In `.env`:

   ```sh
   LITERATURE_LAB_LLM_PROVIDER=ollama
   LITERATURE_LAB_OLLAMA_URL=http://host.docker.internal:11434
   LITERATURE_LAB_OLLAMA_MODEL=gemma4:26b
   ```

3. `docker compose up -d`

4. Check connectivity:

   ```sh
   docker compose exec literature-lab python -c "import urllib.request; print(urllib.request.urlopen('http://host.docker.internal:11434/api/tags', timeout=3).status)"
   ```

### 5.3 Without Docker

Use the same `.env` lines with `LITERATURE_LAB_OLLAMA_URL=http://127.0.0.1:11434` and restart the app.

### 5.4 Verify

`curl -s http://127.0.0.1:8765/api/status` should show `"provider": "ollama"` and `"generation_ready": true`.

To switch back, set `LITERATURE_LAB_LLM_PROVIDER=openai` and restart.

### 5.5 Notes

- Model selection, token usage and **Web** search in the app are available in `openai` mode only. Change the Ollama model with `LITERATURE_LAB_OLLAMA_MODEL`.
- Use `LITERATURE_LAB_LLM_PROVIDER=ollama` rather than pointing `OPENAI_BASE_URL` at Ollama's `/v1` endpoint; only the former applies `LITERATURE_LAB_NUM_CTX` and `LITERATURE_LAB_THINK`.
- Configure either `LITERATURE_LAB_EMBED_MODEL` or `OPENAI_EMBEDDING_*`, not both. After changing `LITERATURE_LAB_EMBED_MODEL`, passage vectors are rebuilt on the next start.
