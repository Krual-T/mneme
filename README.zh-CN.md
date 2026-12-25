<div align="center">

# Mneme

**把 AI Agent 的长期记忆留在你自己的 Markdown + Git 里。**

基于 **OKF 0.3**（Open Knowledge Format）的本地优先确定性记忆系统：纯 Markdown 与 YAML frontmatter 是唯一真相源，`.okf/` 下的衍生 SQLite 索引可随时重建，通过 MCP 提供毫秒级 BM25F 检索、反链图谱与可选混合重排。

[English](README.md) · [简体中文](README.zh-CN.md) · [远程 HTTP 网关与混合检索](docs/remote-and-hybrid.md)

<p>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-111827?style=flat-square&logo=python&logoColor=A5B4FC">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-Stdio%20%2B%20OAuth%20HTTP-111827?style=flat-square">
  <img alt="Format" src="https://img.shields.io/badge/Format-OKF%200.3%20Markdown-111827?style=flat-square">
  <img alt="Hosts" src="https://img.shields.io/badge/Plugins-AGY%20%7C%20Codex-312E81?style=flat-square">
</p>

<br />

<img src="assets/hero-architecture.svg" alt="Mneme 本地优先 Markdown 记忆架构图" width="100%" />

</div>

---

## 为什么做 Mneme？

多数 Agent 记忆方案会把你的长期记录锁进向量数据库或云端黑盒里——一旦 Agent 记错决定或引用了过期上下文，你既看不清也改不动。

Mneme 把**记忆所有权**和**检索引擎**彻底拆开：

- **Markdown 是唯一真相源**：每条记忆都是普通的 `.md` + YAML frontmatter，可用任何编辑器修改、用 Git 审计 diff；删掉 `.okf/` 随时无损重建索引。
- **只读 MCP 检索，复用宿主编辑工具**：`mneme-mcp` 只暴露 5 个只读/校验工具；真正写文件仍走宿主的常规文件工具，修改清晰可见、受你审核。
- **零配置 + 多库路由**：支持 XDG 默认目录自动初始化，通过 MCP `roots/list` 自动识别当前工作区的 `.mneme/` 或 `memory/`，也支持在 `~/.config/mneme/config.toml` 配置多个命名库（`personal`、`work`）。
- **默认纯本地 BM25F，按需开启混合检索**：默认零 API Key、毫秒级响应，支持 1–4 组中英双语近义词 RRF 融合检索；云端 Embedding 和二次 Rerank 完全可选且在热路径外构建。
- **本地 Stdio + 远程 OAuth HTTP 双通道**：同时打包本地 `mneme-mcp` 与零额外依赖的 `mneme-mcp-http`（Streamable HTTP + OAuth 2.0/PKCE 网关，可直接接 Web Gemini Custom Connectors 等远程客户端）。

---

## 60 秒快速上手

### 1. 用 `uv` 全局安装 `mneme-mcp`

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

### 2. 接入你的宿主

#### Codex CLI

在 `~/.codex/config.toml` 中添加 MCP 配置：

```toml
[mcp_servers.mneme]
command = "mneme-mcp"
args = []
```

若需要一并装入配套的 `using-mneme` 技能（基于本地克隆）：

```bash
codex plugin marketplace add /path/to/mneme
codex plugin add mneme@mneme
```

#### Antigravity (AGY)

将本地仓库软链到插件目录并在 **Plugins** 中启用 **mneme**（同时提供 `mneme-mcp` 与 `using-mneme` 技能）：

```bash
ln -s /path/to/mneme ~/.gemini/config/plugins/mneme
```

#### Claude Code / 其他 MCP 客户端

将 MCP 服务指向 `"command": "mneme-mcp"`（可选传入 `--root /path/to/memory`）。

**成功信号**：调用 `mneme_info()` 返回当前解析到的记忆根目录（若工作区和配置均未指定，首次运行会自动初始化 `~/.local/share/mneme/memory`）。

<details>
<summary><strong>直接让你的 AI Agent 帮你配置</strong></summary>

```text
请通过 `uv tool install` 从 https://github.com/Krual-T/mneme 安装 Mneme，将 `mneme-mcp` 接入我的 MCP 配置，并调用 `mneme_info` 确认生效。
```

</details>

---

## 5 个只读 MCP 工具

`mneme_search` 与 `mneme_read` 默认隐藏本机绝对路径；当宿主 Agent 需要直接编辑源文件时，传入 `include_file_path=true` 即可拿回路径。

| 工具 | 职责 |
| --- | --- |
| `mneme_info(vault?)` | 查看当前生效的记忆库根目录、解析来源与已配置多库列表 |
| `mneme_search(queries, scope?, sort_by?, since?, until?, limit?, include_draft?, include_file_path?, vault?)` | 支持 1–4 组中英双语检索词（BM25F + RRF 融合去重）或传 `[]` 列出最近更新，返回摘要、可信度、陈旧度与更新时间 |
| `mneme_read(paths, mode?, section?, max_chars?, include_file_path?, vault?)` | 一次读取 1–5 篇页面，支持完整原文（`full`）、标题大纲（`outline`）或单节（`section`） |
| `mneme_graph(path, vault?)` | 返回指定页面的入链（`backlinks`）与出链（`outbound`）及单行上下文摘录 |
| `mneme_validate(vault?)` | 校验 OKF 0.3 frontmatter、内部链接与目录结构 |

---

## 多库优先级解析与 CLI

未显式指定 `--root` 时，`mneme-mcp` 按以下确定性顺序定位记忆库：

1. 工具参数传入的命名 `vault`（来自 `config.toml` 的 `[vaults]`）
2. 命令行 `--root <path>`
3. 环境变量 `MNEME_MEMORY_DIR`
4. MCP 客户端 `roots/list` 工作区自动发现（`.mneme/` 或 OKF 0.3 `memory/`）
5. 从当前工作目录向上查找
6. 用户全局配置（`$XDG_CONFIG_HOME/mneme/config.toml`，默认 `~/.config/mneme/config.toml`）
7. XDG 兜底目录（`$XDG_DATA_HOME/mneme/memory`，首次运行自动初始化）

<details>
<summary>多库 <code>~/.config/mneme/config.toml</code> 示例与常用 CLI 命令</summary>

```toml
default = "/path/to/your/personal/memory"

[vaults]
personal = "/path/to/your/personal/memory"
work = "/path/to/your/work/memory"
```

```bash
wiki-retrieval validate --wiki-root /path/to/memory
wiki-retrieval sync --wiki-root /path/to/memory
wiki-retrieval query --wiki-root /path/to/memory "部署规范"
wiki-retrieval backlinks --wiki-root /path/to/memory semantic/entities/you.md
wiki-retrieval status --wiki-root /path/to/memory
```

</details>

需要配置 **远程 Streamable HTTP + OAuth 2.0/PKCE 网关**（`mneme-mcp-http`）、本机回环 HTTP 监听或 **可选云端向量 + 重排混合检索**，请见 [docs/remote-and-hybrid.md](docs/remote-and-hybrid.md)。

---

## 开发与测试

```bash
uv run --with pytest --extra mcp pytest -q
```

---

## Krual Agent Stack 生态

| 项目 | 定位 |
| --- | --- |
| [**Agent Yard**](https://github.com/Krual-T/agent-yard) | 自托管 Codex 浏览器工作台（本机 + SSH、文件预览、定时任务） |
| [**OpenRelay**](https://github.com/Krual-T/OpenRelay) | 把本地 Codex 真实会话按目录接进飞书线程 |
| **Mneme** *(本仓库)* | 本地优先的纯 Markdown + Git 长期记忆系统（MCP） |
| [**agent-rspill**](https://github.com/Krual-T/agent-rspill) | Rust 输出精炼与落盘工具，节省 70%+ Agent 上下文 |
| [**Krual-Skills**](https://github.com/Krual-T/Krual-Skills) | 15 个可按需软链的 `SKILL.md` 工程/科研/写作技能库 |
