# Literature Lab

[English](../README.md) | 简体中文

基于 [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab)（MIT 协议，固定基线提交 `5bb5220`）改造的自托管服务器版学术文献管理与 Markdown Wiki 应用，保留 FastAPI、SQLite（FTS5）、PyMuPDF 按页解析与本地项目 Wiki，加固服务端安全边界，并在保留原项目本地 Ollama 模式的同时，提供与厂商解耦的**标准 OpenAI API 客户端**（`/v1/models`、`/v1/responses` 主链路与 `/v1/chat/completions` 回退，以及可选 `/v1/embeddings`）。`OPENAI_BASE_URL` 不内置默认厂商地址：按协议可配置任意标准 OpenAI API 端点（理论上也兼容按量付费 API Key 端点），但本仓库实际开发与联调验证环境为自托管 **`llm-bridge`** 网关（未对 OpenAI 官方 API 做实测）。本项目不包含任何账号或 OAuth 登录逻辑，如需接入 **OpenAI/ChatGPT 订阅**，必须通过外部 **`llm-bridge`** 网关中转。不配置外部接口时，也可完全离线管理文献与本地检索。

> **仓库范围说明**：本仓库仅提供与厂商解耦的标准 OpenAI API 客户端（并保留本地 Ollama 模式），不包含任何外部模型网关、OpenAI 订阅适配器或推理服务本身（如 `llm-bridge` 或 Ollama）。接入 OpenAI/ChatGPT 订阅需独立部署 `llm-bridge`。未配置外部接口时，PDF 管理、元数据查询/编辑与 SQLite 按页关键词检索依然可以完全离线运行。

详细系统边界、接口契约与安全约束见 [ARCHITECTURE.zh-CN.md](ARCHITECTURE.zh-CN.md)。

## 核心特性

- **标准 OpenAI 接口客户端**：通过标准 HTTP(S) 调用 `GET /v1/models`、`POST /v1/responses`（遇到仅支持 Chat Completions 的端点会在流前自动回退到 `POST /v1/chat/completions`），并统一记录 token 用量；也保留本地 Ollama 模式（`LITERATURE_LAB_LLM_PROVIDER=ollama`）。
- **本地文献库管理**：项目创建/编辑/删除（移至 `trash`）、PDF 上传去重、元数据本地读取与可选 Crossref 查询（`auto_ingest=false`、`allow_llm_metadata_extract=false`，DOI 缺失时不会静默发送论文前两页给 LLM）。
- **按页解析与本地检索**：SQLite FTS5 + 中文/短语子串检索回退，支持按论文范围过滤、精确页码定位与手动重索引。
- **离线默认安全**：未配置外部接口时，打开项目、查看文献、重建索引、`GET /api/projects/{id}/suggestions` 与离线结构检查（`use_llm=false`）均不发起外部请求。
- **可恢复 Wiki 与引文问答**：Schema 校验的 Markdown Wiki 生成、长文分段、页码引用校验、SQLite 步骤检查点（限流或中断后可恢复并复用已完成步骤），以及可选概念页与综述批处理。
- **模型状态、用量审计与断流保护**：界面 **OpenAI model & status…** 面板支持拉取 `/v1/models`（自动过滤向量模型）或手动填写模型 ID、发起流式测试（`POST /api/llm/test-stream`）、限额/限流暂停与确认恢复（`POST /api/llm/resume`）、每次请求 token 用量持久化（`GET /api/llm/usage`），以及断流 `result_unknown` 防重放保护。
- **容器与反代隔离**：Docker 容器以只读根文件系统、非 root 用户 `10002:10002` 与丢弃全部 capabilities 运行，仅绑定 `127.0.0.1:8765`，通过 Nginx HTTPS + bcrypt Basic Auth 反代对外提供服务并剥离 `Authorization` 请求头。

## 为什么向量模型选择 Gemini？

Literature Lab 将**语义向量索引**（`/v1/embeddings`）与 **文本生成**（`/v1/responses` / `/v1/chat/completions`）解耦，默认搭配标准 OpenAI API 网关（如 `llm-bridge`）使用 Gemini 向量模型（`google/gemini-embedding-2`，同时支持 `text-embedding-3-small` / `text-embedding-3-large`），主要有四个原因：

1. **上游能力分离**：通过 `llm-bridge` 接入 OpenAI/ChatGPT 订阅时，文本生成链路仅暴露 `/v1/responses`，不包含 `/v1/embeddings` 向量能力；独立 `OPENAI_EMBEDDING_*` 配置可以让文本生成和语义向量分别指向各自最合适的后端。
2. **适配轻量自托管服务器**：避免为了建语义索引而在宿主机常驻重型本地 Ollama 或 GPU 向量模型；不配置向量接口时，仍保留零外部依赖的 SQLite FTS5 本地关键词检索。
3. **跨语言检索效果与限流隔离**：`google/gemini-embedding-2` 擅长跨语言学术检索（例如用中文问题检索英文论文段落），支持任务前缀格式与维度配置（如 `3072` 或 `1536` 维），将 Google 密钥隔离在网关服务端，且文本生成被限流暂停时，论文上传与向量化入库依然正常运行。
4. **Google AI Pro 成本契合**：Google AI Pro 每月包含 **$10 / €8 赠金**，正好可用于 Google AI Studio，作为个人学术文献库的向量化方案成本极低。

## 选择检索与分析方式

| 英文界面 | 处理范围 | 外部请求与用量 |
|---|---|---|
| `Papers → Search pages` | 当前项目的 PDF 原文和页码，使用本地 SQLite FTS5 与子串索引 | 无（100% 本地） |
| `Papers → Hybrid search` | 结合本地关键词命中与远程语义向量排序（需已建立语义索引） | 仅调用 `/v1/embeddings`，不消耗生成模型额度 |
| `Papers → AI search & rank` | 扩展中英文检索词，找本地候选并交由模型重排（最多 16 段原文） | 最多 2 次生成请求（若启用语义索引也会调用 `/v1/embeddings`） |
| `Ask → Hybrid search (uses embedding endpoint)` | 先用语义向量做跨语言/语义召回，再交给模型生成带引用回答 | `/v1/embeddings` + 1 次生成请求 |
| `Ask → Expand PDF search with AI (+1 request)` | 先对所选 PDF 扩展检索词再做引文问答（勾选 `Include notes marked as sources` 才会带入笔记；Wiki 模式使用整个项目 Wiki） | 在原有问答上增加 1 次生成请求 |

语义向量与 AI 扩词均为可选功能。即便启用增强检索，回答依然受限于命中片段，前端引用按钮可直达 PDF 对应页码以便人工核对。

通过 **Build wiki for pending** 或单篇论文详情手动发起 Wiki 分析（可分别开关关联页和综述更新）。长文会分段提交，遇到限流/限额自动暂停并在确认恢复后复用已校验检查点；响应中断导致 `result_unknown` 时需在单篇详情中显式确认重试。

## 快速开始

### 1. Docker Compose

复制配置模板并填写你的标准 OpenAI API 端点地址与密钥（接入 OpenAI/ChatGPT 订阅时请指向 `llm-bridge`），即可启动加固容器：

```sh
cp .env.example .env   # 填写 OPENAI_BASE_URL、OPENAI_API_KEY 及可选的 OPENAI_EMBEDDING_*
docker compose up -d --build
```

随后通过 HTTPS 反代打开界面，进入 **OpenAI model & status…** 选择或输入模型 ID 并保存。

### 2. HTTPS 反向代理（Nginx + Basic Auth）

容器仅绑定 `127.0.0.1:8765`，生产访问请配置覆盖 `/` 与 `/api/*` 的 HTTPS 反代认证。详见 [DEPLOYMENT.zh-CN.md](DEPLOYMENT.zh-CN.md)、通用脱敏模板 [deploy/nginx.conf.example](../deploy/nginx.conf.example) 与 bcrypt 密码生成脚本 [scripts/generate_htpasswd.py](../scripts/generate_htpasswd.py)。

### 3. 本地开发与测试

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest -v
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
```

- 在线流式与模型选择端到端探针：`.venv/bin/python scripts/verify_openai.py --base-url http://127.0.0.1:8765`
- 向量接口连通性冒烟测试（读取 `.env`）：`.venv/bin/python -m scripts.verify_embeddings`
- 可选本地播客 TTS 依赖位于 `requirements-podcast.txt`（默认不包含在核心 Docker 镜像中，按需安装）。

## 文档导航与许可

- [ARCHITECTURE.zh-CN.md](ARCHITECTURE.zh-CN.md)（[English](ARCHITECTURE.md)）— 系统架构、数据边界与隐私安全设计
- [DEPLOYMENT.zh-CN.md](DEPLOYMENT.zh-CN.md)（[English](DEPLOYMENT.md)）— Docker 部署、Nginx HTTPS 反代、标准 OpenAI API / `llm-bridge` 与可选 Ollama 配置
- [README.md](../README.md) — English README
- [LICENSE](../LICENSE) — MIT 协议（Copyright 2026 Dries Faems）
