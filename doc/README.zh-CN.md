# Literature Lab

[English](../README.md) | 简体中文

基于 [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab)（MIT 协议，固定基线提交 `5bb5220`）改造的自托管服务器版学术文献管理与 Markdown Wiki 应用，保留 FastAPI、SQLite（FTS5）、PyMuPDF 按页解析、本地项目 Wiki 与可选本地 Ollama 模式，加固服务端安全边界，并新增**标准 OpenAI API 客户端**（`/v1/models`、`/v1/responses` 主链路与 `/v1/chat/completions` 回退，以及可选 `/v1/embeddings`）。将 `OPENAI_BASE_URL` 指向任意标准 OpenAI API 端点即可使用；接入 OpenAI/ChatGPT 订阅时，指向独立部署的 **`llm-bridge`** 网关。不配置外部接口时，PDF 管理、元数据编辑与 SQLite 按页检索可完全离线运行。

## 核心特性

- **标准 OpenAI 接口客户端**：通过标准 HTTP(S) 调用 `GET /v1/models`、`POST /v1/responses`（遇到仅支持 Chat Completions 的端点会在流前自动回退到 `POST /v1/chat/completions`，并支持在 Ask 中通过默认关闭的 `Web` 开关启用 `/v1/responses` 内置 `web_search` 工具），统一记录 token 用量；也保留本地 Ollama 模式（`LITERATURE_LAB_LLM_PROVIDER=ollama`）。
- **本地文献库管理**：项目创建/编辑/删除（移至 `trash`）、PDF 上传去重、元数据本地读取与可选 Crossref 查询（`auto_ingest=false`、`allow_llm_metadata_extract=false`，DOI 缺失时不会静默发送论文前两页给 LLM）。
- **按页解析与本地检索**：SQLite FTS5 + 中文/短语子串检索回退，支持按论文范围过滤、精确页码定位与手动重索引。
- **离线默认安全**：未配置外部接口时，打开项目、查看文献、重建索引、`GET /api/projects/{id}/suggestions` 与离线结构检查（`use_llm=false`）均不发起外部请求。
- **可恢复 Wiki 与引文问答**：Schema 校验的 Markdown Wiki 生成、长文分段、页码引用校验、Ask 实时 SSE 流式回答（`POST /api/projects/{id}/ask/stream`）及经 `http`/`https` 校验的网络引用来源链接、SQLite 步骤检查点（限流或中断后可恢复并复用已完成步骤），以及可选概念页与综述批处理。
- **模型状态、用量审计与断流保护**：界面 **OpenAI model & status…** 面板支持拉取 `/v1/models`（自动过滤向量模型）或手动填写模型 ID、发起流式测试（`POST /api/llm/test-stream`）、限额/限流暂停与确认恢复（`POST /api/llm/resume`）、每次请求 token 用量持久化（`GET /api/llm/usage`），以及断流 `result_unknown` 防重放保护。
- **现代化编排 Web UI**：暖色浅/深主题、桌面与移动端平滑折叠侧边栏、统一 Ask 输入栏、自定义确认弹窗，以及可拖拽调节的右侧分屏预览面板，支持直接定位浏览引用的 PDF 页码和 Wiki 页面。
- **容器与反代隔离**：Docker 容器以只读根文件系统、非 root 用户 `10002:10002` 与丢弃全部 capabilities 运行，仅绑定 `127.0.0.1:8765`，通过 Nginx HTTPS + bcrypt Basic Auth 反代对外提供服务并剥离 `Authorization` 请求头。

## 系统架构

```mermaid
flowchart LR
    B["浏览器"] -->|"HTTPS"| N["HTTPS 反代与认证"]
    N -->|"127.0.0.1:8765"| L["Literature Lab · FastAPI"]
    L --> P["PDF 解析与元数据"]
    P -->|"可选 DOI 或标题"| C["Crossref"]
    P --> D["本地 PDF 与 SQLite"]
    D -->|"可选批处理"| V["向量队列 · app/embeddings.py"]
    V <-->|"HTTP/HTTPS /v1/embeddings"| E["标准 OpenAI 向量端点"]
    D --> R["按页检索 · SQLite FTS5 + 可选 RRF 混合"]
    R <-->|"可选语义召回"| V
    R <-->|"用户启用扩词或排序"| A
    R --> J["问答与 Wiki 任务"]
    L -->|"用户主动发起"| J
    J <-->|"检查点、引用与用量"| D
    J -->|"校验通过后写入"| W["Markdown Wiki"]
    J <--> A["OpenAI 客户端 · app/openai_client.py"]
    A <-->|"HTTP/HTTPS /v1/responses 或 /chat/completions"| G["标准 OpenAI 接口端点（如 llm-bridge）"]
```

### 相对上游的改造

| 上游模块 | 改造说明 |
|---|---|
| [app/llm.py](https://github.com/DriesFaems/literature_lab/blob/main/app/llm.py)（新增 `app/openai_client.py`、`app/errors.py`） | 保留 `chat`、`chat_json`、`chat_page` 统一调用界面；新增 SSE 流式输出（`chat_stream`）及可选 `/v1/responses` `web_search` 工具调用与网页引用提取；将远程生成接入标准 OpenAI API 客户端与脱敏错误/审计事件，并与检索状态隔离 |
| [app/metadata.py](https://github.com/DriesFaems/literature_lab/blob/main/app/metadata.py) | 保留 PDF 属性及可选 Crossref 查询；DOI 匹配失败时默认转人工确认，不自动发送论文前两页 |
| [app/retrieval.py](https://github.com/DriesFaems/literature_lab/blob/main/app/retrieval.py)（新增 `app/embeddings.py`） | 保留本地 FTS5 与中文/短语回退检索；新增可选远程 `/v1/embeddings` 索引与 RRF 混合检索，未配置或故障时自动降级。问答强制校验返回引用编号并按来源范围隔离历史 |
| [app/worker.py](https://github.com/DriesFaems/literature_lab/blob/main/app/worker.py) 与 [app/wiki.py](https://github.com/DriesFaems/literature_lab/blob/main/app/wiki.py)（新增 `app/steps.py`） | 初始配置设为 `auto_ingest=false`，新增独立向量队列 `vector_q`；用户手动发起 Wiki 分析，长文分段提交并按论文与步骤哈希复用检查点；概念与综述更新设为可选批处理 |
| [app/static/app.js](https://github.com/DriesFaems/literature_lab/blob/main/app/static/app.js)（含 `index.html`、`style.css`） | 暖色浅/深编排界面重设计：支持响应式抽屉侧边栏、集成实时 SSE 流式输出与默认关闭 `Web` 开关的统一 Ask 输入栏、可调大小 PDF/Wiki 分屏预览面板、自定义确认弹窗、点击触发推荐问题，以及 OpenAI 状态、用量、暂停与恢复控制 |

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
| `Ask → Hybrid` | 先用语义向量（`/v1/embeddings`）对所选文献做跨语言/语义召回，再生成带引用回答 | `/v1/embeddings` + 1 次生成请求 |
| `Ask → AI expand (+1)` | 先对所选 PDF 扩展检索词再做引文问答（开启 `Notes` 开关才会带入笔记；Wiki 模式使用整个项目 Wiki） | 在原有问答上增加 1 次生成请求 |
| `Ask → Web` | 为问答开启 `/v1/responses` 内置 `web_search` 工具，可结合已选本地文献交叉回答，未选论文时也可直接联网问答 | 1 次带联网工具的 `/v1/responses` 请求（默认关闭） |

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

GitHub Actions 也会自动构建并推送多架构镜像（`linux/amd64`、`linux/arm64`）至 `ghcr.io/zexindai/literature-lab-server:latest`。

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

- [DEPLOYMENT.zh-CN.md](DEPLOYMENT.zh-CN.md)（[English](DEPLOYMENT.md)）— Docker 部署、Nginx HTTPS 反代、标准 OpenAI API / `llm-bridge` 与可选 Ollama 配置
- [README.md](../README.md) — English README
- [LICENSE](../LICENSE) — MIT 协议（Copyright 2026 Dries Faems）
