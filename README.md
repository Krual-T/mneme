<div align="center">

# Mneme

**Plain Markdown memory your AI coding agents actually recall.**

A deterministic, local-first memory layer built on **OKF 0.3** (Open Knowledge Format): your memories stay as Git-friendly Markdown + YAML files you own, while a rebuildable SQLite index serves fast BM25F search, backlink graphs, and optional hybrid reranking over MCP.

[English](README.md) · [简体中文](README.zh-CN.md) · [Remote HTTP & Hybrid Search](docs/remote-and-hybrid.md)

<p>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-111827?style=flat-square&logo=python&logoColor=A5B4FC">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-Stdio%20%2B%20OAuth%20HTTP-111827?style=flat-square">
  <img alt="Format" src="https://img.shields.io/badge/Format-OKF%200.3%20Markdown-111827?style=flat-square">
  <img alt="Hosts" src="https://img.shields.io/badge/Plugins-AGY%20%7C%20Codex-312E81?style=flat-square">
</p>

<br />

<img src="assets/hero-architecture.svg" alt="Mneme local-first Markdown memory architecture" width="100%" />

</div>

---

## Why Mneme?

Most agent memory solutions trap your notes inside opaque vector databases or hosted cloud silos. When an agent misremembers a decision or cites stale context, you cannot inspect, diff, or fix it in Git.

Mneme separates **memory ownership** from **retrieval mechanics**:

- **Markdown is the only source of truth**: every page is a plain `.md` file with YAML frontmatter. Delete `.okf/` anytime — the derived SQLite index rebuilds deterministically from your files.
- **Read-only MCP retrieval, native host editing**: `mneme-mcp` exposes 5 focused read/search/graph/validate tools; actual edits go through your coding agent's normal file tools with full user review and Git history.
- **Zero-config + multi-vault resolution**: works out of the box with XDG defaults, detects project-local `.mneme/` or `memory/` folders via MCP `roots/list`, and supports named vaults (`personal`, `work`) in one `~/.config/mneme/config.toml`.
- **Fast lexical search first, hybrid when needed**: BM25F with multi-query bilingual RRF fusion runs locally in milliseconds with zero API keys; cloud embeddings and second-stage reranking are strictly opt-in and built outside the search hot path.
- **Local stdio & remote OAuth 2.0 HTTP**: ships both `mneme-mcp` (local hosts) and `mneme-mcp-http` (zero-extra-dependency Streamable HTTP + OAuth 2.0/PKCE gateway for remote clients such as Web Gemini Custom Connectors).

---

## Quick Start (60 seconds)

### 1. Install `mneme-mcp` globally via `uv`

```bash
uv tool install "git+https://github.com/Krual-T/mneme.git[mcp]"
```

<details>
<summary>Or install editable from a local clone (required if you also link the AGY / Codex plugin)</summary>

```bash
git clone https://github.com/Krual-T/mneme.git
uv tool install --editable './mneme[mcp]'
```

</details>

### 2. Connect your host

#### Codex CLI

Add the MCP server to `~/.codex/config.toml`:

```toml
[mcp_servers.mneme]
command = "mneme-mcp"
args = []
```

To also install the bundled `using-mneme` skill from a local clone:

```bash
codex plugin marketplace add /path/to/mneme
codex plugin add mneme@mneme
```

#### Antigravity (AGY)

Symlink your local clone into the plugins directory and enable **mneme** in **Plugins** (ships both `mneme-mcp` and `using-mneme`):

```bash
ln -s /path/to/mneme ~/.gemini/config/plugins/mneme
```

#### Claude Code / Any MCP Client

Point your MCP config at `"command": "mneme-mcp"` (with optional `--root /path/to/memory`).

**Expected result**: Calling `mneme_info()` returns the resolved memory root (auto-initializing `~/.local/share/mneme/memory` on first run if no workspace or config vault is set).

<details>
<summary><strong>Let your AI agent configure Mneme for you</strong></summary>

```text
Install Mneme from https://github.com/Krual-T/mneme using `uv tool install`, wire `mneme-mcp` into my MCP config, and verify with `mneme_info`.
```

</details>

---

## 5 Focused MCP Tools

Memory pages remain plain files. `mneme_search` and `mneme_read` omit local absolute paths by default — set `include_file_path=true` when the host agent needs a path to edit directly.

| Tool | What it does |
| --- | --- |
| `mneme_info(vault?)` | Inspects the active bundle root, resolution source, and configured vaults |
| `mneme_search(queries, scope?, sort_by?, since?, until?, limit?, include_draft?, include_file_path?, vault?)` | Searches with 1–4 phrasings or bilingual variants fused via BM25F + RRF (or `[]` to list recent pages), returning summaries, trust, staleness, and update age |
| `mneme_read(paths, mode?, section?, max_chars?, include_file_path?, vault?)` | Reads 1–5 pages as `full` Markdown, a heading `outline`, or a targeted `section` |
| `mneme_graph(path, vault?)` | Returns incoming `backlinks` and outgoing `outbound` references with one-line excerpts |
| `mneme_validate(vault?)` | Lints OKF 0.3 frontmatter, links, and bundle structure |

---

## Multi-Vault Resolution & CLI

When `--root` is omitted, `mneme-mcp` resolves the active vault in deterministic order:

1. Named `vault` tool argument (`[vaults]` in `config.toml`)
2. Explicit `--root <path>` CLI flag
3. `MNEME_MEMORY_DIR` environment variable
4. MCP `roots/list` workspace discovery (`.mneme/` or OKF 0.3 `memory/`)
5. Walk-up from current working directory
6. User global config (`$XDG_CONFIG_HOME/mneme/config.toml`, default `~/.config/mneme/config.toml`)
7. XDG fallback (`$XDG_DATA_HOME/mneme/memory`, auto-initialized on first run)

<details>
<summary>Example <code>~/.config/mneme/config.toml</code> &amp; CLI commands</summary>

```toml
default = "/path/to/your/personal/memory"

[vaults]
personal = "/path/to/your/personal/memory"
work = "/path/to/your/work/memory"
```

```bash
wiki-retrieval validate --wiki-root /path/to/memory
wiki-retrieval sync --wiki-root /path/to/memory
wiki-retrieval query --wiki-root /path/to/memory "deployment checklist"
wiki-retrieval backlinks --wiki-root /path/to/memory semantic/entities/you.md
wiki-retrieval status --wiki-root /path/to/memory
```

</details>

Need **remote Streamable HTTP + OAuth 2.0/PKCE** (`mneme-mcp-http`), a loopback local HTTP listener, or **optional cloud embeddings + reranking**? See [docs/remote-and-hybrid.md](docs/remote-and-hybrid.md).

---

## Development & Tests

```bash
uv run --with pytest --extra mcp pytest -q
```

---

## Part of the Krual Agent Stack

| Project | Role |
| --- | --- |
| [**Agent Yard**](https://github.com/Krual-T/agent-yard) | Self-hosted browser workspace for local & SSH Codex sessions |
| [**OpenRelay**](https://github.com/Krual-T/OpenRelay) | Remote coding-agent control surface over Feishu threads |
| **Mneme** *(this repo)* | Local-first Markdown + Git long-term memory via MCP |
| [**agent-rspill**](https://github.com/Krual-T/agent-rspill) | Rust output refinery & disk spiller that saves 70%+ agent context |
| [**Krual-Skills**](https://github.com/Krual-T/Krual-Skills) | 15 composable `SKILL.md` workflows for Antigravity & Codex |
