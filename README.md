# Mneme

**Mneme** is a deterministic, local-first Markdown memory system built on **OKF 0.3** (Open Knowledge Format). Markdown and YAML frontmatter remain the source of truth; the derived SQLite index under `.okf/` is rebuildable at any time.

This repository packages:
- **MCP Server (`mneme-mcp`)**: local `stdio` MCP server with zero-config XDG defaults, user-level multi-vault configuration, and MCP `roots/list` workspace discovery.
- **Remote HTTP MCP Server (`mneme-mcp-http`)**: standalone Streamable HTTP + OAuth 2.0/PKCE gateway for remote MCP clients (such as Web Gemini Custom Connectors) behind a reverse proxy or Cloudflare Tunnel, with zero extra dependencies.
- **CLI (`wiki-retrieval`, `mneme-context`)**: validation, indexing, deterministic search, backlinks, and context injection.
- **Dual-compatible Plugin (`plugin.json` + `plugins/mneme/.codex-plugin/plugin.json` + `.agents/plugins/marketplace.json`)**: ships `mneme-mcp` together with the `using-mneme` skill for both **Antigravity (AGY)** and **Codex**.

## Quick Start

Install `mneme-mcp` globally via `uv`:

```bash
uv tool install --editable '/path/to/mneme[mcp]'
```

### Antigravity (AGY)
Symlink this repository to `~/.gemini/config/plugins/mneme` and enable **mneme** in **Plugins**.

### Codex
Install the `mneme` plugin from this repository marketplace (provides `using-mneme`):

```bash
codex plugin marketplace add /path/to/mneme
codex plugin add mneme@mneme
```

And configure the MCP server in `~/.codex/config.toml` (either local `stdio` or a running local `mneme-mcp-http` listener):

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

`mneme-mcp` exposes five read-only tools. Memory pages remain Markdown and YAML source files. Editing uses the host harness file tools after `mneme_search` or `mneme_read` returns a path with `include_file_path=true`.

- `mneme_info(vault=null)` inspects the active bundle root, resolution source, and configured vaults.
- `mneme_search(queries=[], scope="all", sort_by=null, since=null, until=null, limit=8, include_draft=false, include_file_path=false, vault=null)` searches with 1–4 phrasings/bilingual variants for one intent (BM25F + RRF fusion + deduplication) or `[]` to list recent memories, returning `total_matched`, `truncated`, summaries, trust, staleness, and update age.
- `mneme_read(paths, mode="full", section=null, max_chars=12000, include_file_path=false, vault=null)` reads one to five pages as original Markdown, a heading outline, or a heading section.
- `mneme_graph(path, vault=null)` returns both incoming `backlinks` and outgoing `outbound` references with one-line excerpts.
- `mneme_validate(vault=null)` validates OKF 0.3 frontmatter, links, and bundle structure.

`mneme_search` and `mneme_read` omit local absolute paths by default. Set `include_file_path=true` when the host harness needs to edit a source file.

`mneme-mcp-http` keeps its OAuth-protected listener unchanged by default. To also expose a second, unauthenticated listener for clients on the same machine, set `MNEME_MCP_LOCAL_PORT` (or pass `--local-port`); it binds only to `127.0.0.1` and uses `/mneme/mcp` by default. Set `MNEME_MCP_LOCAL_PATH` (or `--local-path`) to change that route. The local listener rejects reverse-proxy forwarding headers and does not expose OAuth endpoints.

## Optional hybrid retrieval

BM25F remains the default. Add `[embedding]` to `config.toml` to enable the cloud embedding cache, and add `[rerank]` with `mode = "auto"` or `"always"` when a second-stage rerank is useful. `MNEME_EMBEDDING_ENABLED=0` and `MNEME_RERANK_MODE=off` restore lexical-only behavior.

```toml
[embedding]
enabled = true
provider = "dashscope" # or "openai"
model = "qwen3.7-text-embedding"
api_key_env = "MNEME_EMBEDDING_API_KEY"

[rerank]
mode = "auto" # off, auto, always
provider = "dashscope"
api_key_env = "MNEME_RERANK_API_KEY"
```

Build vectors outside the search hot path with `wiki-retrieval embed --wiki-root PATH`; `wiki-retrieval sync --embed` performs lexical sync followed by incremental vector embedding. `wiki-retrieval status` reports the read-only `vectors` summary. Search results can include `matched_section` for a long-document section and its score fields are `lexical`, `semantic`, and `rerank`.

## Development & Tests

```bash
uv run --with pytest --extra mcp pytest -q
```
