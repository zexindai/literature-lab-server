# Literature Lab

基于 [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab)（MIT 协议）的自托管学术文献管理与 Markdown Wiki 应用，保留 FastAPI、SQLite（FTS5）、PyMuPDF 按页解析与本地项目 Wiki，并将模型能力解耦为独立的 `chatgpt-oauth` 订阅服务接入架构。

详细系统边界、接口契约与安全约束见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 当前进度

P0 和 P1 已完成验收。P2 和 P3 已实现，新增的检索、问答和 Wiki 流程使用合成 PDF 与模拟订阅服务验证。真实订阅下的公开论文复核仍待完成。

- 本地文献库管理：项目创建/编辑/删除（移至 `trash`）、PDF 上传去重、元数据本地读取与可选 CrossRef 查询（默认不自动发送论文前两页给 LLM）。
- 按页解析与本地检索：SQLite FTS5 + 中文/短语子串检索回退，支持按论文范围过滤、精确页码定位与手动重索引。
- 离线默认安全：`auto_ingest=false`，打开项目、查看文献、重建索引与结构检查（`use_llm=false`）在 `chatgpt-oauth` 未启动时均不触发任何订阅推理；`GET /api/projects/{id}/suggestions` 不自动触发模型调用。
- 订阅适配器（P1）：通过 `/run/chatgpt-oauth/app.sock` 对接 `chatgpt-oauth`，支持账号模型目录拉取与持久化校验、单在途请求锁、SSE 流式文本与断流 `result_unknown` 保护、`manage_usage` 暂停与确认恢复，以及前端 **Subscription & model…** 状态/测试面板（已完成真实账号 `chatgpt-oauth` 常驻套接字端到端验证）。
- 容器与反代隔离：Docker 容器以只读根文件系统与非 root 用户 `10002:10002` 运行，仅绑定 `127.0.0.1:8765`，通过 Nginx HTTPS + Basic Auth 反代对外提供服务并剥离 `Authorization` 头。

## 选择检索方式

| 英文界面 | 处理范围 | 订阅用量 |
|---|---|---|
| Papers → Search pages | 当前项目的 PDF 原文和页码，默认使用 SQLite 关键词索引 | 无 |
| Papers → Search with ChatGPT | 将查询发给 OpenAI 扩展中英文检索词，用索引找候选，再将最多 16 段原文交给模型排序。仅展示本地命中的段落和页码 | 最多两次生成，没有候选时跳过排序 |
| Ask → Expand PDF search with ChatGPT | 对所选 PDF 扩展检索词，回答时由模型选择和引用证据。可单独勾选已标记的笔记。选择 Wiki 时使用整个项目的 Wiki | 在原有问答流程上增加一次生成 |

增强检索默认关闭，无需安装本地推理模型。它只能对本地检索命中的段落排序，可能遗漏未命中的证据。引用按钮可定位原始 PDF，仍需人工核对论断。

通过 **Build wiki for pending** 或单篇论文详情发起分析。可分别关闭关联页和综述生成。订阅模式会把提取的正文、元数据和相关 Wiki 内容发给 OpenAI，长文会分段提交。限额后在 **Subscription & model…** 确认恢复所有项目的暂停任务。响应中断且结果未知时，只能在单篇详情里明确重试。

## 快速开始

### Docker Compose（推荐）

```sh
export OAUTH_PROJECT=chatgpt-oauth
docker compose -f compose.yaml -f compose.oauth.yaml up -d --build
```

先启动独立 OAuth 服务并完成授权，确保 `OAUTH_PROJECT` 对应其 Compose 项目名。进入 **Subscription & model…** 选择并保存模型。仅使用本地文献库时可直接执行 `docker compose up -d --build`。反代与 HTTPS 认证配置见 [deploy/README.md](deploy/README.md) 与 [deploy/nginx.conf.example](deploy/nginx.conf.example)。

### 本地开发与测试

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest -v
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
```

可选的本地播客 TTS 依赖位于 `requirements-podcast.txt`（核心镜像默认不包含，按需安装）。

## 文档导航

- [ARCHITECTURE.md](ARCHITECTURE.md) — 架构设计、隐私约束与阶段验收标准
- [TASKS.md](TASKS.md) — P0–P3 开发任务清单
- [ACCEPTANCE.md](ACCEPTANCE.md) — 验收项与实测记录
- [deploy/README.md](deploy/README.md) — Docker 部署、Nginx HTTPS 反代、ChatGPT OAuth 和 [gcp-llm-bridge 向量接口配置](deploy/README.md#5-gcp-llm-bridge-向量接口)
