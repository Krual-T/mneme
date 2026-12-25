# Remote HTTP Gateway & Optional Hybrid Retrieval

This guide covers two opt-in capabilities built into Mneme:
1. **`mneme-mcp-http`**: exposing your local Markdown memory vault over Streamable HTTP with OAuth 2.0 / PKCE.
2. **Optional hybrid retrieval**: adding off-hot-path cloud embeddings and second-stage reranking on top of default BM25F search.

---

## 1. Remote Streamable HTTP + OAuth 2.0 Gateway (`mneme-mcp-http`)

`mneme-mcp-http` has zero extra runtime dependencies beyond the `[mcp]` extra and is designed to sit behind an HTTPS reverse proxy or Cloudflare Tunnel for remote MCP clients (such as Web Gemini Custom Connectors).

### Initialize OAuth credentials

```bash
mneme-mcp-http --init --public-origin https://memory.example.com
```

Credential management flags:
- `--status`: print non-secret OAuth status
- `--rotate-client`: rotate static `client_id` and `client_secret`
- `--rotate-passcode`: rotate owner passcode
- `--revoke-all`: revoke all active access and refresh tokens

OAuth state defaults to `$XDG_DATA_HOME/mneme/mneme-mcp-oauth.json` (override with `--state`).

### Optional unauthenticated local listener

`mneme-mcp-http` keeps its OAuth-protected listener unchanged by default. To also expose a second, unauthenticated listener exclusively for clients on the same machine, set `MNEME_MCP_LOCAL_PORT` (or pass `--local-port`):

- Binds strictly to `127.0.0.1`
- Serves `/mneme/mcp` by default (override with `MNEME_MCP_LOCAL_PATH` or `--local-path`)
- Rejects reverse-proxy forwarding headers and does not expose OAuth endpoints

---

## 2. Optional Hybrid Retrieval (Embeddings + Rerank)

BM25F lexical retrieval remains the default with zero network calls.

To enable the optional cloud embedding cache and second-stage reranking, install the `[vector]` extra (`numpy>=1.26`) and add `[embedding]` / `[rerank]` sections to `~/.config/mneme/config.toml`:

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

### Runtime behavior & override flags

- Search results can include `matched_section` for long-document sections and expose separate `lexical`, `semantic`, and `rerank` score fields.
- Set `MNEME_EMBEDDING_ENABLED=0` and `MNEME_RERANK_MODE=off` to restore pure lexical BM25F behavior without editing `config.toml`.
