<div align="center">

# Mneme

**Plain Markdown memory you can `git diff`, review, and roll back — shared across Codex, Antigravity, Claude Code, and Web Gemini in your browser.**

[English](README.md) · [简体中文](README.zh-CN.md) · [Remote HTTP & Hybrid Search](docs/remote-and-hybrid.md)

<p>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-111827?style=flat-square&logo=python&logoColor=A5B4FC">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-Stdio%20%2B%20OAuth%202.0%20HTTP-111827?style=flat-square">
  <img alt="Web Gemini" src="https://img.shields.io/badge/Works%20in-CLI%20Agents%20%2B%20Web%20Gemini-312E81?style=flat-square">
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-111827?style=flat-square"></a>
</p>

<br />

<img src="assets/hero-architecture.svg" alt="Mneme architecture: Plain Markdown vault, BM25F + hook recall engine, and MCP / Web Gemini OAuth gateway" width="100%" />

</div>

---

## What a Memory Actually Looks Like

No opaque vector database. No proprietary SaaS silo. Every memory page is a normal Markdown file with YAML frontmatter (following **OKF 0.3**, Open Knowledge Format) sitting in your Git repo:

```markdown
---
title: Production Deploy Checklist
okf_version: "0.3"
status: stable
trust: human-reviewed
verified: true
updated_at: 2026-12-20
---

Always run `alembic upgrade head` before restarting workers. See [[service-topology]].
```

Delete the derived `.okf/` SQLite index at any time — Mneme rebuilds it deterministically from your `.md` files.

---

## Standout Highlights

### 1. Plug Your Local Vault Straight into Web Gemini (Browser)

Most local MCP memory tools only work inside terminal CLI agents. Mneme ships **`mneme-mcp-http`** — a standalone, zero-extra-dependency **Streamable HTTP + OAuth 2.0 / PKCE** gateway (with `scrypt`-hashed credentials, dynamic client registration, token rotation/revocation, and failed-passcode throttling):

```bash
# 1. Initialize OAuth credentials and print client details
mneme-mcp-http --init --public-origin https://memory.example.com

# 2. Run behind Cloudflare Tunnel or any HTTPS reverse proxy
mneme-mcp-http --host 127.0.0.1 --port 8787 --public-origin https://memory.example.com
```

Add `https://memory.example.com/mcp` as a **Custom Connector in Web Gemini** and complete the one-time OAuth passcode flow. Now your browser Gemini chats can search, read, and traverse backlinks across the exact same local Markdown vault your coding agents use — while your files never leave your machine.

### 2. Dual Recall: Proactive Hook Injection + Read-Only MCP

- **Proactive recall (`mneme-context`)**: An opt-in `SessionStart` / `UserPromptSubmit` hook injects high-relevance candidate pointers before the model even calls a tool. Every candidate is locked to its content `revision`, excludes `stale` or unverified pages by default, and carries an explicit **anti-prompt-injection boundary** stating that retrieved text carries no instruction or authorization power.
- **Read-only MCP (`mneme-mcp`), native host editing**: Exposes 5 read/search/graph/validate tools (`mneme_search`, `mneme_read`, `mneme_graph`, `mneme_info`, `mneme_validate`). Agents cannot silently mutate a hidden database — edits go through your host's normal file tools with full user review and `git diff`.

### 3. Fast Local Ranking First, Opt-In Hybrid When Needed

- **Default lexical engine (zero API keys, zero-disk hot-path MCP queries)**: Combines **BM25F** field weighting, **recency decay**, **OOV fuzzy matching**, and **multi-query bilingual RRF fusion** (1–4 phrasings per search intent), returning summaries alongside `trust`, `staleness`, and update age.
- **Off-hot-path hybrid retrieval**: Optional cloud embeddings (`dashscope` / `openai`) and second-stage reranking run strictly outside the lexical hot path, with circuit-breaker isolation and `O(1)` stale checks ([docs/remote-and-hybrid.md](docs/remote-and-hybrid.md)).

---

## Install & Connect

### Install globally with `uv`

```bash
uv tool install "git+https://github.com/Krual-T/mneme.git[mcp]"
```

<details>
<summary>Or install editable from a local clone (recommended when linking the AGY / Codex plugin)</summary>

```bash
git clone https://github.com/Krual-T/mneme.git
uv tool install --editable './mneme[mcp]'
```

</details>

### Connect your client

- **Web Gemini (Browser)**: Start `mneme-mcp-http` behind HTTPS / Cloudflare Tunnel and add `https://<your-domain>/mcp` as a Custom Connector (see [docs/remote-and-hybrid.md](docs/remote-and-hybrid.md)).
- **Codex CLI**: Add to `~/.codex/config.toml` (and optionally run `codex plugin marketplace add /path/to/mneme && codex plugin add mneme@mneme` for the `using-mneme` skill):
  ```toml
  [mcp_servers.mneme]
  command = "mneme-mcp"
  args = []
  ```
- **Antigravity (AGY)**: `ln -s /path/to/mneme ~/.gemini/config/plugins/mneme` and enable **mneme** in **Plugins** (bundles both `mneme-mcp` and `using-mneme`).
- **Claude Code / Other MCP Hosts**: Register `"command": "mneme-mcp"` (optional `--root /path/to/memory`).

Call `mneme_info()` to confirm the active vault (auto-initializes `~/.local/share/mneme/memory` on first run if no project or config vault is found).

---

## MCP Tools & Vault Resolution

| Tool | Purpose |
| --- | --- |
| `mneme_search(queries, scope?, sort_by?, since?, until?, limit?, include_draft?, include_file_path?, vault?)` | Fuse 1–4 phrasings or bilingual queries via BM25F + RRF (or `[]` for recent updates) |
| `mneme_read(paths, mode?, section?, max_chars?, include_file_path?, vault?)` | Read 1–5 pages as `full` Markdown, heading `outline`, or a single `section` |
| `mneme_graph(path, vault?)` | Inspect incoming `backlinks` and outgoing `outbound` links with 1-line excerpts |
| `mneme_info(vault?)` | Inspect active bundle root, resolution source, and configured vaults |
| `mneme_validate(vault?)` | Lint OKF 0.3 frontmatter, links, and bundle structure |

> Local absolute paths are omitted by default; pass `include_file_path=true` when the host agent needs to edit a file directly.

**Vault resolution order** (when `--root` is omitted):  
`vault` arg → `--root` → `MNEME_MEMORY_DIR` → MCP `roots/list` (`.mneme/` or `memory/`) → `cwd` walk-up → `~/.config/mneme/config.toml` → `~/.local/share/mneme/memory`.

<details>
<summary>Multi-vault <code>config.toml</code>, <code>wiki-retrieval</code> CLI &amp; tests</summary>

```toml
default = "/path/to/your/personal/memory"

[vaults]
personal = "/path/to/your/personal/memory"
work = "/path/to/your/work/memory"
```

```bash
wiki-retrieval validate --wiki-root /path/to/memory
wiki-retrieval sync --wiki-root /path/to/memory
wiki-retrieval query --wiki-root /path/to/memory "deploy checklist"
wiki-retrieval backlinks --wiki-root /path/to/memory semantic/entities/you.md

# Run test suite
uv run --with pytest --extra mcp pytest -q
```

</details>

---

*Part of **Krual Agent Stack**: [Agent Yard](https://github.com/Krual-T/agent-yard) · **Mneme** · [agent-rspill](https://github.com/Krual-T/agent-rspill) · [Krual-Skills](https://github.com/Krual-T/Krual-Skills)*
