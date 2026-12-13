# Literature Lab 验收记录

> 按 [ARCHITECTURE.md](ARCHITECTURE.md#6-验收顺序) 逐阶段记录实际测试与环境配置，未实测项不提前勾选。

## P0 本地基础验收（2026-12-13）

| 编号 | 验收项 | 验证方式 | 实测结果 |
|---|---|---|---|
| P0-1 | 未启动 `chatgpt-oauth` 时健康检查、项目 CRUD、PDF 上传/解析/手动重索引、按页检索、导出与离线结构检查均可用 | `.venv/bin/pytest -v` (`tests/test_p0_local.py::test_p0_local_workflows_with_zero_llm_calls`) | **通过**：`/healthz` 返回 `{"ok": true}`；`/api/status` 返回 `provider="subscription"`、`subscription.service_online=false`、`embedding.mode="keyword_only"`、`auto_ingest=false`；英文检索命中第 2 页、中文检索（`样本期`）命中第 3 页，`paper_ids` 过滤及手动重索引均通过 |
| P0-2 | DOI 缺失、打开项目、打开 Ask 页面（`GET /suggestions`）及手动重索引均不触发任何订阅/LLM 推理 | `tests/test_p0_local.py` 中 `llm.chat`、`llm.chat_json`、`llm.chat_page` 及 `httpx.get/post/stream` 拦截断言 | **通过**：无 DOI 合成 PDF 落库为 `PDF properties (manual check needed)`，`wiki_status="none"`，`GET /suggestions` 返回 `[]`，`llm_calls == []` |
| P0-3 | 隐私日志收敛：不生成 `data/logs/llm-problems.log`，不记录正文/提示词/输出/凭证 | `tests/test_p0_local.py::test_p0_restart_recovery_and_offline_llm_errors` + 容器卷检查 | **通过**：离线显式调用 `POST /ask` 与 `POST /suggestions` 返回 HTTP `503`，数据目录与容器卷均不存在 `logs/llm-problems.log`，容器日志仅含 HTTP 访问元数据 |
| P0-4 | 进程重启后在途 `wiki_status='running'` 转为 `unknown` 且不自动重放 | `tests/test_p0_local.py::test_p0_restart_recovery_and_offline_llm_errors` | **通过**：调用 `worker.recover_on_startup()` 后 `wiki_status == "unknown"`，且 `worker.wiki_q.empty()` |
| P0-5 | HTTPS 反代认证拦截未认证 `/` 与 `/api/*` 请求（401），认证通过后剥离 `Authorization` 请求头再转发后端 | `.venv/bin/pytest -v` (`tests/test_p0_nginx_auth.py::test_nginx_https_basic_auth_and_header_stripping`)，本机 `nginx/1.24.0` + TLS 自签证书 + `$2b$` bcrypt htpasswd (`0640`) | **通过**：未认证与错误密码访问 `/`、`/api/projects`、`/api/status` 均返回 `401`；认证通过后回显上游未收到 `authorization` 头且保留 `x-forwarded-proto: https`，真实后端返回 `200` |
| P0-6 | Docker 只读非 root 容器仅绑定 `127.0.0.1:8765`，未挂载 `docker.sock` / 凭证 / 管理套接字，端到端冒烟通过 | `docker compose config --quiet`、`COMPOSE_PROJECT_NAME=literature-lab-p0test docker compose up -d` 及 `docker inspect` / HTTP 冒烟 | **通过**：容器健康检查 `healthy`，`User="10002:10002"`、`ReadonlyRootfs=true`、`CapDrop=["ALL"]`、`no-new-privileges:true`、端口绑定 `127.0.0.1:8765`，仅挂载 `/var/lib/literature-lab` 卷；上传无 DOI 合成 PDF 后中英文按页检索（第 2/3 页）与 BibTeX 导出通过，测试完成后已执行 `down -v` 清理 |

## P1 适配器验收（2026-12-13）

| 编号 | 验收项 | 验证方式 | 实测结果 |
|---|---|---|---|
| P1-1 | 离线、未授权、`plan_not_authorized`、`reauth_required` 与账号/权限 403 状态映射 | `.venv/bin/pytest -v` (`tests/test_p1_adapter.py::test_p1_offline_and_auth_states`) | **通过**：离线返回 `503 service_offline` 且本地检索正常；`disconnected` 返回 `401 not_connected`、`plan_authorized=false` 返回 `403 plan_not_authorized`、`reauth_required` 返回 `401` 并清空模型缓存；`subscription_sharing_user_not_eligible` 与 `chatpass_v2_scope_not_authorized` 分别映射 `check_account` / `check_permissions` |
| P1-2 | 模型发现、SQLite 持久化与切换账号后重新校验 | `.venv/bin/pytest -v` (`tests/test_p1_adapter.py::test_p1_models_persistence_and_account_switch`) | **通过**：未选模型前阻断生成；拒绝无效 slug；有效 slug（`gpt-5-mini`）跨 `db.reset_conn()` 持久化；切换目录后 `selected_valid=false` 且阻断请求直至重新选择 |
| P1-3 | SSE 流式生成、严格荷载映射（零 Ollama 参数）与脱敏审计日志 | `.venv/bin/pytest -v` (`tests/test_p1_adapter.py::test_p1_streaming_payload_contract_and_sanitized_audit`) | **通过**：`POST /api/subscription/test-stream` 依次输出 `delta` 与 `done`；发送到套接字的 JSON 仅含 `request_id`、`model`、`instructions`、`input`、`output="text"`；`stderr` 仅记录 `request_id` 与 `upstream_request_id`，无提示词/正文/输出文本，且不生成 `logs/llm-problems.log` |
| P1-4 | `manage_usage` 限额暂停锁存与用户确认恢复 | `.venv/bin/pytest -v` (`tests/test_p1_adapter.py::test_p1_usage_limit_pause_and_resume`) | **通过**：流前 `429` 与流中 SSE `error` 均本地锁存 `usage_paused` 并拦截后续请求；调用 `POST /api/subscription/resume` 后允许新请求，收到 `done` 后自动清除暂停锁存 |
| P1-5 | 单在途 `busy`、`503 retry_later` 不叠加重试与负载上限 `413` | `.venv/bin/pytest -v` (`tests/test_p1_adapter.py::test_p1_busy_retry_later_and_payload_limits`) | **通过**：并发与服务端 `409` 返回 `busy`；`503 retry_later` 仅发起 1 次请求不重放；超 `32,768` 指令 / `64` 条消息 / `200,000` 字符流前拦截并返回 `413 payload_too_large` |
| P1-6 | 断流 `result_unknown`、请求 ID 错配与结构化 JSON 单次尝试 | `.venv/bin/pytest -v` (`tests/test_p1_adapter.py::test_p1_midstream_drop_and_single_attempt_json`) | **通过**：收到部分文本后无终态断流抛出 `result_unknown`（`partial_received=true`）且不自动重放；`chat_json` 解析失败仅执行 1 次请求，不自动重试消耗额度 |
| P1-7 | Nginx HTTPS Basic Auth 保护新增 `/api/subscription/*` 接口 | `.venv/bin/pytest -v` (`tests/test_p0_nginx_auth.py`) | **通过**：未认证访问 `GET /api/subscription/models` 与 `POST /api/subscription/test-stream` 均返回 `401` |
| P1-8 | Docker 双容器 Unix 套接字权限隔离与只读挂载端到端联调 | `COMPOSE_PROJECT_NAME=literature-lab-p1test OAUTH_PROJECT=literature-lab-p1test docker compose -f compose.yaml -f compose.oauth.yaml up -d` + `scripts/verify_p1_live.py` | **通过**：`User="10002:10002"`、`GroupAdd=["10001"]`、`ReadonlyRootfs=true`，仅挂载 `/var/lib/literature-lab`（`rw`）与 `/run/chatgpt-oauth`（`ro`）；容器内禁止向 `/run/chatgpt-oauth` 写入；连接 `0660` 套接字完成选模、流式生成 `done` 与容器重启后模型持久化，测试完成后已清理容器与卷 |
| P1-9 | 真实账号在 `chatgpt-oauth` 完成 A6 授权后的合成文本端到端实测 | `OAUTH_PROJECT=chatgpt-oauth docker compose -f compose.yaml -f compose.oauth.yaml up -d` 后运行 `.venv/bin/python scripts/verify_p1_live.py --base-url http://127.0.0.1:8765 --model "gpt-6.3-astra"` | **通过（2026-12-13）**：真实连接 `chatgpt-oauth` 容器 `0660` 套接字（只读挂载 `/run/chatgpt-oauth`，`User="10002:10002"`、`GroupAdd=["10001"]`、`ReadonlyRootfs=true`、`CapDrop=["ALL"]`）；`GET /api/subscription/models` 返回 9 个可见模型；单次合成文本流式请求选中 `gpt-6.3-astra` 后依次收到 `delta` 与 `[DONE]`（`request_id=<redacted>`，上游响应未附带 `upstream_request_id`）；容器审计日志仅含脱敏元数据，卷内无 `logs/llm-problems.log`，`/api/status` 显示 `generation_ready=true` |

## P2 和 P3 修复前的独立复验 · 2026-12-13

**结论**　通过本地文献管理和订阅调用验收。P2 文献分析、P3 批处理暂不通过。可以小规模试用，暂缓批量重建已有 Wiki。此次未修改业务代码、现有文献、模型选择或账号授权。

### 已核实的范围

- 本项目原有 pytest 用例 9 项通过，OAuth 项目常规 unittest 用例 138 项通过。前端脚本语法、Python 依赖一致性和启用 OAuth 的 Compose 配置检查通过。原有测试有两条弃用警告，涉及 Starlette TestClient 和 Python crypt。
- 已部署的两个容器均在运行。Literature Lab 健康检查正常，仅映射到回环地址 8765，以 UID 10002 运行，根文件系统和业务套接字目录只读，未挂载凭证或管理套接字。临时 Nginx 测试通过。未确认生产 HTTPS 域名和实际认证入口，本机 Nginx 常规配置目录未查到指向该端口的站点。
- 真实服务返回 9 个可见模型，已选 gpt-6.3-astra 有效。仅向 /api/subscription/test-stream 发送一次合成样本期问题，收到完整增量与 done，结果为 `2010–2019 [1]`。没有上传真实文献、切换模型、重启容器或主动轮换凭证。这条请求只验证订阅通路。
- 独立 Chromium 实测使用临时数据库、模拟 OAuth 和三页合成 PDF。项目创建、上传、英文和中文关键词定位到第 2、3 页、各标签页切换、选模和流式测试通过。浏览和检索未触发生成。测试过程中无页面异常或 HTTP 错误。

### 阻塞问题与复验条件

| 优先级 | 实测结果 | 通过条件 |
|---|---|---|
| 高 · 资料范围 | 在同一项目由仅选 A 改为仅选 B，B 的请求仍包含 A 上一轮答案中的标记。[wiki.ask](app/wiki.py#L627) 按项目取历史，[retrieval.answer](app/retrieval.py#L310) 拼入提示词 | 切换资料范围后默认隔离不相容的历史。补测缩小选择范围、切换 Wiki 模式与清空历史 |
| 高 · Wiki 写入 | 模拟响应为 `{}` 或截断的 JSON 时，旧的未锁定来源页都被替换。[chat_json](app/llm.py#L268) 仅判断解析后是否为字典，[写入点](app/wiki.py#L493) 在后续生成完成前。原版有历史快照 | 结构化结果严格解析并校验必需字段和类型，失败时保持原页面字节不变。后续步骤失败时应能辨认已完成步骤 |
| 高 · 引用 | 有效引用可定位至第 2 页。只有一条来源时，回答引用 `[99]` 仍返回 HTTP 200 并写入 chats。[检索层](app/retrieval.py#L329) 只标记命中的编号，[保存层](app/wiki.py#L634) 未拒绝无效引用 | 存储前校验来源编号和页码关联，禁止将无效答案作为已完成结果写入 |
| 高 · 批处理 | 两篇入队，首篇流中触发限额，实际只发出一次生成请求，但两篇均变为 failed。确认恢复后队列仍为空。另一次断流在适配器中为 result_unknown，到 [worker](app/worker.py#L157) 后变为 failed | 未执行项保留排队或暂停状态，确认恢复后只继续未完成步骤。结果未知的请求单独标记，禁止混入普通失败重试 |
| 中 · 长文 | 45 页、162,810 字符的合成 PDF 可完整抽取。默认 [60,000 字符首尾截取](app/pdftools.py#L52) 丢失中段唯一标记，仅提示词带省略提示 | 分段覆盖或向用户明确显示缺失范围，结果中记录覆盖情况。另用公开论文人工复核引用与页码 |
| 中 · 中文检索 | 默认关键词模式搜索“样本期”命中第 3 页，搜索“样本期是哪几年？”零命中。[检索代码](app/retrieval.py#L174) 把连续汉字作为一个词 | 用中文自然问句复测目标页召回，保留关键词检索对照 |
| 中 · 模型提示 | 订阅模式下问答和 Wiki 仍显示 Gemma 或 local model，见 [问答界面](app/static/app.js#L693) 和 [分析进度](app/wiki.py#L441) | 依据实际提供方、模型和发送范围提示用户，避免误以为文献分析在本地完成 |

### 可重复验收

[专项用例](tests/acceptance_p2_p3.py) 使用已有 P1 临时 Unix 套接字、合成 PDF 和模拟输出，无须真实账号。修复前正常引用对照通过，其他 6 项失败。下方命令现在运行扩充后的专项用例。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/acceptance_p2_p3.py
```

验收时 Git 主分支尚无提交，代码均在工作目录中。复验结论对应当时磁盘内容，缺少可供回溯的提交编号。

## P2 和 P3 修复后复验 · 2026-12-13

在临时数据库、合成 PDF 和模拟 OAuth 服务环境下，运行 `.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short`，共 28 项通过，含原有 9 项及 19 项专项测试。保留 Starlette TestClient 和 Python crypt 两条弃用警告。前端脚本语法、Python 依赖一致性和带 OAuth 覆盖文件的 Compose 配置检查均通过。

| 项目 | 验证结果 |
|---|---|
| 订阅辅助检索 | 普通搜索不调用生成。增强搜索通过模拟套接字扩展中英文检索词，再按返回的候选编号重排。测试覆盖无候选、越界编号、重复 JSON 键、论文过滤和跨项目隔离 |
| 问答 | 选择范围变化后排除原有回答。笔记需要单独启用。拒绝越界引用写入聊天记录。中文自然问句本地检索命中第 3 页 |
| Wiki | 缺字段、截断和综述生成失败时保留原页。显式重试重新使用已通过校验的分析和概念页结果。可选择只生成来源页 |
| 分段 | 45 页合成文档按 60,000 字符上限分为 3 段。第 2 段保留原先被截掉的唯一标记。另用小上限验证各段均参与分析和来源页覆盖信息写入 |
| 队列 | 模拟限额后重新打开 SQLite 并调用启动恢复逻辑，确认恢复后只重发未完成的综述。断流任务排除在批量重试之外。忙时退避有上限，交互任务优先 |
| 浏览器 | Chromium 中完成建库、上传、关键词检索、选模、模拟流式测试、中文增强检索、问答引用跳转链接和只生成来源页。查询“果园研究”命中英文 Orchard 段落，引用链接指向 PDF 第 2 页。无页面异常或 HTTP 错误 |

此次没有向真实订阅提交论文，也没有替换在运行的容器。模拟结果验证调用流程与数据范围，真实文献的召回率和回答质量仍待复核。
