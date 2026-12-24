# Literature Lab

[English](../README.md) | 简体中文

面向学术研究的自托管文献管理与 Markdown Wiki 应用，基于 [DriesFaems/literature_lab](https://github.com/DriesFaems/literature_lab)（MIT）改造。支持任意 OpenAI 兼容接口（如通过 `llm-bridge` 接入 ChatGPT 订阅）或本地 Ollama。不配置模型时，PDF 管理、元数据和关键词检索照常可用。

## 功能

- **文献库**：项目管理、PDF 上传与重复检测、从 PDF 和 Crossref 获取元数据、导出 BibTeX、APA 和 CSV。
- **检索**：按页关键词检索（支持中文）和可选的语义检索；每条结果都可跳转到对应的 PDF 页。
- **问答**：流式输出带 PDF 页码引用的回答，来源可以是 PDF、Wiki、笔记或网络。
- **Wiki**：每篇论文一个来源页，另有概念页和项目综述；页面可编辑、锁定、重命名、合并和恢复历史版本；健康检查可发现断链和缺口。
- **写作台**：笔记和生成的成果（对比表、文献综述草稿、研究缺口、领域概述、阅读问题、自定义）。
- **播客**：用本地语音合成为所选论文生成双人对话音频概览（可选，见快速开始）。
- **按需调用模型**：只有你发起操作时才会调用模型；token 用量在 **Model & status…** 中查看。

## 检索与分析方式

| 操作 | 作用 | 外部请求 |
|---|---|---|
| `Papers → Search pages` | 在项目的 PDF 页面中做关键词检索 | 无 |
| `Papers → Hybrid search` | 关键词与语义检索结合（需先建立语义索引） | 仅向量接口 |
| `Papers → AI search & rank` | 扩展中英文检索词，并对最多 16 段原文排序 | 最多 2 次模型请求（启用向量时另加向量接口） |
| `Ask → Hybrid` | 对所选论文增加语义检索 | 向量接口 + 1 次模型请求 |
| `Ask → AI expand (+1)` | 回答前先扩展检索词 | 额外 1 次模型请求 |
| `Ask → Web` | 回答时加入网络搜索（默认关闭；仅 OpenAI 兼容接口） | 1 次带网络搜索的模型请求 |

## 快速开始

### Docker Compose

```sh
cp .env.example .env   # 填写 OPENAI_BASE_URL 和 OPENAI_API_KEY，或配置 Ollama
docker compose up -d --build
```

将应用置于带认证的 HTTPS 反向代理之后（见 [DEPLOYMENT.zh-CN.md](DEPLOYMENT.zh-CN.md)），打开后在 **Model & status…** 中选择模型。

预构建镜像（`linux/amd64`、`linux/arm64`）：`ghcr.io/zexindai/literature-lab-server:latest`。

### 本地开发

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
```

播客功能需要 `pip install -r requirements-podcast.txt`（Docker 镜像中不包含）。

## 文档与许可

- [DEPLOYMENT.zh-CN.md](DEPLOYMENT.zh-CN.md)：部署、反向代理、备份、模型配置和本地 Ollama
- [LICENSE](../LICENSE)：MIT 协议
