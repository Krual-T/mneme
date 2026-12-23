import base64
import hashlib
import json
import os
import re
import secrets
import socket
import stat
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from okf_retrieval.mcp_http import (
    revoke_all_tokens,
    rotate_owner_passcode,
    rotate_static_client,
    start_mneme_http_server,
)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = build_opener(_NoRedirect)


def _request(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, body: bytes | None = None):
    req = Request(url, data=body, headers=headers or {}, method=method)
    try:
        resp = _OPENER.open(req, timeout=10)
        return resp.status, dict(resp.headers.items()), resp.read()
    except HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _make_bundle(tmp_path: Path) -> Path:
    root = tmp_path / "memory"
    (root / "semantic" / "entities").mkdir(parents=True)
    (root / "episodic").mkdir(parents=True)
    (root / "index.md").write_text("---\ntitle: Test Memory\nokf_version: '0.3'\n---\n\n# Index\n", encoding="utf-8")
    (root / "semantic" / "entities" / "you.md").write_text(
        "---\ntype: Entity\ntitle: Shaokun\ndescription: Personal profile for testing\nstatus: stable\n---\n\n# Shaokun\n\nLikes Cloudflare Tunnel.\n",
        encoding="utf-8",
    )
    return root


def test_mneme_mcp_http_oauth_and_tools(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    state_path = tmp_path / "mneme-mcp-oauth.json"
    handle = start_mneme_http_server(
        host="127.0.0.1",
        port=0,
        state_path=state_path,
        public_origin="https://mneme.example.com",
        mcp_path="/mcp",
        root=bundle,
        quiet=True,
    )
    try:
        base = f"http://127.0.0.1:{handle.port}"
        assert handle.credentials["created"] is True
        assert handle.credentials["clientId"].startswith("mneme_")
        assert handle.local_port is None
        assert handle.local_mcp_path is None
        mode = stat.S_IMODE(os.stat(state_path).st_mode)
        assert mode & 0o077 == 0

        # 1. Unauthenticated /mcp returns 401 + RFC 9728 WWW-Authenticate
        status, headers, _ = _request(
            f"{base}/mcp",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode(),
        )
        assert status == 401
        assert "https://mneme.example.com/.well-known/oauth-protected-resource/mcp" in headers.get("WWW-Authenticate", "")

        # 2. Discovery metadata
        status, _, raw = _request(f"{base}/.well-known/oauth-protected-resource/mcp")
        assert status == 200
        prm = json.loads(raw)
        assert prm["resource"] == "https://mneme.example.com/mcp"
        assert prm["authorization_servers"] == ["https://mneme.example.com"]

        status, _, raw = _request(f"{base}/.well-known/oauth-authorization-server")
        assert status == 200
        asm = json.loads(raw)
        assert asm["issuer"] == "https://mneme.example.com"
        assert asm["token_endpoint"] == "https://mneme.example.com/oauth/token"

        # 3. OAuth 2.0 + PKCE S256 consent flow
        verifier, challenge = _pkce_pair()
        redirect_uri = "https://gemini.google.com/oauth/callback"
        qs = urlencode(
            {
                "response_type": "code",
                "client_id": handle.credentials["clientId"],
                "redirect_uri": redirect_uri,
                "state": "abc123",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        status, _, html_raw = _request(f"{base}/oauth/authorize?{qs}")
        assert status == 200
        m = re.search(r'name="request_id"\s+value="([^"]+)"', html_raw.decode("utf-8"))
        assert m
        request_id = m.group(1)

        # Wrong passcode -> 401
        status, _, _ = _request(
            f"{base}/oauth/authorize",
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urlencode({"request_id": request_id, "decision": "approve", "passcode": "wrong"}).encode(),
        )
        assert status == 401

        # Correct passcode -> 302 with code
        status, headers, _ = _request(
            f"{base}/oauth/authorize",
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urlencode(
                {
                    "request_id": request_id,
                    "decision": "approve",
                    "passcode": handle.credentials["ownerPasscode"],
                }
            ).encode(),
        )
        assert status == 302
        loc = urlparse(headers["Location"])
        loc_qs = parse_qs(loc.query)
        assert loc_qs["state"] == ["abc123"]
        code = loc_qs["code"][0]

        # Exchange code for token
        status, _, tok_raw = _request(
            f"{base}/oauth/token",
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": handle.credentials["clientId"],
                    "client_secret": handle.credentials["clientSecret"],
                    "code_verifier": verifier,
                }
            ).encode(),
        )
        assert status == 200
        tokens = json.loads(tok_raw)
        access_token = tokens["access_token"]
        refresh_token = tokens["refresh_token"]

        # 4. Streamable HTTP MCP calls
        auth_headers = {"Content-Type": "application/json", "Authorization": f"Bearer {access_token}"}
        status, headers, raw = _request(
            f"{base}/mcp",
            method="POST",
            headers=auth_headers,
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}).encode(),
        )
        assert status == 200
        assert headers.get("Mcp-Session-Id")
        assert json.loads(raw)["result"]["serverInfo"]["name"] == "mneme"

        status, _, raw = _request(
            f"{base}/mcp",
            method="POST",
            headers=auth_headers,
            body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode(),
        )
        assert status == 200
        listed_tools = json.loads(raw)["result"]["tools"]
        tool_names = [t["name"] for t in listed_tools]
        assert tool_names == ["mneme_info", "mneme_search", "mneme_read", "mneme_graph", "mneme_validate"]
        for tool in listed_tools:
            assert tool["annotations"] == {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            }

        status, _, raw = _request(
            f"{base}/mcp",
            method="POST",
            headers=auth_headers,
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "mneme_search", "arguments": {"queries": ["Cloudflare", "Tunnel"]}},
                }
            ).encode(),
        )
        assert status == 200
        call_res = json.loads(raw)["result"]
        assert call_res["structuredContent"]["items"][0]["path"] == "/semantic/entities/you.md"

        # 5. Refresh + Revoke
        status, _, ref_raw = _request(
            f"{base}/oauth/token",
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urlencode(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": handle.credentials["clientId"],
                    "client_secret": handle.credentials["clientSecret"],
                }
            ).encode(),
        )
        assert status == 200
        new_access = json.loads(ref_raw)["access_token"]
        assert new_access != access_token

        status, _, _ = _request(
            f"{base}/oauth/revoke",
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urlencode({"token": new_access}).encode(),
        )
        assert status == 200

        status, _, _ = _request(
            f"{base}/mcp",
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {new_access}"},
            body=json.dumps({"jsonrpc": "2.0", "id": 4, "method": "ping"}).encode(),
        )
        assert status == 401

        # 6. CLI rotation helpers
        rotated = rotate_static_client(state_path)
        assert rotated["clientId"] != handle.credentials["clientId"]
        assert len(rotate_owner_passcode(state_path)) >= 16
        assert revoke_all_tokens(state_path) == 0
    finally:
        handle.close()


def test_mneme_mcp_http_local_port_and_sse(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    state_path = tmp_path / "mneme-mcp-oauth.json"
    handle = start_mneme_http_server(
        host="127.0.0.1",
        port=0,
        local_port=0,
        state_path=state_path,
        public_origin="https://mneme.example.com",
        mcp_path="/mcp",
        local_path="/mneme/mcp",
        root=bundle,
        quiet=True,
    )
    assert handle.local_port is not None
    assert handle.local_mcp_path == "/mneme/mcp"
    assert handle.local_port != handle.port
    try:
        local = f"http://127.0.0.1:{handle.local_port}"

        status, _, raw = _request(f"{local}/health")
        assert status == 200
        assert json.loads(raw) == {"ok": True, "localPath": "/mneme/mcp"}

        initialize = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        }
        status, headers, raw = _request(
            f"{local}/mneme/mcp",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps(initialize).encode(),
        )
        assert status == 200
        session_id = headers["Mcp-Session-Id"]
        assert json.loads(raw)["result"]["serverInfo"]["name"] == "mneme"

        status, _, raw = _request(
            f"{local}/mneme/mcp",
            method="POST",
            headers={"Content-Type": "application/json", "Mcp-Session-Id": session_id},
            body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode(),
        )
        assert status == 200
        assert [tool["name"] for tool in json.loads(raw)["result"]["tools"]] == [
            "mneme_info",
            "mneme_search",
            "mneme_read",
            "mneme_graph",
            "mneme_validate",
        ]

        status, _, raw = _request(
            f"{local}/mneme/mcp",
            method="POST",
            headers={"Content-Type": "application/json", "Mcp-Session-Id": session_id},
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "mneme_info", "arguments": {}},
                }
            ).encode(),
        )
        assert status == 200
        assert json.loads(raw)["result"]["structuredContent"]["root"] == str(bundle)

        status, _, _ = _request(
            f"{local}/mneme/mcp",
            method="DELETE",
            headers={"Mcp-Session-Id": session_id},
        )
        assert status == 204

        status, _, raw = _request(
            f"{local}/mneme/mcp",
            method="POST",
            headers={"Content-Type": "application/json", "CF-Connecting-IP": "1.2.3.4"},
            body=json.dumps(initialize).encode(),
        )
        assert status == 403
        assert json.loads(raw)["error"] == "forbidden"

        status, _, _ = _request(
            f"{local}/mneme/mcp",
            method="GET",
            headers={"X-Forwarded-For": "1.2.3.4"},
        )
        assert status == 403

        status, _, _ = _request(f"http://127.0.0.1:{handle.port}/mcp", method="POST", headers={"Content-Type": "application/json"}, body=b"{}")
        assert status == 401

        status, _, _ = _request(f"{local}/mneme/mcp", method="GET")
        assert status == 405

        sock = socket.create_connection(("127.0.0.1", handle.local_port), timeout=3)
        sock.settimeout(3)
        sock.sendall(
            b"GET /mneme/mcp HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Accept: text/event-stream\r\n"
            b"Connection: keep-alive\r\n\r\n"
        )
        response = b""
        while b": ok\n\n" not in response:
            response += sock.recv(4096)
        assert b"200 OK" in response
        assert b"Content-Type: text/event-stream; charset=utf-8" in response
        assert b": ok\n\n" in response
        started = time.monotonic()
        handle.close()
        assert time.monotonic() - started < 3
        sock.close()
        handle = None
    finally:
        if handle is not None:
            handle.close()


def test_mneme_mcp_http_local_port_collision_rejected(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    try:
        start_mneme_http_server(
            host="127.0.0.1",
            port=port,
            local_port=port,
            state_path=tmp_path / "mneme-mcp-oauth.json",
            root=bundle,
            quiet=True,
        )
    except ValueError:
        pass
    else:
        raise AssertionError("local_port equal to public port must be rejected")
