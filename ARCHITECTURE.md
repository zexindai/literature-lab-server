# Literature Lab 架构与订阅接入设计

**状态**　设计提案 · 2026-12-13 · 个人自托管

以 [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab) 为基础，保留 FastAPI、SQLite、PDF 解析、页码检索和 Markdown Wiki。上传和整理文献默认在本地完成。用户选定任务后，应用通过独立的 ChatGPT OAuth 服务（`chatgpt-oauth`）请求文本生成。

## 1. 系统边界

```mermaid
flowchart LR
    B["浏览器"] -->|"HTTPS"| N["HTTPS 反代与认证"]
    N -->|"127.0.0.1:8765"| L["Literature Lab · FastAPI"]
    L --> P["PDF 解析与元数据"]
    P -->|"可选 DOI 或标题"| C["Crossref"]
    P --> D["本地 PDF 与 SQLite"]
    D --> R["按页检索 · 默认 SQLite 关键词"]
    R <-->|"用户启用扩词或排序"| A
    R --> J["问答与 Wiki 任务"]
    L -->|"用户主动发起"| J
    J <-->|"检查点与引用"| D
    J -->|"校验通过后写入"| W["Markdown Wiki"]
    J <--> A["订阅适配器"]
    A <-->|"Unix 套接字"| G["独立 chatgpt-oauth 服务"]
```

- **浏览器**只访问应用界面和官方登录页。ChatGPT 授权决定能否使用订阅，Literature Lab 的访问权限在反向代理层单独控制。应用本身不内置账号系统，也不在前端做密码校验；进程仅绑定宿主机 `127.0.0.1:8765`，日常通过 HTTPS 反向代理（如 Nginx）在反代层统一完成认证（如 `auth_basic` + bcrypt 密码文件，或 `auth_request` 对接轻量自托管认证网关），统一保护全部页面与 API 路由，无需 SSH 隧道；禁止未认证直接暴露，也禁止通过应用反代暴露 `chatgpt-oauth` 套接字或授权管理入口。
- **Literature Lab**负责解析、检索、组装上下文、校验引用和保存成果。PDF、索引与任务记录归应用管理。推理进程不挂载文献库。
- **订阅适配器**负责把本项目的请求转换为通用文本请求。凭证、身份验证、刷新和撤销均由外部服务管理。本项目不读取 OAuth 令牌，也不要求浏览器粘贴令牌。授权通过独立 `chatgpt-oauth` 服务端按需启动的局域网 HTTPS 授权入口完成。

## 2. 对接外部服务

以独立 `chatgpt-oauth` 服务的 HTTP-over-Unix-Socket 接口契约为准。应用后端通过 HTTPX 连接 `/run/chatgpt-oauth/app.sock`。前端仍访问本项目的 FastAPI。

| 外部接口 | 本项目的使用方式 |
|---|---|
| `GET /healthz` | 判断服务是否在线。外部服务停机时仍允许导入、浏览、检索及导出 |
| `GET /v1/status` | 区分未连接、已登录但未授权订阅、需要重新授权和额度暂停 |
| `GET /v1/models` | 模型选择器展示账号可见模型，保存用户选定的 slug，切换账号后重新校验 |
| `POST /v1/generate` | 每次发送一个文本请求。模型任务、论文 ID、JSON Schema 和任务进度均由本应用管理 |

**订阅辅助检索**　[OpenAI 预览版限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)列出当前订阅通路不支持托管的 File Search。应用复用现有文本生成接口，无需改动 OAuth 服务，也无需本地推理模型。

- `GET /api/projects/{id}/search` 仅查本地索引。`POST /api/projects/{id}/search/assisted` 接收 `q` 和可选的 `paper_ids`。第一次请求仅提交查询，得到至多六个中英文检索词。第二次提交查询和至多 16 段编号候选。校验编号范围和唯一性后，最多返回 12 条本地原文。没有候选时跳过第二次调用。
- `POST /api/projects/{id}/ask` 的 `assisted` 默认关闭。开启后对 PDF 查询额外扩词一次，最终问答负责选择引用。仅沿用相同来源模式、论文和可用笔记范围下最近两轮连续历史。笔记需要同时标记为来源并启用 `include_notes`。Wiki 模式使用项目级索引。
- Wiki 步骤按论文、步骤名、模型、提供方、输入和 Schema 复用已校验结果。检查点保存在本地 SQLite，成功完成后清理。暂停、失败和结果未知时保留，以便显式恢复。生成全部成功且文件未被修改后逐页原子替换。多个文件之间没有跨文件事务。

**问答示例**　把来源编号映射到本地 PDF 页码，只提交必要段落。下一次请求使用新的请求 ID。

```json
{
  "request_id": "018e169c-3c7b-4a14-88e0-33e9248a7b13",
  "model": "<selected-slug>",
  "instructions": "仅依据给出的段落回答，引用对应编号。资料不足时明确说明。",
  "input": [
    {"role": "user", "content": "[1] 示例论文第 8 页：样本期为 2010 至 2019 年。\n问题：样本期是哪几年？"}
  ],
  "output": "text"
}
```

适配器将系统要求归入 `instructions`，仅将所需的对话历史与用户内容放入 `input`。不透传 Ollama 参数。首版统一使用 `output=text`，结构化分析在指令中明确字段约束，应用收到完整文本后按本地 Schema 验证。解析失败时保留原 Wiki，提示人工复核或重试。单次请求需控制在 `chatgpt-oauth` 默认负载上限内（请求体 `768 KiB`、最多 `64` 条消息、`instructions` 不超过 `32,768` 字符、总文本不超过 `200,000` 字符，超限返回 `413 payload_too_large` 须先分段；可在服务端按实例调整安全区间内的上限）。

按请求 ID 拼接 SSE `delta` 的 `text`，只在 `done` 后提交完整结果。处理 HTTP 非成功响应和流中 `error` 两类错误，并读取响应头 `X-Upstream-Request-Id` 或终态事件（`done`/`error`）/流前错误体中的脱敏 `upstream_request_id` 记入审计日志。收到部分文本后断流且无终态时，标记结果未知。

## 3. 上游模块改造

| 原有模块 | 拟议改动 |
|---|---|
| [app/llm.py](https://github.com/DriesFaems/literature_lab/blob/main/app/llm.py) | 保留 chat、chat_json、chat_page 调用方式。增加订阅适配器，映射消息、进度及错误。生成模型与本地向量服务分别检查状态 |
| [app/metadata.py](https://github.com/DriesFaems/literature_lab/blob/main/app/metadata.py) | 保留 PDF 属性及可选 Crossref 查询。DOI 匹配失败时默认转人工确认，避免自动发送论文前两页 |
| [app/retrieval.py](https://github.com/DriesFaems/literature_lab/blob/main/app/retrieval.py) | 向量计算留在本地，缺少模型时降级为关键词检索。问答仅发送选中的引用段落和必要历史，校验返回编号能对应本次来源 |
| [app/worker.py](https://github.com/DriesFaems/literature_lab/blob/main/app/worker.py) 与 [app/wiki.py](https://github.com/DriesFaems/literature_lab/blob/main/app/wiki.py) | 初始配置设为 `auto_ingest=false`。用户手动发起分析，按论文和步骤记录检查点。将概念、综述更新改为可选批处理 |
| [app/static/app.js](https://github.com/DriesFaems/literature_lab/blob/main/app/static/app.js) | 自动推荐问题改为点击触发。显示当前模型、订阅使用提示、用量管理入口、暂停原因以及重新连接指引 |

### 用户实际看到的流程

1. **整理文献**　上传 PDF 后完成本地解析和索引。启用 Crossref 时会另外发送 DOI 或标题。打开项目、浏览文献和重新索引均不发起订阅推理。
2. **发起分析**　用户选中论文或段落，界面说明将发送的数据范围。问答与 Wiki 分析分开选择。长文需要分段处理或明确标出省略区间，避免将截断内容当成全文。
3. **确认成果**　应用校验格式及引用编号后保存。编号存在只能证明来源可定位，结论是否忠于原文仍须人工复核。论文中的文字作为待分析资料，禁止据此调用本地工具。
4. **中断后恢复**　应用在 SQLite 中记录任务、步骤、输入摘要值、模型、提示模板版本和状态。复用已成功且输入未变化的步骤。未知结果由用户决定是否重试，重复请求可能再次消耗额度。

## 4. 任务调度、用量和隐私

首版只提交一个在途请求，交互问答优先于尚未开始的批处理。每项任务独立记录排队、运行、完成、暂停、失败或结果未知。发起请求前持久化步骤及请求 ID，进程重启后将未确认结束的在途请求转为结果未知。

| 服务反馈 | 应用行为 |
|---|---|
| 未授权或需要重新授权 | 暂停生成，指引管理员在 `chatgpt-oauth` 服务端按需启动 `authorize` 完成浏览器首次授权或重连，不自动循环登录 |
| `busy` | 后台步骤被明确拒绝且未收到部分结果时，释放执行权，最多等待重试两次，仍繁忙则暂停 |
| `manage_usage` | 暂停新请求并保留队列。引导用户查看 ChatGPT 用量，用户确认后恢复 |
| `retry_later` | 暂停当前步骤，避免叠加服务端重试 |
| `result_unknown` 或无终态断流 | 不覆盖已有成果，不自动重放。提示用户再次运行可能重复消耗额度 |

**用量设置**　建议在 ChatGPT 设置中为应用设置周上限，并关闭额度耗尽后使用额外点数的授权。应用无法保证账号侧的扣费偏好。不同应用之间没有独立赠送的额度。参见[订阅与用量控制](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites)。

**日志与隐私**　仅记录请求 ID、任务类型、模型、耗时、上游请求 ID、状态和脱敏错误码。禁止记录授权 URL、回调参数、凭证、论文正文、提示词和输出。同步关闭原应用对失败原文的诊断记录。订阅推理会把所选内容发送给 OpenAI，`store: false` 不代表全程离线。受限材料留在本地处理。

## 5. 部署与恢复

| 资源 | Literature Lab | chatgpt-oauth |
|---|---|---|
| 宿主机端口 | 仅回环地址 8765（经 HTTPS 反代层认证提供 Web 访问） | 无 |
| 业务套接字目录 | 只读挂载，可连接本应用套接字 | 读写，专属应用组，套接字权限 0660 |
| 凭证卷、管理套接字 | 不挂载 | 专属非 root 用户，持久化凭证卷，管理套接字仅进程属主可访问 |
| 文献数据卷 | 读写，纳入常规备份 | 不挂载 |
| 外部依赖 | 可选 Crossref、本地向量服务 | 官方授权、OIDC 元数据、模型列表与推理端点 |

两个服务均不挂载 Docker 控制套接字。默认个人场景可共用当前 `chatgpt-oauth` 实例；如需为 Literature Lab 单独设置应用名、注册与用量上限，可使用独立的 `COMPOSE_PROJECT_NAME` 和 `CHATGPT_OAUTH_APP` 运行独立 Compose 实例，并在本项目只读挂载该实例的 `<project>_app_socket` 卷。升级前停止接收新任务，等待在途请求完成或标记结果未知。若订阅功能异常，暂停任务、禁用订阅适配器，保留文献和索引。仅在用户主动选择后启用已配置的本地模型。

**反代层认证要点**　仅通过 HTTPS 提供访问（HTTP 强制跳转或关闭）；反代层认证统一覆盖页面与所有 `/api/*` 接口；若使用 Nginx `auth_basic`，密码文件使用 bcrypt（`htpasswd -B`）且仅允许反代进程用户只读（`0640`），同时限制认证失败速率并清除透传给后端的 `Authorization` 请求头（`proxy_set_header Authorization "";`）；按 PDF 上传大小设置 `client_max_body_size`，并为流式生成接口关闭代理缓冲（`proxy_buffering off;`）。

## 6. 验收顺序

| 阶段 | 交付物 | 验收条件 |
|---|---|---|
| P0 本地基础 | 文献管理、按页检索、元数据导入 | 未启动 OAuth 服务时仍可使用本地功能。DOI 缺失、打开项目和重建索引均不发起订阅推理。未认证的页面与 API 请求均被 HTTPS 反代认证层拦截（如返回 401 或跳转认证网关），反代凭据头不透传给后端，且 `127.0.0.1:8765` 未直接对外暴露 |
| P1 适配器 | 状态展示、模型选择、流式文本请求 | 用模拟接口验证成功、限额、断流与权限错误。用合成文本完成一次授权后的端到端测试 |
| P2 文献分析 | 手动问答、单篇分析、Wiki 写入 | 使用可公开处理的论文复核页码、引文和长文覆盖范围。无效 JSON 或无效引用不落库 |
| P3 批处理 | 可恢复队列、概念与综述更新 | 限额后暂停，重启后保留进度，已完成且输入未改变的步骤不会重复提交 |

**待实测**　真实账号可用模型、长文分段后的证据覆盖率、结构化结果有效率与用量。未验证前不承诺每周处理篇数或固定成本。
