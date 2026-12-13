# 开发任务

## P0 本地基础

- [x] 初始化仓库并基于固定提交引入上游 `DriesFaems/literature_lab`（保留 MIT 许可）。
- [x] 配置与数据库改造：`auto_ingest=false`、`allow_llm_metadata_extract=false`、`embed_model=""`（默认纯本地关键词检索）、`127.0.0.1:8765` 回环绑定、SQLite WAL 与健康检查 `GET /healthz`。
- [x] 隐私与日志收敛：移除 `data/logs/llm-problems.log` 原文诊断日志，改用仅含脱敏元数据的结构化审计事件；分离生成状态与本地检索状态。
- [x] 本地核心能力：PDF 按页解析与手动重索引、无 DOI 时不自动触发 LLM、本地页码检索（含中英文与 `paper_ids` 过滤）、推荐问题改为点击触发、重启将中断的 `running` 任务转为 `unknown`。
- [x] Docker 化与反代认证模板：只读非 root 容器、`compose.yaml` + `compose.oauth.yaml`（P1 套接字覆盖）与 `deploy/nginx.conf.example`（HTTPS + bcrypt Basic Auth + 剥离 `Authorization` 头）。
- [x] P0 验收测试：离线 pytest 套件、Nginx HTTPS + Basic Auth 实测、Docker Compose 隔离容器实测通过并记录至 [ACCEPTANCE.md](ACCEPTANCE.md)。

## P1 适配器

- [x] 通过 `/run/chatgpt-oauth/app.sock` 对接 `chatgpt-oauth` 的 `/healthz`、`/v1/status`、`/v1/models`、`/v1/generate`（`app/subscription.py`、`app/errors.py`、`app/llm.py`）。
- [x] 前端展示模型选择器、连接/额度暂停状态与重连指引，支持 SSE 流式文本、确认恢复与断流 `result_unknown` 处理。
- [x] 模拟 Unix 套接字接口测试（成功、限额 `manage_usage`、断流 `result_unknown`、单在途 `busy`、超限 `payload_too_large`、切换账号模型重校验、未授权）及双容器隔离套接字联调验证（见 [ACCEPTANCE.md](ACCEPTANCE.md#p1-适配器验收2026-12-13)）。
- [x] 使用真实账号在 `chatgpt-oauth` 完成 A6 授权并启动常驻 `service` 后，运行 `scripts/verify_p1_live.py` 完成一次合成文本端到端实测（`gpt-6.3-astra`，2026-12-13）。

## P2 文献分析

- [x] 可选 ChatGPT 订阅扩词和候选段落排序，保留无订阅调用的本地关键词检索。
- [x] 手动问答与引用编号校验，限定来源范围，引用可定位至 PDF 页码。
- [x] 手动单篇论文分析与 Markdown Wiki 写入，校验 Schema/JSON 有效性，生成失败不覆盖既有页面。
- [x] 长文分段和覆盖范围标注，使用合成文档验证中段内容保留。
- [ ] 用可公开处理的论文通过真实订阅复核跨语言检索、引用、页码和长文分析质量。

## P3 批处理

- [x] SQLite 持久化步骤检查点、输入摘要复用与交互问答优先于批处理队列。
- [x] 限额暂停和重启恢复逻辑，测试覆盖重开数据库、显式恢复、已完成且输入未变的步骤复用。
- [x] 可选概念页与综述更新，已通过模拟订阅服务验收。
