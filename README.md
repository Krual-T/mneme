# Mneme

**Mneme** is a deterministic, local-first Markdown memory system built on **OKF 0.3** (Open Knowledge Format). Markdown and YAML frontmatter remain the source of truth; the derived SQLite index under `.okf/` is rebuildable at any time.

This repository packages:
- **MCP Server (`mneme-mcp`)**: local `stdio` MCP server with zero-config XDG defaults, user-level multi-vault configuration, and MCP `roots/list` workspace discovery.
- **Remote HTTP MCP Server (`mneme-mcp-http`)**: standalone Streamable HTTP + OAuth 2.0/PKCE gateway for remote MCP clients (such as Web Gemini Custom Connectors) behind a reverse proxy or Cloudflare Tunnel, with zero extra dependencies.
- **CLI (`wiki-retrieval`, `mneme-context`)**: validation, indexing, deterministic search, backlinks, and context injection.
- **Dual-compatible Plugin (`plugin.json` + `.codex-plugin/plugin.json`)**: ships `mneme-mcp` together with the `skills/using-mneme` skill for both **Antigravity (AGY)** and **Codex**.

## Quick Start

Install `mneme-mcp` globally via `uv`:

```bash
uv tool install --editable '/path/to/mneme[mcp]'
```

### Antigravity (AGY)
Symlink this repository to `~/.gemini/config/plugins/mneme` and enable **mneme** in **Plugins**.

### Codex
Add to `~/.codex/config.toml` (or load this directory as a Codex plugin):

```toml
[mcp_servers.mneme]
command = "mneme-mcp"
args = []
```

## Memory Bundle Resolution (Zero-Config + Multi-Project)

When `--root` is omitted, `mneme-mcp` resolves the active OKF 0.3 bundle in standard priority order:

1. **Named `vault` argument** passed to a tool call (from `[vaults]` in `config.toml`)
2. **Explicit `--root <path>`** CLI flag
3. **`MNEME_MEMORY_DIR`** environment variable
4. **MCP client `roots/list`** — checks if the active workspace has `.mneme/` or an OKF 0.3 `memory/` directory
5. **Current working directory** — walks up from `cwd` looking for `.mneme/` or OKF 0.3 `memory/`
6. **User global config** (`$XDG_CONFIG_HOME/mneme/config.toml`, default `~/.config/mneme/config.toml`)
7. **XDG fallback** (`$XDG_DATA_HOME/mneme/memory`, default `~/.local/share/mneme/memory`, auto-initialized on first run)

Example `~/.config/mneme/config.toml`:

```toml
default = "/path/to/your/personal/memory"

[vaults]
personal = "/path/to/your/personal/memory"
work = "/path/to/your/work/memory"
```

## MCP Tools (Read-Only Retrieval & Validation)

`mneme-mcp` focuses purely on fast deterministic discovery, reading, backlinks, and OKF 0.3 validation. Writing or editing memory pages uses your host harness's native file tools directly on the returned `file_path`; the derived `.okf/` index auto-syncs incrementally on the next search or backlinks query.

- `mneme_info(vault=null)`: inspect the active bundle root path, resolution source, and configured vaults.
- `mneme_search(query, limit=3, scope="current", include_draft=false, vault=null)`: search `semantic/` and `episodic/` (or `archive/`), returning both bundle URIs and real `file_path` paths.
- `mneme_read_page(path, level="l2", vault=null)`: read a page (`l0` frontmatter, `l1` outline, `l2` full text) with its SHA-256 `revision` and real `file_path`.
- `mneme_backlinks(path, vault=null)`: list incoming references across the bundle.
- `mneme_validate(vault=null)`: validate OKF 0.3 frontmatter, links, and structure across the bundle.

## Development & Tests

```bash
uv run --with pytest --extra mcp pytest -q
```
