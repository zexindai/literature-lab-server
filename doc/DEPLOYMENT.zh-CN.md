# 部署与配置指南

[English](DEPLOYMENT.md) | 简体中文

Literature Lab 容器仅监听宿主机回环地址 `127.0.0.1:8765`，不直接对外开放端口。对外访问需经宿主机 HTTPS 反向代理统一完成认证。

## 1. 准备环境变量并启动容器

1. 复制环境模板，按需填写标准 OpenAI API 端点配置（接入 OpenAI/ChatGPT 订阅请指向 `llm-bridge`）：

```sh
cp .env.example .env
```

2. 构建并以后台方式启动容器（只读根文件系统、非 root `10002:10002`、丢弃全部内核 capabilities）：

```sh
docker compose up -d --build
docker compose ps
```

> `compose.yaml` 默认在本地构建 `literature-lab:local`；如需直接拉取预构建多架构镜像（`linux/amd64`、`linux/arm64`），可使用 `ghcr.io/zexindai/literature-lab-server:latest`。

3. 检查本地健康状态与端口绑定（确认仅绑定 `127.0.0.1:8765`）：

```sh
curl -fsS http://127.0.0.1:8765/healthz
curl -fsS http://127.0.0.1:8765/api/status
```

## 2. 创建 bcrypt 密码文件与 HTTPS 反代（Nginx）

1. 若宿主机安装了 `apache2-utils`，可使用 `htpasswd -B` 生成认证文件；未安装时也可使用仓库自带的交互式脚本 [generate_htpasswd.py](../scripts/generate_htpasswd.py) 生成 bcrypt（`$2b$`）密码文件（密码不经过命令行参数或终端回显），并限制仅反代进程用户组可读（`0640`）：

```sh
# 方式 A：标准路径 /etc/nginx/literature-lab.htpasswd
sudo python3 scripts/generate_htpasswd.py --output /etc/nginx/literature-lab.htpasswd
sudo chown root:www-data /etc/nginx/literature-lab.htpasswd
sudo chmod 0640 /etc/nginx/literature-lab.htpasswd

# 方式 B：项目目录内 deploy/auth/literature-lab.htpasswd（已由 .gitignore 排除）
sudo python3 scripts/generate_htpasswd.py
sudo chown <your-user>:www-data deploy/auth
sudo chmod 0750 deploy/auth
sudo chown root:www-data deploy/auth/literature-lab.htpasswd
sudo chmod 0640 deploy/auth/literature-lab.htpasswd
```

（若使用 `apache2-utils`，可执行 `sudo htpasswd -B -c /etc/nginx/literature-lab.htpasswd <username>`。）

2. 复制模板 [deploy/nginx.conf.example](../deploy/nginx.conf.example) 为 `/etc/nginx/conf.d/literature-lab.conf`，并将其中的域名、TLS 证书与密钥路径、`auth_basic_user_file` 替换为实际环境值：

```sh
sudo cp deploy/nginx.conf.example /etc/nginx/conf.d/literature-lab.conf
sudo chmod 0644 /etc/nginx/conf.d/literature-lab.conf
```

   站点配置要点：
   - 仅通过 HTTPS 提供访问（若宿主机 `/etc/nginx/nginx.conf` 已全局配置 80→443 跳转，可省略示例中的 80 端口 `server` 块）
   - 在 `server` 级启用 `auth_basic` 覆盖 `/` 与全部 `/api/*`，并配置 `limit_req` 限流（`429`）
   - 设置 `proxy_set_header Authorization "";`，防止反代凭据透传给后端
   - 为 `/api/` 设置 `proxy_buffering off;`、`proxy_request_buffering off;`、`gzip off;` 并调大 `client_max_body_size`（`100m`）
   - **严禁**通过此反代暴露未经认证的后端管理端口或私有 `.env` 配置

3. 检查语法并重载 Nginx：

```sh
sudo nginx -t && sudo systemctl reload nginx
```

## 3. 数据备份与恢复

全部文献 PDF、SQLite 数据库（`library.db`）和 Markdown Wiki 存储在命名卷 `literature_data`（容器内 `/var/lib/literature-lab`）。常规备份前建议先暂停或保持容器静默后导出该卷数据。

## 4. 接入标准 OpenAI API / `llm-bridge` 网关

将 `OPENAI_BASE_URL` 设为任意 OpenAI 兼容接口（如通过 `llm-bridge` 接入 ChatGPT 订阅）。语义检索可使用任意 OpenAI 兼容的向量接口。

| 环境变量 | 说明 |
|---|---|
| `LITERATURE_LAB_LLM_PROVIDER` | 默认 `openai` |
| `OPENAI_BASE_URL` | 必填：显式指定标准 OpenAI API 基础地址（无默认值；例如 `http://<llm-bridge-host>:4000/v1`） |
| `OPENAI_API_KEY` | 客户端 Bearer 密钥（仅保存在私有 `.env`，勿写入镜像或版本库） |
| `OPENAI_MODEL` | 默认模型 ID（可选；也可以在界面 **Model & status…** 中选择并持久化） |
| `LITERATURE_LAB_REASONING_EFFORT` | 默认思考等级（`low`、`medium`、`high`）；留空则使用接口默认值。也可以在 **Model & status…** 中选择 |
| `LITERATURE_LAB_AUTO_RESUME_MINUTES` | 因额度或限流暂停的 Wiki 任务在多少分钟后自动恢复（最少 5）；留空则在 **Model & status…** 中手动恢复 |
| `OPENAI_EMBEDDING_BASE_URL` | 向量接口地址（默认沿用 `OPENAI_BASE_URL`） |
| `OPENAI_EMBEDDING_API_KEY` | 向量接口密钥（默认沿用 `OPENAI_API_KEY`；接口不需要时留空） |
| `OPENAI_EMBEDDING_MODEL` | 向量模型名称；留空则不启用语义检索 |
| `OPENAI_EMBEDDING_DIMENSIONS` | 模型的输出维度。`text-embedding-3-*` 和 Google Gemini/Vertex 向量模型可不填，也可设更小的值 |

> 启用远程 `/v1/embeddings` 时，请保持 Ollama 专用变量 `LITERATURE_LAB_EMBED_MODEL` 为空。若使用明文 HTTP 网关地址，仅限可信局域网或本机回环。

部署完成后，可执行以下脚本做端到端合成测试：

```sh
# 验证 /v1/models、模型选择、/v1/responses（或 /v1/chat/completions）流式生成及 token 用量落库
.venv/bin/python scripts/verify_openai.py --base-url http://127.0.0.1:8765

# 验证 /v1/embeddings 写入与跨语言混合检索（读取 .env）
.venv/bin/python -m scripts.verify_embeddings
```

## 5. 本地 Ollama 模式

在 `.env`（或环境变量）中设置后重启。优先级：环境变量 → `.env` → `config.json` → 默认值。

### 5.1 配置项

| 变量 | 默认值 | 说明 |
|---|---|---|
| `LITERATURE_LAB_LLM_PROVIDER` | `openai` | `openai` 或 `ollama` |
| `LITERATURE_LAB_OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama 地址；Docker 中用 `http://host.docker.internal:11434` |
| `LITERATURE_LAB_OLLAMA_MODEL` | `gemma4:26b` | 生成模型（需先 `ollama pull <模型名>`） |
| `LITERATURE_LAB_NUM_CTX` | `32768` | 每次请求的上下文长度（token） |
| `LITERATURE_LAB_THINK` | `false` | 推理模型是否开启思考 |
| `LITERATURE_LAB_EMBED_MODEL` | *（空）* | 本地向量模型，用于语义检索，如 `bge-m3`；留空则只用关键词检索 |
| `LITERATURE_LAB_AUTO_PULL_EMBED_MODEL` | `false` | 启动时自动拉取向量模型 |

### 5.2 Docker Compose

1. 让宿主机上的 Ollama 接受容器连接：`sudo systemctl edit ollama`，加入下面几行后执行 `sudo systemctl restart ollama`。Ollama 没有认证，请用防火墙把 `11434` 端口限制为仅本机和 Docker 网桥可访问。

   ```ini
   [Service]
   Environment="OLLAMA_HOST=0.0.0.0"
   ```

   如果 Ollama 是同一 Compose 网络中的容器，改用服务名，例如 `http://ollama:11434`。

2. 在 `.env` 中设置：

   ```sh
   LITERATURE_LAB_LLM_PROVIDER=ollama
   LITERATURE_LAB_OLLAMA_URL=http://host.docker.internal:11434
   LITERATURE_LAB_OLLAMA_MODEL=gemma4:26b
   ```

3. `docker compose up -d`

4. 检查连通性：

   ```sh
   docker compose exec literature-lab python -c "import urllib.request; print(urllib.request.urlopen('http://host.docker.internal:11434/api/tags', timeout=3).status)"
   ```

### 5.3 不使用 Docker

在 `.env` 中写入同样的配置，地址改为 `LITERATURE_LAB_OLLAMA_URL=http://127.0.0.1:11434`，然后重启应用。

### 5.4 验证

`curl -s http://127.0.0.1:8765/api/status` 应显示 `"provider": "ollama"` 和 `"generation_ready": true`。

切回时把 `LITERATURE_LAB_LLM_PROVIDER` 改为 `openai` 并重启。

### 5.5 说明

- 应用内的模型选择、token 用量和 **Web** 搜索仅在 `openai` 模式下可用。Ollama 模型通过 `LITERATURE_LAB_OLLAMA_MODEL` 更换。
- 请使用 `LITERATURE_LAB_LLM_PROVIDER=ollama`，不要把 `OPENAI_BASE_URL` 指向 Ollama 的 `/v1` 接口；只有前者会应用 `LITERATURE_LAB_NUM_CTX` 和 `LITERATURE_LAB_THINK`。
- `LITERATURE_LAB_EMBED_MODEL` 与 `OPENAI_EMBEDDING_*` 二选一。更换 `LITERATURE_LAB_EMBED_MODEL` 后，下次启动时会重建段落向量。
