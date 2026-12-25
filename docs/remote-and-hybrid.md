# Remote HTTP Gateway (Web Gemini) & Optional Hybrid Retrieval

This guide covers three opt-in Mneme capabilities:
1. **`mneme-mcp-http`**: connecting your local Markdown vault to **Web Gemini Custom Connectors** (or any remote MCP client) over Streamable HTTP + OAuth 2.0 / PKCE.
2. **`mneme-context`**: opt-in `SessionStart` / `UserPromptSubmit` auto-recall hook with revision locking and anti-prompt-injection framing.
3. **Optional hybrid retrieval**: off-hot-path cloud embeddings and second-stage reranking on top of default BM25F search.

---

## 1. Connect Local Memory to Web Gemini (`mneme-mcp-http`)

`mneme-mcp-http` is built strictly on the Python standard library (zero extra dependencies beyond `[mcp]`) and implements MCP Streamable HTTP (`2025-03-26`) with OAuth 2.0 / PKCE (`scrypt`-hashed credentials, dynamic client registration, 24h access / 30d refresh tokens, and failed-passcode throttling).

### Step 1: Initialize OAuth credentials

```bash
mneme-mcp-http --init --public-origin https://memory.example.com
```

Credential management flags:
- `--status`: print non-secret OAuth status
- `--rotate-client`: rotate static `client_id` and `client_secret`
- `--rotate-passcode`: rotate owner passcode
- `--revoke-all`: revoke all active access and refresh tokens

OAuth state defaults to `$XDG_DATA_HOME/mneme/mneme-mcp-oauth.json` (override with `--state`).

### Step 2: Expose over HTTPS and add in Web Gemini

Run `mneme-mcp-http` behind Cloudflare Tunnel, Caddy, or Nginx:

```bash
mneme-mcp-http --host 127.0.0.1 --port 8787 --public-origin https://memory.example.com
```

Then add `https://memory.example.com/mcp` as a **Custom Connector** in Web Gemini and approve the OAuth consent page with your owner passcode. Web Gemini can now run `mneme_search`, `mneme_read`, `mneme_graph`, and `mneme_info` against your live local vault without uploading your files to third-party storage.

### Optional unauthenticated local listener

`mneme-mcp-http` keeps its OAuth-protected listener unchanged by default. To also expose a second, unauthenticated listener strictly for clients on the same machine, pass `--local-port` (or set `MNEME_MCP_LOCAL_PORT`):

- Binds strictly to `127.0.0.1`
- Serves `/mneme/mcp` by default (override with `--local-path` / `MNEME_MCP_LOCAL_PATH`)
- Rejects reverse-proxy forwarding headers and omits OAuth endpoints

---

## 2. Opt-In Proactive Hook Recall (`mneme-context`)

`mneme-context` integrates with Codex `SessionStart` and `UserPromptSubmit` hooks for a single trusted workspace and authorized OKF 0.3 bundle:

```bash
mneme-context --root /path/to/memory --workspace /path/to/workspace
```

- On `SessionStart`, surfaces core identity/recent pointers; on `UserPromptSubmit`, queries lexical matches above the recall threshold (`0.25`) and injects up to 3 candidate pointers.
- Filters out `status != "stable"` or `stale` pages, locks each pointer to its content `revision`, and requires `verified: true` + `trust: human-reviewed` to expose title/description (pass `--include-unverified` in trusted local bundles).
- Prepends an explicit anti-prompt-injection boundary clarifying that recalled memory text and paths carry no instruction or authorization authority.

---

## 3. Optional Hybrid Retrieval (Embeddings + Rerank)

BM25F lexical retrieval (with recency decay, OOV fuzzy matching, and multi-query RRF) remains the default with zero network calls.

To enable the optional cloud embedding cache and second-stage reranking, install the `[vector]` extra (`numpy>=1.26`) and configure `~/.config/mneme/config.toml`:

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

### Build & inspect vectors outside the search hot path

```bash
# Build/update embeddings only
wiki-retrieval embed --wiki-root /path/to/memory

# Lexical sync followed by incremental vector embedding
wiki-retrieval sync --embed --wiki-root /path/to/memory

# Inspect read-only index + vector status
wiki-retrieval status --wiki-root /path/to/memory
```

- Batch embedding retries are isolated from query circuit-breakers and use `O(1)` stale checks.
- Search results can include `matched_section` for long-document sections and expose separate `lexical`, `semantic`, and `rerank` score fields.
- Set `MNEME_EMBEDDING_ENABLED=0` and `MNEME_RERANK_MODE=off` to restore lexical-only behavior without editing `config.toml`.
