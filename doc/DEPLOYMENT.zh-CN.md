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

将 `OPENAI_BASE_URL` 配置为任意标准 OpenAI API 端点即可；接入 OpenAI/ChatGPT 订阅（以及可选 Gemini 向量）时，指向独立部署的 **`llm-bridge`** 网关：

| 环境变量 | 说明 |
|---|---|
| `LITERATURE_LAB_LLM_PROVIDER` | 默认 `openai` |
| `OPENAI_BASE_URL` | 必填：显式指定标准 OpenAI API 基础地址（无默认值；例如 `http://<llm-bridge-host>:4000/v1`） |
| `OPENAI_API_KEY` | 客户端 Bearer 密钥（仅保存在私有 `.env`，勿写入镜像或版本库） |
| `OPENAI_MODEL` | 默认模型 ID（可选；也可以在界面 **OpenAI model & status…** 中选择并持久化） |
| `OPENAI_EMBEDDING_BASE_URL` | 可选：向量接口专用基础地址（省略时回退复用 `OPENAI_BASE_URL`） |
| `OPENAI_EMBEDDING_API_KEY` | 可选：向量接口专用密钥（省略时回退复用 `OPENAI_API_KEY`） |
| `OPENAI_EMBEDDING_MODEL` | 可选：支持 `google/gemini-embedding-2`、`google/gemini-embedding-001`、`text-embedding-3-small`、`text-embedding-3-large` 等 |
| `OPENAI_EMBEDDING_DIMENSIONS` | 可选：嵌入维度（如 `google/gemini-embedding-2` 默认 `3072`，可设 `1536`） |

> 启用远程 `/v1/embeddings` 时，请保持 Ollama 专用变量 `LITERATURE_LAB_EMBED_MODEL` 为空。若使用明文 HTTP 网关地址，仅限可信局域网或本机回环。

部署完成后，可执行以下脚本做端到端合成测试：

```sh
# 验证 /v1/models、模型选择、/v1/responses（或 /v1/chat/completions）流式生成及 token 用量落库
.venv/bin/python scripts/verify_openai.py --base-url http://127.0.0.1:8765

# 验证 /v1/embeddings 写入与跨语言混合检索（读取 .env）
.venv/bin/python -m scripts.verify_embeddings
```

## 5. 可选本地 Ollama 模式

如需完全离线并在本地通过 Ollama 运行生成（或向量）模型，可在 `.env` 或环境中设置：

```sh
LITERATURE_LAB_LLM_PROVIDER=ollama
LITERATURE_LAB_OLLAMA_URL=http://127.0.0.1:11434
LITERATURE_LAB_OLLAMA_MODEL=gemma4:26b
```
