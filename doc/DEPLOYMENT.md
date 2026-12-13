# 部署与反代认证指南

Literature Lab 容器仅监听宿主机回环地址 `127.0.0.1:8765`，不直接对外开放端口。对外访问需经宿主机 HTTPS 反向代理统一完成认证。

## 1. Docker Compose 本地启动

构建并以后台方式启动容器（只读根文件系统、非 root `10002:10002`、丢弃全部内核 capabilities）：

```sh
docker compose build
docker compose up -d
docker compose ps
```

检查本地健康状态与端口绑定（确认仅绑定 `127.0.0.1:8765`）：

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
   - **严禁**通过此反代暴露 `chatgpt-oauth` 套接字或授权入口

3. 检查语法并重载 Nginx：

```sh
sudo nginx -t && sudo systemctl reload nginx
```

## 3. 数据备份与恢复

全部文献 PDF、SQLite 数据库（`library.db`）和 Markdown Wiki 存储在命名卷 `literature_data`（容器内 `/var/lib/literature-lab`）。常规备份前建议先暂停或保持容器静默后导出该卷数据。

## 4. 接入外部 chatgpt-oauth 服务

当外部 `chatgpt-oauth` 服务完成授权并运行后，通过覆盖文件只读挂载其业务套接字卷 `${OAUTH_PROJECT}_app_socket`：

```sh
docker compose build
OAUTH_PROJECT=<chatgpt-oauth的COMPOSE_PROJECT_NAME> \
  docker compose -f compose.yaml -f compose.oauth.yaml up -d
```

严禁挂载 `chatgpt-oauth` 的 `credentials`、`admin_socket` 或 `/var/run/docker.sock`。

接入后可在界面左下角点击 **Subscription & model…**，或执行单次合成文本流式探针确认适配器端到端贯通：

```sh
.venv/bin/python scripts/verify_p1_live.py --base-url http://127.0.0.1:8765
```

## 5. gcp-llm-bridge 向量接口

**密钥来源**　使用 `gcp-llm-bridge` 为 Literature Lab 分配的客户端 API Key。Bridge 服务端通过 `BRIDGE_API_KEY` 或 `BRIDGE_API_KEY_<编号>` 管理客户端密钥和模型权限。Google 上游密钥只保留在 Bridge 服务端，ChatGPT 订阅授权由 `chatgpt-oauth` 单独管理。

| 配置项 | 说明 |
|---|---|
| Base URL | `http://<bridge-host>:4000/v1` |
| API Key | `<gcp-llm-bridge 为 Literature Lab 分配的客户端密钥>` |
| 请求头 | `Authorization: Bearer <API Key>` |
| 接口 | `GET /v1/models`、`POST /v1/embeddings`（OpenAI 兼容） |
| 支持模型 | `google/gemini-embedding-2`（默认 3072 维，支持 `dimensions: 1536`）与 `google/gemini-embedding-001` |

实际密钥仅保存在服务端私有 `.env` 中，勿写入示例、前端或版本库。若网关地址使用明文 HTTP，仅限可信局域网或本机回环；向量化时输入文本会经 Bridge 转发给上游服务。

**接入状态**　Literature Lab 已通过 `GCP_LLM_BRIDGE_*` 环境变量（见 [compose.yaml](../compose.yaml) 与 [.env.example](../.env.example)）支持接入 `gcp-llm-bridge`。`LITERATURE_LAB_EMBED_MODEL` 仅用于 Ollama，启用 Bridge 时请保持为空。配置好 `.env` 后，可在本地虚拟环境执行 `.venv/bin/python -m scripts.verify_embeddings` 验证真实网关连通性。
