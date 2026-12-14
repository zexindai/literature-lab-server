# Literature Lab 架构与接口设计

[English](ARCHITECTURE.md) | 简体中文

**定位**　个人自托管学术文献管理与 Markdown Wiki 服务

以 [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab) 为基础，保留 FastAPI、SQLite、PDF 解析、页码检索、Markdown Wiki 与可选本地 Ollama 模式。上传和整理文献默认在本地完成。需要远程文本生成或语义向量时，Literature Lab 提供与厂商解耦的**标准 OpenAI HTTP API** 客户端（`/v1/models`、`/v1/responses` 与 `/v1/chat/completions` 回退，以及可选 `/v1/embeddings`），强制显式配置 `OPENAI_BASE_URL`（不内置默认域名与 OAuth 登录）：按协议可指向任意标准 OpenAI API 端点，实际联调验证环境为自托管 **`llm-bridge`** 网关（接入 OpenAI/ChatGPT 订阅时也必须通过 `llm-bridge` 中转）。

## 1. 系统边界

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

- **浏览器**只访问 Literature Lab 应用本身，不直接接触上游 API 密钥。应用不内置多用户账号体系，也不在前端做密码校验；进程仅绑定宿主机回环地址 `127.0.0.1:8765`，对外统一由宿主机 HTTPS 反向代理完成认证（例如 Nginx `auth_basic` + bcrypt 密码文件），并剥离透传的 `Authorization` 请求头；禁止未认证直接暴露后端端口。
- **Literature Lab**负责 PDF 解析、本地检索、上下文组装、引用校验、Wiki 检查点持久化与成果保存；上游模型服务端不挂载文献库。
- **标准 OpenAI 文本客户端（`app/openai_client.py`）**：API 密钥（`OPENAI_API_KEY`）仅留在宿主机 `.env` 或容器环境变量中，绝不返回给前端或写入 `/api/status`；默认使用 `httpx.Client(trust_env=False, follow_redirects=False)` 禁止代理与重定向泄露凭据。未配置有效地址或密钥（回环测试地址除外）时，所有读写浏览、导入与关键词检索均可离线运行。
- **独立向量通道（`app/embeddings.py`，可选）**：归一化后的向量存储在应用本地 SQLite `passage_vectors` 表中；可通过 `OPENAI_EMBEDDING_*` 单独指定向量端点的 URL、密钥与模型，完全独立于文本生成通道的限流或暂停状态；未配置或端点不可达时自动降级回纯本地 SQLite 关键词检索。

## 2. 外部接口协议

### 2.1 标准 OpenAI 文本生成（`app/openai_client.py`）

| 外部接口 | 本项目的使用方式 |
|---|---|
| `GET /v1/models` | 拉取模型清单并自动过滤 `embedding` 模型，展示供选模；也支持人工填写任意合规模型 ID |
| `POST /v1/responses` | **主链路**：提交 `model`、`instructions`、`input`、`store: false`、`stream: true`；接收标准 SSE `response.output_text.delta` 与 `response.completed` |
| `POST /v1/chat/completions` | **兼容回退**：仅当 `/v1/responses` 在建流前返回 `404`/`405`/`501` 或 `400 unsupported_protocol` 时自动单次回退；请求 `stream: true` 与 `stream_options.include_usage`（若首包被拒 `400`/`422` 则单次回退关闭 `stream_options`） |

- **SSE 流控与断流保护**：仅在收到终态确认事件（Responses 的 `response.completed` 或 Chat Completions 的 `[DONE]` / 非空 `finish_reason`）后才认定输出完整并落库。若流前错误或流中返回 `subscription_sharing_usage_limit_exceeded` / `action=manage_usage`，应用会在本地锁存暂停状态，待用户在 **OpenAI model & status…**（`POST /api/llm/resume`）确认后才放行新请求。若收到部分增量后无终态断流或发生网络错误，严格标记为 `result_unknown`（`partial_received=true`），绝不覆写既有 Wiki，也不自动重放。
- **结构化输出校验**：结构化分析请求在系统指令中给出紧凑 JSON Schema 约束，不强制要求所有代理都支持 `response_format: json_schema`；收到完整文本后由应用端按防重复键的 `parse_json` 与 `Draft202012Validator` 严格校验，单次尝试失败即停止，不静默重试消耗额度。
- **Token 用量统计**：同时兼容 Responses API（`input_tokens` / `output_tokens` / `total_tokens` / `input_tokens_details.cached_tokens` / `output_tokens_details.reasoning_tokens`）与 Chat Completions（`prompt_tokens` / `completion_tokens` / `prompt_tokens_details` / `completion_tokens_details`），统一归一化并持久化至 `subscription_usage` 表及 `chats.usage`，通过 `GET /api/llm/usage` 和 `GET /api/status` 返回汇总。

### 2.2 远程语义向量与混合检索（`app/embeddings.py`，可选）

- 向量索引由独立后台队列 `vector_q` 执行，每批 `8` 段调用 `POST /v1/embeddings`（支持 `google/gemini-embedding-2`、`google/gemini-embedding-001` 等模型及维度配置，并兼容标准 `text-embedding-3-small` / `text-embedding-3-large`），每完成一批即独立提交写入 `passage_vectors`；中断后启动恢复时标记为 `paused`，可通过 `POST /api/projects/{id}/vectors` 增量续传缺失段落。
- 检索入口职责清晰分离：
  - `GET /api/projects/{id}/search`：纯本地 SQLite FTS5 + 中文/短语子串检索。
  - `POST /api/projects/{id}/search/hybrid`：使用倒数排序融合（RRF）合并本地关键词命中与远程向量近邻结果。
  - `POST /api/projects/{id}/search/assisted`：可选结合语义检索与 AI 扩词（最多 6 个中英文检索词），再交由模型从最多 16 条本地候选中重排并校验返回最多 12 条原文；若无候选则跳过重排调用。
  - `POST /api/projects/{id}/ask`：同时提供 `semantic` 与 `assisted` 开关，仅沿用相同来源模式、论文与笔记范围下最近两轮对话历史；笔记需同时标记为来源且勾选 `include_notes`。

## 3. 上游模块改造

| 上游模块 | 改造说明 |
|---|---|
| [app/llm.py](https://github.com/DriesFaems/literature_lab/blob/main/app/llm.py)（新增 `app/openai_client.py`、`app/errors.py`） | 保留 `chat`、`chat_json`、`chat_page` 统一调用界面；将原外部生成重构为标准 OpenAI API 客户端与脱敏错误/审计事件，并与检索状态隔离 |
| [app/metadata.py](https://github.com/DriesFaems/literature_lab/blob/main/app/metadata.py) | 保留 PDF 属性及可选 Crossref 查询；DOI 匹配失败时默认转人工确认，不自动发送论文前两页 |
| [app/retrieval.py](https://github.com/DriesFaems/literature_lab/blob/main/app/retrieval.py)（新增 `app/embeddings.py`） | 保留本地 FTS5 与中文/短语回退检索；新增可选远程 `/v1/embeddings` 索引与 RRF 混合检索，未配置或故障时自动降级。问答强制校验返回引用编号并按来源范围隔离历史 |
| [app/worker.py](https://github.com/DriesFaems/literature_lab/blob/main/app/worker.py) 与 [app/wiki.py](https://github.com/DriesFaems/literature_lab/blob/main/app/wiki.py)（新增 `app/steps.py`） | 初始配置设为 `auto_ingest=false`，新增独立向量队列 `vector_q`；用户手动发起 Wiki 分析，长文分段提交并按论文与步骤哈希复用检查点；概念与综述更新设为可选批处理 |
| [app/static/app.js](https://github.com/DriesFaems/literature_lab/blob/main/app/static/app.js) | 自动推荐问题改为点击触发；展示 OpenAI 端点状态、混合检索开关、token 用量摘要、暂停原因及恢复指引 |

### 用户流程

1. **整理文献**　上传 PDF 后完成本地解析和分页索引；启用语义向量时由独立队列分批调用 `/v1/embeddings` 入库（不受生成通道限流影响）。启用 Crossref 时仅发送 DOI 或标题。打开项目、浏览文献和关键词重索引均不触发外部推理。
2. **发起分析**　用户明确选中论文或范围后触发问答或 Wiki 生成，界面提示实际发送数据与提供方。长文按上限分段处理并记录页码覆盖范围。
3. **确认成果**　应用校验 JSON Schema 与引用编号后才允许写入 Wiki 或对话记录，引用按钮可直接定位原文 PDF 页码供人工复核。
4. **中断后恢复**　SQLite 在 `wiki_steps` 中记录步骤、输入摘要与结果；因限流或限额暂停的任务在确认恢复后自动跳过已完成且输入未变的步骤。标记为 `result_unknown` 的任务须由单篇详情显式确认后才重试。

## 4. 任务调度、用量和隐私

通过 `PriorityGate` 协调并发调度：同一时刻最多执行一个分析/问答任务轮次，交互式问答（`/ask`、`/search/assisted`）优先于尚未开始的批处理 Wiki 步骤；遇到上游明确拒载（`busy`）时释放调度权并做有界退避重试（最多 3 次），仍繁忙则暂停队列等待手动恢复。

| 上游反馈 | 应用行为 |
|---|---|
| `401` / `403` 认证或权限错误 | 记录脱敏状态并提示检查 `OPENAI_API_KEY` 与网关权限，绝不透传上游响应体或密钥 |
| `busy`（HTTP `409`） | 流前退避重试有上限，超过上限则暂停队列 |
| `manage_usage` / 订阅限额 | 本地锁存暂停标记并暂停批处理队列，提示检查账户额度并在界面确认恢复 |
| `429` 限流 / `5xx` 不可用 | 暂停当前批处理队列并保留已完成步骤检查点，待恢复后继续 |
| `result_unknown` 或无终态断流 | 不覆盖既有页面，不自动重放，标记为需人工确认后决定是否重试 |

**日志与隐私**　仅在 stderr 审计日志与数据库用量表中记录请求 ID、任务类型、模型、耗时、脱敏上游请求 ID、状态、错误码和整型 token 计数，绝不记录提示词、论文正文、回答文本、URL 凭据或 API 密钥，且已移除原应用对失败原文的诊断文件输出。启用远程 OpenAI 生成或向量接口时，所选论文段落、标题或问题会发送至配置端点；涉密或受限材料请保留在纯本地关键词模式处理。

## 5. 部署与恢复

| 资源 | Literature Lab 容器 | 外部模型/向量服务（如 `llm-bridge`） |
|---|---|---|
| 宿主机端口 | 仅绑定 `127.0.0.1:8765`（经 HTTPS 反代认证访问） | 由部署方隔离在内网或仅出站访问 |
| 凭证与密钥 | 仅通过私有 `.env` 注入环境变量，不落盘进镜像/版本库 | 上游厂商密钥仅保存在网关侧 |
| 运行时安全 | 只读根文件系统、`10002:10002` 非 root、`cap_drop: [ALL]` | 独立容器或远程托管 |
| 文献数据卷 | `literature_data` 读写挂载于 `/var/lib/literature-lab` | 不挂载任何文献数据 |

容器不挂载 Docker 控制套接字。升级前建议停止发起新任务，等待在途任务结束后导出备份 `literature_data` 卷数据；若外部服务故障或停用，本地 PDF 浏览、按页关键词检索与导出功能仍保持完全可用。

**反代层认证要点**　仅通过 HTTPS 对外开放；在 Nginx `server` 级配置 `auth_basic`（bcrypt 密码文件 `0640`）统一保护 `/` 与全部 `/api/*` 路由，并配置限流与 `proxy_set_header Authorization "";` 防止反代凭据透传后端；设置足够大的 `client_max_body_size`（如 `100m`）以支持 PDF 上传，并对 `/api/` 关闭代理缓冲（`proxy_buffering off;`、`gzip off;`）。
