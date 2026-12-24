"""Standalone Streamable HTTP + OAuth 2.0 MCP gateway for Mneme."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from . import core
from .mcp_server import (
    MCP_TOOL_DEFINITIONS,
    _validate_bundle,
    _xdg_data_home,
    graph_bundle,
    load_user_config,
    read_bundle,
    resolve_root_info,
    search_bundle,
)
from .okf03 import uri

PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "mneme", "version": "1.0.0"}
DEFAULT_SCOPE = "mneme:mcp"
ACCESS_TOKEN_TTL_S = 24 * 60 * 60
REFRESH_TOKEN_TTL_S = 30 * 24 * 60 * 60
AUTH_CODE_TTL_S = 60
PENDING_CONSENT_TTL_S = 5 * 60
MAX_DYNAMIC_CLIENTS = 32
MAX_TOKENS = 64
MAX_OAUTH_BODY_BYTES = 64 * 1024
MAX_MCP_BODY_BYTES = 4 * 1024 * 1024
FAILED_PASSCODE_WINDOW_S = 15 * 60
MAX_FAILED_PASSCODES = 5

MNEME_TOOLS = MCP_TOOL_DEFINITIONS


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sha256_b64url(value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _hash_secret(secret: str) -> dict[str, str]:
    salt = secrets.token_hex(16)
    derived = hashlib.scrypt(secret.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1, dklen=32)
    return {"salt": salt, "hash": derived.hex()}


def _verify_secret(secret: str, record: dict[str, str]) -> bool:
    try:
        derived = hashlib.scrypt(
            secret.encode("utf-8"),
            salt=record["salt"].encode("utf-8"),
            n=16384,
            r=8,
            p=1,
            dklen=32,
        )
        expected = bytes.fromhex(record["hash"])
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


def _generate_token(num_bytes: int = 32) -> str:
    return secrets.token_urlsafe(num_bytes)


def _generate_client_id(prefix: str = "mneme_") -> str:
    return prefix + secrets.token_hex(12)


def _normalize_mcp_path(raw: str | None) -> str:
    trimmed = (raw or "/mcp").strip()
    if not trimmed or trimmed == "/":
        return "/mcp"
    with_slash = trimmed if trimmed.startswith("/") else "/" + trimmed
    return with_slash[:-1] if len(with_slash) > 1 and with_slash.endswith("/") else with_slash


def _is_allowed_redirect_uri(raw: str) -> bool:
    try:
        parsed = urlparse(raw)
        if parsed.scheme == "https" and parsed.netloc:
            return True
        if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
            return True
        return False
    except Exception:
        return False


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    resolved = state_path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_path = resolved.with_name(f"{resolved.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
            fh.write("\n")
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    os.replace(tmp_path, resolved)


def default_state_path() -> Path:
    env_path = os.environ.get("MNEME_MCP_OAUTH_STATE", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()
    return (_xdg_data_home() / "mneme" / "mneme-mcp-oauth.json").resolve()


def load_or_init_oauth_state(
    state_path: Path,
    initial_passcode: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    resolved = state_path.expanduser().resolve()
    if resolved.is_file():
        parsed = json.loads(resolved.read_text(encoding="utf-8"))
        if isinstance(parsed, dict) and parsed.get("version") == 1 and parsed.get("staticClient") and parsed.get("ownerPasscode"):
            parsed.setdefault("dynamicClients", [])
            parsed.setdefault("tokens", [])
            return parsed, {"clientId": parsed["staticClient"]["clientId"], "created": False}

    client_id = _generate_client_id("mneme_")
    client_secret = _generate_token(32)
    owner_passcode = (initial_passcode or "").strip() or _generate_token(18)
    now = int(time.time())
    state: dict[str, Any] = {
        "version": 1,
        "staticClient": {
            "clientId": client_id,
            "clientSecret": _hash_secret(client_secret),
            "clientName": "Mneme Remote Client",
            "createdAt": now,
        },
        "ownerPasscode": _hash_secret(owner_passcode),
        "dynamicClients": [],
        "tokens": [],
    }
    _save_state(resolved, state)
    return state, {
        "clientId": client_id,
        "clientSecret": client_secret,
        "ownerPasscode": owner_passcode,
        "created": True,
    }


def rotate_static_client(state_path: Path) -> dict[str, str]:
    state, _ = load_or_init_oauth_state(state_path)
    client_id = _generate_client_id("mneme_")
    client_secret = _generate_token(32)
    state["staticClient"] = {
        "clientId": client_id,
        "clientSecret": _hash_secret(client_secret),
        "clientName": "Mneme Remote Client",
        "createdAt": int(time.time()),
    }
    _save_state(state_path, state)
    return {"clientId": client_id, "clientSecret": client_secret}


def rotate_owner_passcode(state_path: Path, explicit_passcode: str | None = None) -> str:
    state, _ = load_or_init_oauth_state(state_path)
    passcode = (explicit_passcode or "").strip() or _generate_token(18)
    state["ownerPasscode"] = _hash_secret(passcode)
    _save_state(state_path, state)
    return passcode


def revoke_all_tokens(state_path: Path) -> int:
    state, _ = load_or_init_oauth_state(state_path)
    count = len(state.get("tokens", []))
    state["tokens"] = []
    _save_state(state_path, state)
    return count


def _render_consent_page(pending: dict[str, Any], error_message: str | None = None) -> str:
    parsed = urlparse(pending["redirectUri"])
    redirect_origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else pending["redirectUri"]
    err_block = f'<div class="err">{html.escape(error_message)}</div>' if error_message else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Authorize Mneme MCP</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: system-ui, -apple-system, sans-serif; margin: 0; min-height: 100vh; display: grid; place-items: center; background: #0f1115; color: #eceef2; padding: 20px; }}
  .card {{ width: 100%; max-width: 440px; background: #181c24; border: 1px solid #2b3140; border-radius: 14px; padding: 24px; box-shadow: 0 12px 32px rgba(0,0,0,.35); }}
  h1 {{ margin: 0 0 8px; font-size: 20px; }}
  p {{ margin: 0 0 16px; color: #aeb6c7; font-size: 14px; line-height: 1.5; }}
  .meta {{ background: #11141b; border: 1px solid #262c3a; border-radius: 10px; padding: 12px 14px; margin-bottom: 16px; font-size: 13px; }}
  .row {{ margin: 6px 0; word-break: break-all; }}
  .label {{ color: #8c95a8; display: block; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; }}
  .warn {{ background: #1c2432; border: 1px solid #355078; color: #cfe2ff; border-radius: 10px; padding: 10px 12px; font-size: 13px; margin-bottom: 16px; line-height: 1.45; }}
  .err {{ background: #34181c; border: 1px solid #8a2c38; color: #ffb8c0; border-radius: 10px; padding: 10px 12px; font-size: 13px; margin-bottom: 16px; }}
  label.field {{ display: block; font-size: 13px; margin-bottom: 6px; color: #d5dae5; }}
  input[type="password"] {{ width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 8px; border: 1px solid #394256; background: #0f1218; color: #fff; font-size: 14px; margin-bottom: 16px; }}
  .actions {{ display: flex; gap: 10px; }}
  button {{ flex: 1; padding: 10px 14px; border-radius: 8px; border: 0; font-size: 14px; font-weight: 600; cursor: pointer; }}
  .approve {{ background: #3b82f6; color: #fff; }}
  .deny {{ background: #2a3140; color: #d5dae5; }}
</style>
</head>
<body>
  <div class="card">
    <h1>Authorize Mneme MCP</h1>
    <p>An external client is requesting read-only access to your Mneme memory bundle.</p>
    <div class="meta">
      <div class="row"><span class="label">Client</span>{html.escape(pending["clientName"])} ({html.escape(pending["clientId"])})</div>
      <div class="row"><span class="label">Redirect Origin</span>{html.escape(redirect_origin)}</div>
      <div class="row"><span class="label">Redirect URI</span>{html.escape(pending["redirectUri"])}</div>
      <div class="row"><span class="label">Scope</span>{html.escape(pending["scope"])}</div>
    </div>
    <div class="warn">Approving allows this client to search and read pages from your configured Mneme memory vaults (read-only).</div>
    {err_block}
    <form method="POST" action="/oauth/authorize">
      <input type="hidden" name="request_id" value="{html.escape(pending["id"])}">
      <label class="field" for="passcode">Owner Passcode</label>
      <input id="passcode" name="passcode" type="password" autocomplete="current-password" placeholder="Enter your Mneme MCP owner passcode" required autofocus>
      <div class="actions">
        <button class="deny" type="submit" name="decision" value="deny" formnovalidate>Deny</button>
        <button class="approve" type="submit" name="decision" value="approve">Approve</button>
      </div>
    </form>
  </div>
</body>
</html>"""


def _execute_mneme_tool(
    name: str,
    arguments: dict[str, Any],
    fixed_root: Path | None,
) -> dict[str, Any]:
    vault = arguments.get("vault")
    if vault is not None and not isinstance(vault, str):
        raise ValueError("vault must be a string or null")
    info = resolve_root_info(fixed_root, vault=vault)
    target = _validate_bundle(info.path)

    if name == "mneme_info":
        cfg = load_user_config()
        return {
            "root": str(info.path),
            "source": info.source,
            "vault": info.vault,
            "configured_vaults": sorted(cfg.vaults),
        }
    if name == "mneme_search":
        return search_bundle(
            target,
            queries=arguments.get("queries"),
            scope=arguments.get("scope", "all"),
            sort_by=arguments.get("sort_by"),
            since=arguments.get("since"),
            until=arguments.get("until"),
            limit=arguments.get("limit", 8),
            include_draft=arguments.get("include_draft", False),
            include_file_path=arguments.get("include_file_path", False),
        )
    if name == "mneme_read":
        return read_bundle(
            target,
            paths=arguments.get("paths"),
            mode=arguments.get("mode", "full"),
            section=arguments.get("section"),
            max_chars=arguments.get("max_chars", 12000),
            include_file_path=arguments.get("include_file_path", False),
        )
    if name == "mneme_graph":
        path_arg = arguments.get("path")
        if not isinstance(path_arg, str) or not path_arg.strip():
            raise ValueError("path is required")
        return graph_bundle(target, path_arg)
    if name == "mneme_validate":
        return core.validate_wiki(target)
    raise KeyError(f"Unknown tool: {name}")


class _OAuthMcpContext:
    def __init__(
        self,
        *,
        state_path: Path,
        mcp_path: str,
        public_origin: str | None,
        fixed_root: Path | None,
        initial_passcode: str | None = None,
        quiet: bool = False,
    ) -> None:
        self.state_path = state_path.expanduser().resolve()
        self.mcp_path = _normalize_mcp_path(mcp_path)
        self.public_origin = public_origin.strip().rstrip("/") if public_origin and public_origin.strip() else None
        self.fixed_root = fixed_root
        self.quiet = quiet
        self.lock = threading.Lock()
        self.state, self.credentials = load_or_init_oauth_state(self.state_path, initial_passcode)
        self.pending_consents: dict[str, dict[str, Any]] = {}
        self.auth_codes: dict[str, dict[str, Any]] = {}
        self.sessions: set[str] = set()
        self.failed_passcode_ts: list[float] = []
        self.sse_stop = threading.Event()

    def prune(self) -> None:
        now = time.time()
        for key in [k for k, v in self.pending_consents.items() if v["expiresAt"] <= now]:
            del self.pending_consents[key]
        for key in [k for k, v in self.auth_codes.items() if v["expiresAt"] <= now]:
            del self.auth_codes[key]
        tokens = self.state.get("tokens", [])
        kept = [t for t in tokens if t["refreshExpiresAt"] > now]
        if len(kept) != len(tokens):
            self.state["tokens"] = kept
            _save_state(self.state_path, self.state)

    def find_client(self, client_id: str) -> tuple[str, dict[str, Any]] | None:
        static = self.state["staticClient"]
        if static["clientId"] == client_id:
            return "static", static
        for dyn in self.state.get("dynamicClients", []):
            if dyn["clientId"] == client_id:
                return "dynamic", dyn
        return None

    def verify_bearer(self, auth_header: str | None) -> dict[str, Any] | None:
        if not auth_header or not auth_header.startswith("Bearer "):
            return None
        token = auth_header[7:].strip()
        if not token:
            return None
        digest = _sha256_hex(token)
        now = time.time()
        for record in self.state.get("tokens", []):
            if record["accessExpiresAt"] > now and hmac.compare_digest(record["accessHash"], digest):
                return record
        return None

    def issue_token_pair(self, client_id: str, scope: str) -> dict[str, Any]:
        now = int(time.time())
        access_token = _generate_token(32)
        refresh_token = _generate_token(32)
        record = {
            "id": secrets.token_hex(8),
            "clientId": client_id,
            "scope": scope,
            "accessHash": _sha256_hex(access_token),
            "refreshHash": _sha256_hex(refresh_token),
            "accessExpiresAt": now + ACCESS_TOKEN_TTL_S,
            "refreshExpiresAt": now + REFRESH_TOKEN_TTL_S,
            "createdAt": now,
        }
        tokens = self.state.setdefault("tokens", [])
        tokens.append(record)
        if len(tokens) > MAX_TOKENS:
            self.state["tokens"] = tokens[-MAX_TOKENS:]
        _save_state(self.state_path, self.state)
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_S,
            "scope": scope,
        }

    def handle_jsonrpc(self, msg: dict[str, Any], session_ref: dict[str, str | None]) -> dict[str, Any] | None:
        has_id = "id" in msg and msg["id"] is not None
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if method == "initialize":
            requested = params.get("protocolVersion")
            proto = requested if isinstance(requested, str) and requested else PROTOCOL_VERSION
            new_sid = _generate_token(16)
            with self.lock:
                self.sessions.add(new_sid)
            session_ref["value"] = new_sid
            return {
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method in ("notifications/initialized", "notifications/cancelled") or not has_id:
            return None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg["id"], "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": MNEME_TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            if not isinstance(tool_name, str) or not tool_name:
                return {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {"content": [{"type": "text", "text": "Missing tool name"}], "isError": True},
                }
            try:
                output = _execute_mneme_tool(tool_name, arguments, self.fixed_root)
                return {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}],
                        "structuredContent": output,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True},
                }

        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _parse_basic_auth(header: str | None) -> tuple[str, str] | None:
    if not header or not header.startswith("Basic "):
        return None
    try:
        decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
        cid, csec = decoded.split(":", 1)
        return cid, csec
    except Exception:
        return None


def _append_query(base_url: str, extra: dict[str, str]) -> str:
    parsed = urlparse(base_url)
    existing = parse_qs(parsed.query, keep_blank_values=True)
    flat: list[tuple[str, str]] = []
    for k, vals in existing.items():
        for v in vals:
            flat.append((k, v))
    for k, v in extra.items():
        flat.append((k, v))
    return urlunparse(parsed._replace(query=urlencode(flat)))


@dataclass
class MnemeHttpServerHandle:
    server: ThreadingHTTPServer
    thread: threading.Thread
    host: str
    port: int
    mcp_path: str
    state_path: Path
    credentials: dict[str, Any]
    _ctx: _OAuthMcpContext = field(repr=False)
    local_port: int | None = None
    local_mcp_path: str | None = None
    local_server: ThreadingHTTPServer | None = None
    local_thread: threading.Thread | None = None

    def close(self) -> None:
        try:
            from .vector import cancel_background_embeds
            cancel_background_embeds()
        except Exception:
            pass
        self._ctx.sse_stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        if self.local_server is not None:
            self.local_server.shutdown()
            self.local_server.server_close()
        if self.local_thread is not None:
            self.local_thread.join(timeout=5)


def start_mneme_http_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8789,
    state_path: Path | None = None,
    public_origin: str | None = None,
    mcp_path: str = "/mcp",
    local_port: int | None = None,
    local_path: str = "/mneme/mcp",
    root: Path | None = None,
    initial_passcode: str | None = None,
    quiet: bool = False,
) -> MnemeHttpServerHandle:
    fixed_root = _validate_bundle(root.expanduser().resolve(strict=True)) if root is not None else None
    resolved_state = (state_path or default_state_path()).expanduser().resolve()
    ctx = _OAuthMcpContext(
        state_path=resolved_state,
        mcp_path=mcp_path,
        public_origin=public_origin,
        fixed_root=fixed_root,
        initial_passcode=initial_passcode,
        quiet=quiet,
    )
    local_mcp_path = _normalize_mcp_path(local_path)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _log_http(self, status: int, path: str) -> None:
            if ctx.quiet or os.environ.get("MNEME_MCP_HTTP_QUIET") == "1":
                return
            print(json.dumps({"event": "http", "method": self.command, "path": path, "status": status}), flush=True)

        def _origin(self) -> str:
            if ctx.public_origin:
                return ctx.public_origin
            fwd_proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
            fwd_host = (self.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
            host_hdr = fwd_host or self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"
            proto = fwd_proto or ("https" if host_hdr.endswith(".ts.net") or ".ts.net:" in host_hdr else "http")
            return f"{proto}://{host_hdr}"

        def _common_headers(self) -> None:
            self.send_header("Cache-Control", "no-store")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version")
            self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id, WWW-Authenticate")

        def _send_json(self, status: int, body: Any, extra: dict[str, str] | None = None, *, head_only: bool = False) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._common_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            self.end_headers()
            if not head_only:
                self.wfile.write(raw)
            self._log_http(status, urlparse(self.path).path)

        def _send_html(self, status: int, markup: str) -> None:
            raw = markup.encode("utf-8")
            self.send_response(status)
            self._common_headers()
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            self._log_http(status, urlparse(self.path).path)

        def _send_empty(self, status: int, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self._common_headers()
            self.send_header("Content-Length", "0")
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            self.end_headers()
            self._log_http(status, urlparse(self.path).path)

        def _send_sse(self) -> None:
            self.close_connection = True
            self.send_response(200)
            self._common_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                self.wfile.write(b": ok\n\n")
                self.wfile.flush()
                while not ctx.sse_stop.wait(15):
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            self._log_http(200, urlparse(self.path).path)

        def _handle_mcp_post(self) -> None:
            try:
                payload = json.loads(self._read_body(MAX_MCP_BODY_BYTES).decode("utf-8"))
            except Exception:
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                return

            session_ref: dict[str, str | None] = {"value": self.headers.get("Mcp-Session-Id")}
            if isinstance(payload, list):
                results = [
                    r
                    for item in payload
                    if isinstance(item, dict) and (r := ctx.handle_jsonrpc(item, session_ref)) is not None
                ]
                extra = {"Mcp-Session-Id": session_ref["value"]} if session_ref["value"] else None
                if not results:
                    self._send_empty(202, extra)
                else:
                    self._send_json(200, results, extra)
                return

            if not isinstance(payload, dict):
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                return
            result = ctx.handle_jsonrpc(payload, session_ref)
            extra = {"Mcp-Session-Id": session_ref["value"]} if session_ref["value"] else None
            if result is None:
                self._send_empty(202, extra)
            else:
                self._send_json(200, result, extra)

        def _handle_mcp_delete(self) -> None:
            sid = self.headers.get("Mcp-Session-Id")
            if sid:
                with ctx.lock:
                    ctx.sessions.discard(sid)
            self._send_empty(204)

        def _read_body(self, max_bytes: int) -> bytes:
            length = int(self.headers.get("Content-Length") or "0")
            if length > max_bytes:
                raise ValueError("Request body too large.")
            return self.rfile.read(length) if length > 0 else b""

        def _authenticate_client(self, params: dict[str, str]) -> tuple[bool, str, bool, str]:
            basic = _parse_basic_auth(self.headers.get("Authorization"))
            client_id = (basic[0] if basic else params.get("client_id", "")).strip()
            client_secret = basic[1] if basic else params.get("client_secret")
            if not client_id:
                return False, "invalid_client", False, "Missing client_id."
            found = ctx.find_client(client_id)
            if not found:
                return False, "invalid_client", False, "Unknown client_id."
            kind, client = found
            if kind == "static" or client.get("clientSecret"):
                if not client_secret or not _verify_secret(client_secret, client["clientSecret"]):
                    return False, "invalid_client", False, "Invalid client credentials."
                return True, client_id, True, ""
            return True, client_id, False, ""

        def do_OPTIONS(self) -> None:
            self._send_empty(HTTPStatus.NO_CONTENT)

        def do_HEAD(self) -> None:
            self._dispatch(head_only=True)

        def do_GET(self) -> None:
            self._dispatch(head_only=False)

        def do_POST(self) -> None:
            self._dispatch(head_only=False)

        def do_DELETE(self) -> None:
            self._dispatch(head_only=False)

        def _dispatch(self, *, head_only: bool) -> None:
            with ctx.lock:
                ctx.prune()
            parsed = urlparse(self.path)
            path = parsed.path
            query = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items() if v}
            origin = self._origin()
            method = self.command

            if path == "/health" and method in ("GET", "HEAD"):
                self._send_json(200, {"ok": True, "mcpPath": ctx.mcp_path, "service": "mneme-mcp-http"}, head_only=head_only)
                return

            if method in ("GET", "HEAD") and path in (
                "/.well-known/oauth-protected-resource",
                f"/.well-known/oauth-protected-resource{ctx.mcp_path}",
            ):
                self._send_json(
                    200,
                    {
                        "resource": f"{origin}{ctx.mcp_path}",
                        "authorization_servers": [origin],
                        "bearer_methods_supported": ["header"],
                        "scopes_supported": [DEFAULT_SCOPE],
                    },
                    head_only=head_only,
                )
                return

            if method in ("GET", "HEAD") and path in (
                "/.well-known/oauth-authorization-server",
                "/.well-known/openid-configuration",
                f"/.well-known/oauth-authorization-server{ctx.mcp_path}",
                f"/.well-known/openid-configuration{ctx.mcp_path}",
            ):
                self._send_json(
                    200,
                    {
                        "issuer": origin,
                        "authorization_endpoint": f"{origin}/oauth/authorize",
                        "token_endpoint": f"{origin}/oauth/token",
                        "registration_endpoint": f"{origin}/oauth/register",
                        "revocation_endpoint": f"{origin}/oauth/revoke",
                        "response_types_supported": ["code"],
                        "response_modes_supported": ["query"],
                        "grant_types_supported": ["authorization_code", "refresh_token"],
                        "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic", "none"],
                        "code_challenge_methods_supported": ["S256"],
                        "scopes_supported": [DEFAULT_SCOPE],
                    },
                    head_only=head_only,
                )
                return

            if path == "/oauth/register" and method == "POST":
                try:
                    body = json.loads(self._read_body(MAX_OAUTH_BODY_BYTES).decode("utf-8"))
                except Exception:
                    self._send_json(400, {"error": "invalid_client_metadata", "error_description": "Invalid JSON body."})
                    return
                raw_uris = body.get("redirect_uris") if isinstance(body, dict) else None
                redirect_uris = [u for u in raw_uris if isinstance(u, str) and _is_allowed_redirect_uri(u)] if isinstance(raw_uris, list) else []
                if not redirect_uris:
                    self._send_json(400, {"error": "invalid_redirect_uri", "error_description": "At least one valid https redirect_uri is required."})
                    return
                raw_name = body.get("client_name")
                client_name = raw_name.strip()[:120] if isinstance(raw_name, str) and raw_name.strip() else "Dynamic MCP Client"
                req_auth = body.get("token_endpoint_auth_method")
                auth_method = req_auth if req_auth in ("none", "client_secret_post", "client_secret_basic") else "none"
                client_id = _generate_client_id("dyn_")
                plain_secret = None if auth_method == "none" else _generate_token(32)
                now = int(time.time())
                record: dict[str, Any] = {
                    "clientId": client_id,
                    "clientName": client_name,
                    "redirectUris": redirect_uris,
                    "tokenEndpointAuthMethod": auth_method,
                    "createdAt": now,
                }
                if plain_secret:
                    record["clientSecret"] = _hash_secret(plain_secret)
                with ctx.lock:
                    clients = ctx.state.setdefault("dynamicClients", [])
                    clients.append(record)
                    if len(clients) > MAX_DYNAMIC_CLIENTS:
                        ctx.state["dynamicClients"] = clients[-MAX_DYNAMIC_CLIENTS:]
                    _save_state(ctx.state_path, ctx.state)
                resp: dict[str, Any] = {
                    "client_id": client_id,
                    "client_id_issued_at": now,
                    "client_name": client_name,
                    "redirect_uris": redirect_uris,
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": auth_method,
                }
                if plain_secret:
                    resp["client_secret"] = plain_secret
                    resp["client_secret_expires_at"] = 0
                self._send_json(201, resp)
                return

            if path == "/oauth/authorize" and method == "GET":
                response_type = query.get("response_type")
                client_id = query.get("client_id", "").strip()
                redirect_uri = query.get("redirect_uri", "").strip()
                scope = query.get("scope", "").strip() or DEFAULT_SCOPE
                oauth_state = query.get("state")
                code_challenge = query.get("code_challenge", "").strip() or None
                code_challenge_method = query.get("code_challenge_method", "").strip() or ("S256" if code_challenge else None)
                if response_type != "code":
                    self._send_json(400, {"error": "unsupported_response_type", "error_description": "Only response_type=code is supported."})
                    return
                with ctx.lock:
                    found = ctx.find_client(client_id)
                if not found:
                    self._send_json(400, {"error": "invalid_client", "error_description": "Unknown client_id."})
                    return
                kind, client = found
                if not redirect_uri or not _is_allowed_redirect_uri(redirect_uri):
                    self._send_json(400, {"error": "invalid_request", "error_description": "Invalid redirect_uri."})
                    return
                if kind == "dynamic" and redirect_uri not in client["redirectUris"]:
                    self._send_json(400, {"error": "invalid_request", "error_description": "redirect_uri is not registered for this client."})
                    return
                if code_challenge_method and code_challenge_method != "S256":
                    self._send_json(400, {"error": "invalid_request", "error_description": "Only code_challenge_method=S256 is supported."})
                    return
                if kind == "dynamic" and not client.get("clientSecret") and not code_challenge:
                    self._send_json(400, {"error": "invalid_request", "error_description": "PKCE code_challenge (S256) is required for public clients."})
                    return

                pending: dict[str, Any] = {
                    "id": _generate_token(18),
                    "clientId": client_id,
                    "clientName": client["clientName"],
                    "redirectUri": redirect_uri,
                    "scope": scope,
                    "state": oauth_state,
                    "codeChallenge": code_challenge,
                    "expiresAt": time.time() + PENDING_CONSENT_TTL_S,
                }
                with ctx.lock:
                    ctx.pending_consents[pending["id"]] = pending
                self._send_html(200, _render_consent_page(pending))
                return

            if path == "/oauth/authorize" and method == "POST":
                raw = self._read_body(MAX_OAUTH_BODY_BYTES).decode("utf-8")
                form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items() if v}
                request_id = form.get("request_id", "")
                decision = form.get("decision", "")
                passcode = form.get("passcode", "")
                with ctx.lock:
                    pending = ctx.pending_consents.get(request_id)
                    if not pending or pending["expiresAt"] <= time.time():
                        ctx.pending_consents.pop(request_id, None)
                        self._send_html(400, "<h1>Authorization request expired</h1><p>Please restart the connection from your MCP client.</p>")
                        return
                    if decision != "approve":
                        ctx.pending_consents.pop(request_id, None)
                        extra = {"error": "access_denied"}
                        if pending.get("state"):
                            extra["state"] = pending["state"]
                        self._send_empty(302, {"Location": _append_query(pending["redirectUri"], extra)})
                        return
                    now = time.time()
                    ctx.failed_passcode_ts = [ts for ts in ctx.failed_passcode_ts if now - ts < FAILED_PASSCODE_WINDOW_S]
                    if len(ctx.failed_passcode_ts) >= MAX_FAILED_PASSCODES:
                        self._send_html(429, _render_consent_page(pending, "Too many failed passcode attempts. Try again in 15 minutes."))
                        return
                    if not _verify_secret(passcode, ctx.state["ownerPasscode"]):
                        ctx.failed_passcode_ts.append(now)
                        self._send_html(401, _render_consent_page(pending, "Incorrect owner passcode."))
                        return
                    ctx.failed_passcode_ts = []
                    ctx.pending_consents.pop(request_id, None)
                    code = _generate_token(24)
                    ctx.auth_codes[code] = {
                        "code": code,
                        "clientId": pending["clientId"],
                        "redirectUri": pending["redirectUri"],
                        "scope": pending["scope"],
                        "codeChallenge": pending.get("codeChallenge"),
                        "expiresAt": time.time() + AUTH_CODE_TTL_S,
                    }
                    extra = {"code": code}
                    if pending.get("state"):
                        extra["state"] = pending["state"]
                    self._send_empty(302, {"Location": _append_query(pending["redirectUri"], extra)})
                    return

            if path == "/oauth/token" and method == "POST":
                raw = self._read_body(MAX_OAUTH_BODY_BYTES).decode("utf-8")
                ctype = self.headers.get("Content-Type") or ""
                if "application/json" in ctype:
                    try:
                        parsed_body = json.loads(raw)
                        params = {k: v for k, v in parsed_body.items() if isinstance(v, str)} if isinstance(parsed_body, dict) else {}
                    except Exception:
                        self._send_json(400, {"error": "invalid_request", "error_description": "Invalid JSON body."})
                        return
                else:
                    params = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items() if v}

                grant_type = params.get("grant_type")
                with ctx.lock:
                    ok, client_id, is_confidential, err_desc = self._authenticate_client(params)
                    if not ok:
                        self._send_json(401, {"error": client_id, "error_description": err_desc})
                        return
                    if grant_type == "authorization_code":
                        code = params.get("code", "").strip()
                        redirect_uri = params.get("redirect_uri", "").strip()
                        code_verifier = params.get("code_verifier", "").strip()
                        issued = ctx.auth_codes.pop(code, None)
                        if not issued or issued["expiresAt"] <= time.time():
                            self._send_json(400, {"error": "invalid_grant", "error_description": "Authorization code is invalid or expired."})
                            return
                        if issued["clientId"] != client_id or issued["redirectUri"] != redirect_uri:
                            self._send_json(400, {"error": "invalid_grant", "error_description": "Client or redirect_uri mismatch."})
                            return
                        challenge = issued.get("codeChallenge")
                        if challenge:
                            if not code_verifier or _sha256_b64url(code_verifier) != challenge:
                                self._send_json(400, {"error": "invalid_grant", "error_description": "PKCE code_verifier verification failed."})
                                return
                        elif not is_confidential:
                            self._send_json(400, {"error": "invalid_grant", "error_description": "PKCE is required for public clients."})
                            return
                        self._send_json(200, ctx.issue_token_pair(client_id, issued["scope"]))
                        return

                    if grant_type == "refresh_token":
                        refresh_token = params.get("refresh_token", "").strip()
                        if not refresh_token:
                            self._send_json(400, {"error": "invalid_request", "error_description": "Missing refresh_token."})
                            return
                        refresh_hash = _sha256_hex(refresh_token)
                        now = time.time()
                        tokens = ctx.state.get("tokens", [])
                        match_idx = next(
                            (
                                idx
                                for idx, t in enumerate(tokens)
                                if t["clientId"] == client_id and t["refreshExpiresAt"] > now and hmac.compare_digest(t["refreshHash"], refresh_hash)
                            ),
                            -1,
                        )
                        if match_idx < 0:
                            self._send_json(400, {"error": "invalid_grant", "error_description": "Refresh token is invalid or expired."})
                            return
                        existing = tokens.pop(match_idx)
                        self._send_json(200, ctx.issue_token_pair(client_id, existing["scope"]))
                        return

                self._send_json(400, {"error": "unsupported_grant_type", "error_description": "Supported grant types: authorization_code, refresh_token."})
                return

            if path == "/oauth/revoke" and method == "POST":
                raw = self._read_body(MAX_OAUTH_BODY_BYTES).decode("utf-8")
                params = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items() if v}
                token = params.get("token", "").strip()
                if token:
                    digest = _sha256_hex(token)
                    with ctx.lock:
                        tokens = ctx.state.get("tokens", [])
                        kept = [
                            t
                            for t in tokens
                            if not hmac.compare_digest(t["accessHash"], digest) and not hmac.compare_digest(t["refreshHash"], digest)
                        ]
                        if len(kept) != len(tokens):
                            ctx.state["tokens"] = kept
                            _save_state(ctx.state_path, ctx.state)
                self._send_empty(200)
                return

            if path == ctx.mcp_path:
                with ctx.lock:
                    token_record = ctx.verify_bearer(self.headers.get("Authorization"))
                if not token_record:
                    self._send_json(
                        401,
                        {"error": "unauthorized", "error_description": "Valid Bearer access token required."},
                        {"WWW-Authenticate": f'Bearer realm="mneme", resource_metadata="{origin}/.well-known/oauth-protected-resource{ctx.mcp_path}"'},
                        head_only=head_only,
                    )
                    return

                if method == "POST":
                    self._handle_mcp_post()
                    return

                if method == "GET" and "text/event-stream" in (self.headers.get("Accept") or ""):
                    self._send_sse()
                    return

                if method == "DELETE":
                    self._handle_mcp_delete()
                    return

                self._send_empty(405, {"Allow": "POST, GET, DELETE, OPTIONS"})
                return

            self._send_json(404, {"error": "not_found"}, head_only=head_only)

    server = ThreadingHTTPServer((host, port), Handler)
    actual_port = int(server.server_address[1])
    local_server: ThreadingHTTPServer | None = None
    local_thread: threading.Thread | None = None
    actual_local_port: int | None = None

    class LocalHandler(Handler):
        def do_OPTIONS(self) -> None:
            self._dispatch(head_only=False)

        def _dispatch(self, *, head_only: bool) -> None:
            if any(name in self.headers for name in ("CF-Connecting-IP", "X-Forwarded-For", "Forwarded", "X-Real-IP")):
                self._send_json(
                    403,
                    {
                        "error": "forbidden",
                        "error_description": "Proxy-forwarded requests are not allowed on local MCP port.",
                    },
                    head_only=head_only,
                )
                return

            with ctx.lock:
                ctx.prune()
            path = urlparse(self.path).path
            method = self.command

            if path == "/health" and method in ("GET", "HEAD"):
                self._send_json(200, {"ok": True, "localPath": local_mcp_path}, head_only=head_only)
                return

            if path == local_mcp_path:
                if method == "OPTIONS":
                    self._send_empty(204)
                    return
                if method == "POST":
                    self._handle_mcp_post()
                    return
                if method == "GET":
                    if "text/event-stream" in (self.headers.get("Accept") or ""):
                        self._send_sse()
                    else:
                        self._send_empty(405, {"Allow": "POST, GET, DELETE, OPTIONS"})
                    return
                if method == "DELETE":
                    self._handle_mcp_delete()
                    return

            self._send_json(404, {"error": "not_found"}, head_only=head_only)

    if local_port is not None:
        if local_port != 0 and local_port == actual_port:
            server.server_close()
            raise ValueError("local_port must differ from the public HTTP port.")
        try:
            local_server = ThreadingHTTPServer(("127.0.0.1", local_port), LocalHandler)
        except Exception:
            server.server_close()
            raise
        actual_local_port = int(local_server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    if local_server is not None:
        local_thread = threading.Thread(target=local_server.serve_forever, daemon=True)
        local_thread.start()
    handle = MnemeHttpServerHandle(
        server=server,
        thread=thread,
        host=host,
        port=actual_port,
        mcp_path=ctx.mcp_path,
        state_path=resolved_state,
        credentials=ctx.credentials,
        local_port=actual_local_port,
        local_mcp_path=local_mcp_path if local_port is not None else None,
        local_server=local_server,
        local_thread=local_thread,
        _ctx=ctx,
    )
    return handle


def main() -> None:
    parser = argparse.ArgumentParser(prog="mneme-mcp-http", description="Standalone OAuth 2.0 Streamable HTTP MCP gateway for Mneme")
    parser.add_argument("--host", default=os.environ.get("MNEME_MCP_HTTP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MNEME_MCP_HTTP_PORT", "8789")))
    parser.add_argument("--path", default=os.environ.get("MNEME_MCP_HTTP_PATH", "/mcp"))
    local_port_env = (os.environ.get("MNEME_MCP_LOCAL_PORT") or "").strip()
    parser.add_argument("--local-port", type=int, default=int(local_port_env) if local_port_env else None)
    parser.add_argument("--local-path", default=os.environ.get("MNEME_MCP_LOCAL_PATH", "/mneme/mcp"))
    parser.add_argument("--public-origin", default=os.environ.get("MNEME_MCP_PUBLIC_ORIGIN"))
    parser.add_argument("--root", type=Path, default=None, help="optional explicit path of one authorized OKF 0.3 bundle")
    parser.add_argument("--state", type=Path, default=None, help="path to OAuth state JSON (default: $XDG_DATA_HOME/mneme/mneme-mcp-oauth.json)")
    parser.add_argument("--passcode", default=os.environ.get("MNEME_MCP_PASSCODE"))
    parser.add_argument("--init", action="store_true", help="initialize OAuth state file if missing and print credentials")
    parser.add_argument("--rotate-client", action="store_true", help="rotate static client_id and client_secret")
    parser.add_argument("--rotate-passcode", action="store_true", help="rotate owner passcode")
    parser.add_argument("--revoke-all", action="store_true", help="revoke all active access/refresh tokens")
    parser.add_argument("--status", action="store_true", help="print non-secret OAuth status")
    args = parser.parse_args()

    state_path = (args.state or default_state_path()).expanduser().resolve()

    if args.init:
        _, creds = load_or_init_oauth_state(state_path, args.passcode)
        print(json.dumps({"statePath": str(state_path), **creds}, indent=2))
        return

    if args.rotate_client:
        rotated = rotate_static_client(state_path)
        print(json.dumps({"statePath": str(state_path), **rotated}, indent=2))
        return

    if args.rotate_passcode:
        passcode = rotate_owner_passcode(state_path, args.passcode)
        print(json.dumps({"statePath": str(state_path), "ownerPasscode": passcode}, indent=2))
        return

    if args.revoke_all:
        revoked = revoke_all_tokens(state_path)
        print(json.dumps({"statePath": str(state_path), "revoked": revoked}, indent=2))
        return

    if args.status:
        state, _ = load_or_init_oauth_state(state_path)
        now = time.time()
        print(
            json.dumps(
                {
                    "statePath": str(state_path),
                    "clientId": state["staticClient"]["clientId"],
                    "dynamicClients": len(state.get("dynamicClients", [])),
                    "activeTokens": sum(1 for t in state.get("tokens", []) if t["refreshExpiresAt"] > now),
                },
                indent=2,
            )
        )
        return

    handle = start_mneme_http_server(
        host=args.host,
        port=args.port,
        state_path=state_path,
        public_origin=args.public_origin,
        mcp_path=args.path,
        local_port=args.local_port,
        local_path=args.local_path,
        root=args.root,
        initial_passcode=args.passcode,
    )
    print(
        json.dumps(
            {
                "event": "mneme-mcp-http-started",
                "listen": f"http://{handle.host}:{handle.port}{handle.mcp_path}",
                **(
                    {"localListen": f"http://127.0.0.1:{handle.local_port}{handle.local_mcp_path}"}
                    if handle.local_port is not None and handle.local_mcp_path is not None
                    else {}
                ),
                "publicOrigin": args.public_origin or None,
                "statePath": str(handle.state_path),
                "clientId": handle.credentials["clientId"],
                "initialized": handle.credentials["created"],
            }
        ),
        flush=True,
    )
    if handle.credentials["created"]:
        print(
            json.dumps(
                {
                    "event": "mneme-mcp-oauth-initialized",
                    "note": "Save these credentials now; clientSecret and ownerPasscode are stored hashed and will not be printed again.",
                    "clientId": handle.credentials["clientId"],
                    "clientSecret": handle.credentials["clientSecret"],
                    "ownerPasscode": handle.credentials["ownerPasscode"],
                },
                indent=2,
            ),
            flush=True,
        )

    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    try:
        while not stop_event.is_set():
            stop_event.wait(0.5)
    finally:
        handle.close()


if __name__ == "__main__":
    main()
