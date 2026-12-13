# Literature Lab

[English](README.md) | 简体中文

基于 [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab)（MIT 协议，固定基线提交 `5bb5220`）改造的自托管服务器版学术文献管理与 Markdown Wiki 应用，保留 FastAPI、SQLite（FTS5）、PyMuPDF 按页解析与本地项目 Wiki，并将服务端安全边界加固，同时将文本生成与语义向量能力解耦至外部独立服务。

> **仓库范围说明**：本仓库不包含独立的 `chatgpt-oauth` 服务端或 `gcp-llm-bridge` 网关本身，仅包含 Literature Lab 主应用及客户端适配器（`app/subscription.py`、`app/embeddings.py`、`compose.oauth.yaml`）。不接入外部服务时，本地文献库管理与 SQLite 关键词检索仍可完全离线运行。

详细系统边界、接口契约与安全约束见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 当前进度与核心特性

P0（本地基础、Docker 与 Nginx 认证隔离）与 P1（外部订阅适配器与每次请求 token 用量统计）已完成验收。P2（混合/辅助检索、页码引文问答、长文分段分析）与 P3（SQLite 检查点可恢复批处理 Wiki）已实现并通过合成 PDF 与模拟 OAuth 套接字测试；真实订阅下的公开论文复核仍待完成（见 [TASKS.md](TASKS.md) 与 [ACCEPTANCE.md](ACCEPTANCE.md)）。

- **本地文献库管理**：项目创建/编辑/删除（移至 `trash`）、PDF 上传去重、元数据本地读取与可选 Crossref 查询（`auto_ingest=false`、`allow_llm_metadata_extract=false`，DOI 缺失时不会静默发送论文前两页给 LLM）。
- **按页解析与本地检索**：SQLite FTS5 + 中文/短语子串检索回退，支持按论文范围过滤、精确页码定位与手动重索引。
- **离线默认安全**：打开项目、查看文献、重建索引、`GET /api/projects/{id}/suggestions` 与离线结构检查（`use_llm=false`）在 `chatgpt-oauth` 未启动时均不触发任何订阅推理。
- **订阅适配器（P1）**：通过 `/run/chatgpt-oauth/app.sock` 对接独立 `chatgpt-oauth` 服务，支持账号模型目录拉取与持久化校验、单在途请求锁、SSE 流式文本与断流 `result_unknown` 保护、`manage_usage` 暂停与用户确认恢复、每次请求 token 用量统计与 `GET /api/subscription/usage` 汇总，以及前端 **Subscription & model…** 状态/探针面板。
- **容器与反代隔离**：Docker 容器以只读根文件系统、非 root 用户 `10002:10002` 与丢弃全部 capabilities 运行，仅绑定 `127.0.0.1:8765`，通过 Nginx HTTPS + bcrypt Basic Auth 反代对外提供服务并剥离 `Authorization` 请求头。

## 为什么向量模型选择 Gemini？

Literature Lab 将**语义向量索引**与 **ChatGPT 订阅文本生成**刻意解耦，默认通过 OpenAI 兼容网关（如 `gcp-llm-bridge`）使用 Gemini 向量模型（`google/gemini-embedding-2`），主要有四个原因：

1. **ChatGPT 订阅接口限制**：OpenAI 的订阅共享预览通路只提供文本生成接口（`POST /v1/generate`），不提供 Embeddings 接口或托管 File Search。
2. **适配轻量自托管服务器**：避免为了建语义索引而在宿主机常驻重型本地 Ollama 或 GPU 向量模型；不启用向量网关时，仍保留零外部依赖的 SQLite FTS5 本地关键词检索。
3. **跨语言检索效果与额度隔离**：`google/gemini-embedding-2` 适合跨语言学术检索（例如用中文问题检索英文论文段落），支持文档/检索任务前缀格式与维度配置（如 `3072` 或 `1536` 维），将 Google API Key 隔离在网关服务端，并且完全独立于 ChatGPT 订阅额度窗口——即使 ChatGPT 处于限额暂停状态，论文上传与向量化入库依然正常运行。
4. **Google AI Pro 成本契合**：Google AI Pro 每月包含 **$10 / €8 赠金**，正好可用于 Google AI Studio，作为 ChatGPT 订阅之外的向量检索补充非常划算，个人学术文献库场景基本可覆盖日常向量化需求。

## 选择检索与分析方式

| 英文界面 | 处理范围 | 外部请求与用量 |
|---|---|---|
| `Papers → Search pages` | 当前项目的 PDF 原文和页码，使用本地 SQLite FTS5 与子串索引 | 无（100% 本地） |
| `Papers → Hybrid search` | 结合本地关键词命中与 Gemini 语义向量排序（需已建立语义索引） | 仅发送查询至向量网关，不消耗 ChatGPT 额度 |
| `Papers → Search with ChatGPT` | 将查询发给 OpenAI 扩展中英文检索词，找候选并交给模型排序（最多 16 段原文） | 最多 2 次 ChatGPT 生成（若已启用语义索引也会用 Gemini 嵌入查询） |
| `Ask → Hybrid search (sends question to Google)` | 先用 Gemini 向量做跨语言/语义召回，再交给模型生成带引用回答 | 向量网关 + 1 次 ChatGPT 生成 |
| `Ask → Expand PDF search with ChatGPT (+1 request)` | 先对所选 PDF 扩展检索词再做引文问答（勾选 `Include notes marked as sources` 才会带入笔记；Wiki 模式使用整个项目 Wiki） | 在原有问答上增加 1 次 ChatGPT 生成 |

增强检索与语义向量均为可选功能。即便启用增强检索，回答依然受限于命中片段，前端引用按钮可直达 PDF 对应页码以便人工核对。

通过 **Build wiki for pending** 或单篇论文详情手动发起 Wiki 分析（可分别开关关联页和综述更新）。长文会按荷载上限分段提交，遇到限流/限额自动暂停并在确认恢复后复用已校验检查点；响应中断导致 `result_unknown` 时需在单篇详情中显式确认重试。

## 快速开始

### 1. Docker Compose（推荐）

仅使用本地文献库与关键词检索（可选复制 `.env.example` 为 `.env` 配置 Gemini 向量网关）：

```sh
cp .env.example .env   # 可选：填写 gcp-llm-bridge 配置以开启混合语义检索
docker compose up -d --build
```

挂载已授权运行的独立 `chatgpt-oauth` 服务套接字（只读挂载 `app_socket`）：

```sh
export OAUTH_PROJECT=chatgpt-oauth
docker compose -f compose.yaml -f compose.oauth.yaml up -d --build
```

随后通过 HTTPS 反代打开界面，进入 **Subscription & model…** 选择并保存模型。

### 2. HTTPS 反向代理（Nginx + Basic Auth）

容器仅绑定 `127.0.0.1:8765`，生产访问请配置覆盖 `/` 与 `/api/*` 的 HTTPS 反代认证。详见 [deploy/README.md](deploy/README.md)、通用脱敏模板 [deploy/nginx.conf.example](deploy/nginx.conf.example) 与 bcrypt 密码生成脚本 [scripts/generate_htpasswd.py](scripts/generate_htpasswd.py)。

### 3. 本地开发与测试

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest -v
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
```

- 向量网关连通性冒烟测试（读取 `.env`）：`.venv/bin/python -m scripts.verify_embeddings`
- 订阅适配器在线流式探针：`.venv/bin/python scripts/verify_p1_live.py --base-url http://127.0.0.1:8765`
- 可选本地播客 TTS 依赖位于 `requirements-podcast.txt`（默认不包含在核心 Docker 镜像中，按需安装）。

## 文档导航与许可

- [README.md](README.md) — English README
- [ARCHITECTURE.md](ARCHITECTURE.md) — 架构设计、隐私约束与阶段验收标准
- [TASKS.md](TASKS.md) — P0–P3 开发任务清单
- [ACCEPTANCE.md](ACCEPTANCE.md) — 验收项与实测记录
- [deploy/README.md](deploy/README.md) — Docker 部署、Nginx HTTPS 反代、`chatgpt-oauth` 与 `gcp-llm-bridge` 向量接口配置
- [LICENSE](LICENSE) — MIT 协议（Copyright 2026 Dries Faems）
