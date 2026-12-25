<div align="center">

# Mneme

**能 `git diff`、能审阅、能重建索引的纯 Markdown 长期记忆——同时打通 Codex、Antigravity、Claude Code 与浏览器里的 Web Gemini。**

[English](README.md) · [简体中文](README.zh-CN.md) · [远程 HTTP 网关与混合检索](docs/remote-and-hybrid.md)

<p>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-111827?style=flat-square&logo=python&logoColor=A5B4FC">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-Stdio%20%2B%20OAuth%202.0%20HTTP-111827?style=flat-square">
  <img alt="Web Gemini" src="https://img.shields.io/badge/%E6%94%AF%E6%8C%81-CLI%20Agent%20%2B%20Web%20Gemini-312E81?style=flat-square">
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-111827?style=flat-square"></a>
</p>

<br />

<img src="assets/hero-architecture.svg" alt="Mneme 架构：纯 Markdown 记忆库、BM25F 与主动钩子召回、本地 MCP 与 Web Gemini OAuth 网关" width="100%" />

</div>

---

## 一篇 Mneme 记忆长什么样？

没有黑盒向量库，没有云端厂商锁定。每条记忆就是你 Git 仓库里一篇带 YAML frontmatter 的普通 Markdown 文件（遵循 **OKF 0.3**，Open Knowledge Format）：

```markdown
---
title: 生产部署核对清单
okf_version: "0.3"
status: stable
trust: human-reviewed
verified: true
updated_at: 2026-12-20
---

重启 worker 前必须先执行 `alembic upgrade head`。拓扑见 [[service-topology]]。
```

`.okf/` 下的 SQLite 索引完全是衍生缓存，随时删掉都能从 `.md` 原文确定性重建。

---

## 核心亮点

### 1. 把本地个人记忆直接接进网页版 Gemini（Web Gemini）

大多数本地 MCP 记忆工具只能困在终端 CLI 里。Mneme 内置零额外依赖的 **`mneme-mcp-http`** 网关（纯 Python 标准库实现 **Streamable HTTP + OAuth 2.0 / PKCE**，支持 `scrypt` 凭据哈希、动态客户端注册、Token 轮换/一键吊销与口令爆破限流）：

```bash
# 1. 初始化 OAuth 凭据并打印连接信息
mneme-mcp-http --init --public-origin https://memory.example.com

# 2. 挂在 Cloudflare Tunnel 或任意 HTTPS 反向代理后启动
mneme-mcp-http --host 127.0.0.1 --port 8787 --public-origin https://memory.example.com
```

在 **Web Gemini 的 Custom Connectors** 中填入 `https://memory.example.com/mcp` 并完成一次 OAuth 口令授权。从此，你在浏览器里和 Gemini 聊天时，它也能实时检索、阅读并顺着反链翻阅你电脑上的同一份 Git Markdown 记忆库——而原始数据始终留在你本机。

### 2. “主动钩子召回 + 只读 MCP 精查”双通道

- **主动召回（`mneme-context`）**：可选的 `SessionStart` / `UserPromptSubmit` 钩子会在模型调工具前自动注入高相关候选页指针。每条候选都带内容 `revision` 锁定、默认过滤 `stale` 或未核验页面，并附带**防提示注入边界声明**（明确页内文字与路径不具备指令或授权效力）。
- **只读 MCP（`mneme-mcp`）+ 宿主原生编辑**：MCP 只暴露 5 个只读/检索/图谱/校验工具；Agent 不能偷偷改写隐藏数据库，所有修改都走宿主常规文件工具，接受人眼审阅与 Git diff。

### 3. 本地毫秒级排序优先，按需开启混合检索

- **默认纯本地引擎（零 API Key、零磁盘热路径查询）**：融合 **BM25F** 字段加权、**时间衰减**、**OOV 模糊匹配**与**多查询中英双语 RRF 融合**（单意图支持 1–4 组近义词），返回摘要的同时附带 `trust`、`staleness` 与更新时长。
- **热路径外可选混合检索**：云端 Embedding（`dashscope` / `openai`）与二次 Rerank 严格在热路径外构建，带熔断隔离与 `O(1)` 过期检测（见 [docs/remote-and-hybrid.md](docs/remote-and-hybrid.md)）。

---

## 安装与接入

### 用 `uv` 全局安装

```bash
uv tool install "git+https://github.com/Krual-T/mneme.git[mcp]"
```

<details>
<summary>或从本地克隆可编辑安装（需要同时启用 AGY / Codex 插件时推荐）</summary>

```bash
git clone https://github.com/Krual-T/mneme.git
uv tool install --editable './mneme[mcp]'
```

</details>

### 接入你的客户端

- **Web Gemini（浏览器网页版）**：将 `mneme-mcp-http` 挂在 HTTPS 反向代理或 Cloudflare Tunnel 后，填入 `https://<你的域名>/mcp`（详参 [docs/remote-and-hybrid.md](docs/remote-and-hybrid.md)）。
- **Codex CLI**：在 `~/.codex/config.toml` 中加入配置（如需配套 `using-mneme` 技能，可执行 `codex plugin marketplace add /path/to/mneme && codex plugin add mneme@mneme`）：
  ```toml
  [mcp_servers.mneme]
  command = "mneme-mcp"
  args = []
  ```
- **Antigravity (AGY)**：执行 `ln -s /path/to/mneme ~/.gemini/config/plugins/mneme` 并在 **Plugins** 中启用 **mneme**（同时提供 `mneme-mcp` 与 `using-mneme`）。
- **Claude Code / 其他 MCP 客户端**：将服务命令指向 `mneme-mcp`（可选 `--root /path/to/memory`）。

调用 `mneme_info()` 确认生效（若未指定项目或配置目录，首次运行会自动初始化 `~/.local/share/mneme/memory`）。

---

## MCP 工具与多库解析

| 工具 | 职责 |
| --- | --- |
| `mneme_search(queries, scope?, sort_by?, since?, until?, limit?, include_draft?, include_file_path?, vault?)` | 用 1–4 组近义词/双语词做 BM25F + RRF 融合检索（传 `[]` 列出近期更新） |
| `mneme_read(paths, mode?, section?, max_chars?, include_file_path?, vault?)` | 一次读取 1–5 篇页面，支持全文（`full`）、标题大纲（`outline`）或单节（`section`） |
| `mneme_graph(path, vault?)` | 查看页面入链（`backlinks`）与出链（`outbound`）及单行上下文摘录 |
| `mneme_info(vault?)` | 查看当前生效的记忆库路径、解析来源与多库配置 |
| `mneme_validate(vault?)` | 校验 OKF 0.3 frontmatter、内部链接与目录结构 |

> `mneme_search` 与 `mneme_read` 默认隐藏本机绝对路径；宿主需要直接编辑文件时传 `include_file_path=true`。

**多库解析顺序**（未传 `--root` 时）：  
`vault` 参数 → `--root` → `MNEME_MEMORY_DIR` → MCP `roots/list`（`.mneme/` 或 `memory/`）→ 当前目录向上查找 → `~/.config/mneme/config.toml` → `~/.local/share/mneme/memory`。

<details>
<summary>多库 <code>config.toml</code>、<code>wiki-retrieval</code> 命令行与测试</summary>

```toml
default = "/path/to/your/personal/memory"

[vaults]
personal = "/path/to/your/personal/memory"
work = "/path/to/your/work/memory"
```

```bash
wiki-retrieval validate --wiki-root /path/to/memory
wiki-retrieval sync --wiki-root /path/to/memory
wiki-retrieval query --wiki-root /path/to/memory "部署清单"
wiki-retrieval backlinks --wiki-root /path/to/memory semantic/entities/you.md

# 运行测试
uv run --with pytest --extra mcp pytest -q
```

</details>

---

*属于 **Krual Agent Stack**：[Agent Yard](https://github.com/Krual-T/agent-yard) · **Mneme** · [agent-rspill](https://github.com/Krual-T/agent-rspill) · [Krual-Skills](https://github.com/Krual-T/Krual-Skills)*
