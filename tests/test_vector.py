from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest
import yaml

from okf_retrieval import cli, core, mcp_http, mcp_server
from okf_retrieval.vector import (
    EmbeddingConfig,
    RerankConfig,
    build_chunks_for_document,
    clean_markdown_for_embedding,
    embed_bundle,
    extract_rerank_passage,
    fuse_hybrid_single_query,
    should_trigger_rerank,
)


class LocalModelServer:
    """A process-local HTTP double for the two external model APIs only."""

    def __init__(self) -> None:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                size = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(size)
                payload = json.loads(raw)
                owner.requests.append({"path": self.path, "headers": dict(self.headers), "body": payload})
                if owner.failures.get(self.path):
                    status, body = owner.failures[self.path]
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(body).encode())
                    return
                if "rerank" in self.path:
                    documents = payload.get("input", {}).get("documents", payload.get("documents", []))
                    results = [{"index": i, "relevance_score": float(len(documents) - i)} for i in range(len(documents))]
                    if "openai" in self.path:
                        body = {"results": results}
                    else:
                        body = {"output": {"results": results}}
                else:
                    raw_input = payload.get("input")
                    texts = (
                        raw_input.get("texts", [])
                        if isinstance(raw_input, dict)
                        else (raw_input if isinstance(raw_input, list) else [])
                    )
                    vectors = [owner.vector_for(str(text)) for text in texts]
                    if "openai" in self.path:
                        body = {"data": [{"index": i, "embedding": vec} for i, vec in enumerate(vectors)]}
                    else:
                        body = {"output": {"embeddings": [{"text_index": i, "embedding": vec} for i, vec in enumerate(vectors)]}}
                encoded = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.requests: list[dict[str, Any]] = []
        self.failures: dict[str, tuple[int, dict[str, Any]]] = {}

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"

    def vector_for(self, text: str) -> list[float]:
        lowered = text.lower()
        if any(word in lowered for word in ("semantic target", "抽象概念", "vector target")):
            return [1.0, 0.0, 0.0]
        if any(word in lowered for word in ("deng", "张三", "relationship")):
            return [0.99, 0.01, 0.0]
        return [0.0, 1.0, 0.0]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def model_server():
    server = LocalModelServer()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("MNEME_EMBEDDING_API_KEY", "test-embedding-key")
    monkeypatch.setenv("MNEME_RERANK_API_KEY", "test-rerank-key")
    monkeypatch.delenv("MNEME_EMBEDDING_ENABLED", raising=False)
    monkeypatch.delenv("MNEME_RERANK_MODE", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    return tmp_path


def write_page(root: Path, relative: str, title: str, body: str, *, aliases: list[str] | None = None) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    frontmatter = {
        "type": "Note",
        "title": title,
        "description": title,
        "abstract": "",
        "tags": [],
        "keywords": [],
        "aliases": aliases or [],
        "status": "stable",
        "generated": {"by": "test", "at": "2026-12-24T00:00:00+08:00"},
        "sources": [{"resource": "test://fixture"}],
    }
    path.write_text(f"---\n{yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)}---\n\n{body.rstrip()}\n", encoding="utf-8")
    return path


def make_bundle(tmp_path: Path, pages: dict[str, tuple[str, str]]) -> Path:
    root = tmp_path / "memory"
    root.mkdir()
    (root / "index.md").write_text("---\nokf_version: '0.3'\n---\n\n# Index\n", encoding="utf-8")
    for relative, (title, body) in pages.items():
        write_page(root, relative, title, body)
    return root


def embedding_config(server: LocalModelServer, *, provider: str = "dashscope", enabled: bool = True, **overrides: Any) -> EmbeddingConfig:
    base = f"{server.url}/{provider}/embedding"
    values: dict[str, Any] = {
        "enabled": enabled,
        "provider": provider,
        "base_url": base,
        "model": "test-embedding",
        "api_key_env": "MNEME_EMBEDDING_API_KEY",
        "dimension": 3,
        "batch_size": 20,
        "max_concurrency": 2,
        "query_timeout_ms": 1000,
        "embed_timeout_ms": 1000,
        "bypass_proxy": True,
        "min_cosine": 0.52,
        "rel_cosine_drop": 0.14,
        "dual_gate_lex_floor": 0.35,
        "lex_conf_ref": 0.75,
        "rrf_k_lex": 50,
        "rrf_k_vec": 50,
        "exact_title_bonus": 0.015,
    }
    values.update(overrides)
    return EmbeddingConfig(**values)


def rerank_config(server: LocalModelServer, *, provider: str = "dashscope", mode: str = "off", **overrides: Any) -> RerankConfig:
    values: dict[str, Any] = {
        "mode": mode,
        "provider": provider,
        "base_url": f"{server.url}/{provider}/rerank",
        "model": "test-rerank",
        "api_key_env": "MNEME_RERANK_API_KEY",
        "instruct": "test instruction",
        "top_n_candidates": 12,
        "max_doc_chars": 1400,
        "timeout_ms": 1000,
        "bypass_proxy": True,
        "rrf_weight": 0.65,
        "rrf_k": 30,
        "auto_min_candidates": 4,
        "auto_skip_exact_lex_score": 1.2,
        "auto_weak_lex_threshold": 0.75,
        "auto_close_score_ratio": 0.85,
    }
    values.update(overrides)
    return RerankConfig(**values)


def write_runtime_config(tmp_path: Path, server: LocalModelServer, *, rerank_mode: str = "off") -> None:
    config_dir = tmp_path / "config" / "mneme"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.toml").write_text(
        f"""[embedding]
enabled = true
provider = "dashscope"
base_url = "{server.url}/dashscope/embedding"
model = "test-embedding"
api_key_env = "MNEME_EMBEDDING_API_KEY"
dimension = 3
batch_size = 20

[rerank]
mode = "{rerank_mode}"
provider = "dashscope"
base_url = "{server.url}/dashscope/rerank"
model = "test-rerank"
api_key_env = "MNEME_RERANK_API_KEY"
""",
        encoding="utf-8",
    )


def test_clean_split_and_precise_rerank_passage_fixture():
    body = "# Duplicate\n延伸阅读：remove\n[《完整记录和引用》的完整记录和引用](conversation://secret)\n```python\n" + "x" * 500 + "\n```\n| a | b |\n| --- | --- |\n| one | two |\n" + " semantic target" + " z" * 3000
    cleaned = clean_markdown_for_embedding(body)
    assert "延伸阅读" not in cleaned
    assert "conversation://" not in cleaned
    assert "[python code]" in cleaned
    assert "one | two" in cleaned and "---" not in cleaned

    row = {"path": "semantic/long.md", "title": "Long", "type": "Note", "aliases": [], "tags": [], "abstract": "summary", "body_text": "## First\n" + "a" * 2300 + "\n## Target Section\n" + "semantic target " + "b" * 2200}
    chunks = build_chunks_for_document(row)
    assert chunks[0].chunk_kind == "summary"
    assert any(chunk.section_heading == "Target Section" for chunk in chunks)
    passage = extract_rerank_passage(row, "semantic target", max_chars=1400)
    assert "semantic target" in passage
    assert len(passage) <= 1400
    assert "Target Section" in passage


def test_embed_incremental_rename_exclude_and_sqlite_contract(tmp_path: Path, isolated_env, model_server: LocalModelServer):
    root = make_bundle(tmp_path, {"semantic/target.md": ("Target", "semantic target"), "semantic/skip.md": ("Skip", "private")})
    cfg = embedding_config(model_server, exclude_paths=["semantic/skip.md"])
    first = embed_bundle(root, embedding_config=cfg)
    assert first["embedded"] > 0
    calls_after_first = len(model_server.requests)
    assert calls_after_first >= 1
    db = root / ".okf" / "vectors.sqlite3"
    lock = root / ".okf" / "vectors.lock"
    assert db.is_file() and lock.is_file()
    assert stat.S_IMODE(db.stat().st_mode) == 0o600
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    with sqlite3.connect(db) as cx:
        keys = dict(cx.execute("SELECT key, value FROM vec_meta"))
        rows = cx.execute("SELECT doc_path, embedding FROM chunks").fetchall()
    assert keys["vector_schema_version"] == "1"
    assert keys["dtype"] == "float16" and keys["normalize"] == "l2"
    assert all("key" not in value.lower() for value in keys.values())
    assert all(row[0] != "semantic/skip.md" for row in rows)

    second = embed_bundle(root, embedding_config=cfg)
    assert second["reused"] >= first["chunks"] and len(model_server.requests) == calls_after_first
    (root / "semantic/target.md").rename(root / "semantic/renamed.md")
    renamed = embed_bundle(root, embedding_config=cfg)
    assert renamed["reused"] >= 1
    assert len(model_server.requests) == calls_after_first


def test_fusion_math_exact_title_and_dual_gate_new_document_protection():
    # Use a concrete config object without network; the helper is pure.
    class C:
        min_cosine = 0.52
        rel_cosine_drop = 0.14
        dual_gate_lex_floor = 0.35
        lex_conf_ref = 0.75
        rrf_k_lex = 50
        rrf_k_vec = 50
        exact_title_bonus = 0.015

    lexical = [
        {"path": "noise.md", "lexical": 0.1, "reasons": [], "tie_ts": 0},
        {"path": "semantic-target.md", "lexical": 0.2, "reasons": [], "tie_ts": 0},
    ]
    vectors = [
        {"path": "noise.md", "semantic": 0.50},
        {"path": "semantic-target.md", "semantic": 0.68},
    ]
    fused = fuse_hybrid_single_query(lexical, vectors, C(), indexed_vec_paths={"semantic-target.md"})
    assert fused and fused[0]["path"] == "semantic-target.md"
    exact = fuse_hybrid_single_query(
        [{"path": "exact.md", "lexical": 1.3, "reasons": ["exact-title-or-alias"], "tie_ts": 0}, lexical[1]],
        [{"path": "exact.md", "semantic": 0.68}, {"path": "semantic-target.md", "semantic": 0.99}],
        C(),
        indexed_vec_paths={"exact.md", "semantic-target.md"},
    )
    assert exact[0]["path"] == "exact.md"
    # A pure vector hit with no lexical row is retained.
    pure_vector = fuse_hybrid_single_query([], [{"path": "semantic-target.md", "semantic": 0.68}], C(), indexed_vec_paths={"semantic-target.md"})
    assert pure_vector and pure_vector[0]["path"] == "semantic-target.md"
    # A newly-created, not-yet-vectorized path remains visible despite weak lexical evidence.
    fresh = fuse_hybrid_single_query([lexical[0]], [{"path": "noise.md", "semantic": 0.1}], C(), indexed_vec_paths=set())
    assert fresh and fresh[0]["path"] == "noise.md"


def test_multi_query_batch_and_lru_cache(tmp_path: Path, isolated_env, model_server: LocalModelServer):
    root = make_bundle(tmp_path, {"semantic/target.md": ("Target", "semantic target")})
    ecfg = embedding_config(model_server)
    embed_bundle(root, embedding_config=ecfg)
    before = len(model_server.requests)
    result = core.search_index(root, ["q1", "q2", "q3"], limit=5, embedding_config=ecfg)
    embedding_requests = [r for r in model_server.requests[before:] if "embedding" in r["path"]]
    assert len(embedding_requests) == 1
    assert len(embedding_requests[0]["body"].get("input", {}).get("texts", embedding_requests[0]["body"].get("input", []))) == 3
    again = core.search_index(root, ["q1", "q2", "q3"], limit=5, embedding_config=ecfg)
    assert again["results"] == result["results"]
    assert len(model_server.requests) == before + 1


def test_query_status_and_cli_sync_embed_contract(tmp_path: Path, isolated_env, model_server: LocalModelServer, capsys):
    root = make_bundle(tmp_path, {"semantic/target.md": ("Target", "semantic target")})
    cfg = embedding_config(model_server)
    query_result = core.query_index(root, "semantic target", embedding_config=cfg)
    assert query_result["results"]
    assert all(set(item["scores"]) >= {"lexical", "semantic", "rerank"} for item in query_result["results"])
    semantic_trace = next(item for item in query_result["trace"] if item.get("stage") == "semantic")
    assert {"enabled", "used", "fallback", "latency_ms", "cache_hits", "vector_docs"} <= set(semantic_trace)

    embed_bundle(root, embedding_config=cfg)
    status = core.status_index(root, embedding_config=cfg)
    assert set(status["vectors"]) == {"exists", "model", "dimension", "chunks", "documents"}
    assert status["vectors"]["exists"] is True

    write_runtime_config(tmp_path, model_server)
    assert cli.main(["sync", "--wiki-root", str(root), "--embed", "--format", "json"]) == 0
    sync_output = json.loads(capsys.readouterr().out)
    assert sync_output["index_path"].endswith("index.sqlite3")
    assert cli.main(["status", "--wiki-root", str(root), "--format", "json"]) == 0
    status_output = json.loads(capsys.readouterr().out)
    assert set(status_output["vectors"]) == {"exists", "model", "dimension", "chunks", "documents"}


def test_protocol_bodies_and_responses_for_dashscope_and_openai(tmp_path: Path, isolated_env, model_server: LocalModelServer):
    root = make_bundle(
        tmp_path,
        {
            "semantic/target.md": ("Target", "semantic target"),
            "semantic/second.md": ("Second", "semantic target second"),
        },
    )
    for provider in ("dashscope", "openai"):
        model_server.requests.clear()
        cfg = embedding_config(model_server, provider=provider)
        embed_bundle(root, embedding_config=cfg, force=True)
        request = next(r for r in model_server.requests if "embedding" in r["path"])
        body = request["body"]
        if provider == "dashscope":
            assert body["input"]["texts"]
            assert body["parameters"]["text_type"] == "document"
            assert "instruct" not in body["parameters"]
        else:
            assert isinstance(body["input"], list)
            assert body["dimensions"] == 3
            assert "parameters" not in body
    model_server.requests.clear()
    ecfg = embedding_config(model_server, provider="openai")
    embed_bundle(root, embedding_config=ecfg, force=True)
    core.search_index(
        root,
        ["semantic target"],
        embedding_config=ecfg,
        rerank_config=rerank_config(model_server, provider="openai", mode="always"),
    )
    rerank_request = next(r for r in model_server.requests if "rerank" in r["path"])
    assert rerank_request["body"]["documents"]
    assert rerank_request["body"]["top_n"] == len(rerank_request["body"]["documents"])
    assert "input" not in rerank_request["body"]


def test_relationship_subject_isolation_and_vector_fallback(tmp_path: Path, isolated_env, model_server: LocalModelServer):
    root = make_bundle(
        tmp_path,
        {
            "semantic/deng-caifang.md": ("Deng", "relationship Deng Zhangsan"),
            "semantic/target.md": ("Target", "semantic target"),
            "semantic/other.md": ("Other", "unrelated"),
        },
    )
    cfg = embedding_config(model_server)
    embed_bundle(root, embedding_config=cfg)
    result = core.search_index(root, ["张三的女朋友是谁"], embedding_config=cfg)
    assert result["results"] == []
    assert any(item.get("stage") == "semantic" for item in result["trace"])

    model_server.failures[f"/dashscope/embedding"] = (500, {"error": "upstream"})
    fallback = core.search_index(root, ["semantic target"], embedding_config=cfg)
    assert fallback["results"][0]["path"] == "semantic/target.md"
    assert fallback["results"][0]["scores"]["semantic"] is None
    semantic = next(item for item in fallback["trace"] if item.get("stage") == "semantic")
    assert semantic["used"] is False
    assert semantic["fallback"]


def test_scope_and_since_filters_block_vector_leakage(tmp_path: Path, isolated_env, model_server: LocalModelServer):
    root = make_bundle(
        tmp_path,
        {
            "semantic/current.md": ("Current", "semantic target"),
            "episodic/old.md": ("Old event", "semantic target"),
        },
    )
    cfg = embedding_config(model_server)
    embed_bundle(root, embedding_config=cfg)
    write_runtime_config(tmp_path, model_server)
    scoped = mcp_server.search_bundle(root, queries=["semantic target"], scope="semantic", limit=10)
    assert scoped["items"]
    assert all("episodic/" not in item["path"] for item in scoped["items"])
    future = mcp_server.search_bundle(
        root,
        queries=["semantic target"],
        scope="all",
        since="2099-01-01T00:00:00+08:00",
        limit=10,
    )
    assert future["items"] == []


def test_matched_section_mcp_contract_and_short_page_shape(tmp_path: Path, isolated_env, model_server: LocalModelServer):
    long_body = "## Intro\n" + "a" * 2200 + "\n## Target Section\nsemantic target " + "b" * 2200
    root = make_bundle(tmp_path, {"semantic/long.md": ("Long", long_body), "semantic/short.md": ("Short", "semantic target")})
    cfg = embedding_config(model_server)
    embed_bundle(root, embedding_config=cfg)
    write_runtime_config(tmp_path, model_server)
    result = mcp_server.search_bundle(root, queries=["semantic target"], limit=5)
    long_item = next(item for item in result["items"] if item["path"].endswith("long.md"))
    assert long_item.get("matched_section") == "Target Section"
    short_item = next(item for item in result["items"] if item["path"].endswith("short.md"))
    assert "matched_section" not in short_item


def test_rerank_modes_gate_and_failure_is_independent(tmp_path: Path, isolated_env, model_server: LocalModelServer):
    root = make_bundle(tmp_path, {f"semantic/doc{i}.md": (f"Doc {i}", "semantic target common") for i in range(5)})
    ecfg = embedding_config(model_server)
    embed_bundle(root, embedding_config=ecfg)
    for mode, expected in (("off", 0), ("always", 1)):
        model_server.requests.clear()
        result = core.search_index(root, ["semantic target"], limit=5, embedding_config=ecfg, rerank_config=rerank_config(model_server, mode=mode))
        assert len([r for r in model_server.requests if "rerank" in r["path"]]) == expected
        rerank_trace = next(item for item in result["trace"] if item.get("stage") == "rerank")
        assert rerank_trace["triggered"] is (mode == "always")

    model_server.requests.clear()
    auto_cfg = rerank_config(model_server, mode="auto")
    result = core.search_index(root, ["semantic target"], limit=5, embedding_config=ecfg, rerank_config=auto_cfg)
    assert len([r for r in model_server.requests if "rerank" in r["path"]]) == 1
    model_server.failures[f"/dashscope/rerank"] = (500, {"error": "down"})
    degraded = core.search_index(root, ["semantic target"], limit=5, embedding_config=ecfg, rerank_config=auto_cfg)
    trace = next(item for item in degraded["trace"] if item.get("stage") == "rerank")
    assert trace["used"] is False and trace["fallback"]
    assert any(item.get("stage") == "semantic" and item["used"] for item in degraded["trace"])


def test_rerank_gate_formula_covers_off_auto_always_and_exact_skip(model_server: LocalModelServer):
    cfg = rerank_config(model_server, mode="auto")
    exact = [{"is_exact": True, "lex_rank": 1, "lex_score": 1.3, "score": 1.0}]
    weak = [
        {"is_exact": False, "lex_rank": 1, "lex_score": 0.4, "score": 1.0, "path": "a"},
        {"is_exact": False, "lex_rank": 2, "lex_score": 0.2, "score": 0.9, "path": "b"},
        {"is_exact": False, "lex_rank": 3, "lex_score": 0.1, "score": 0.8, "path": "c"},
        {"is_exact": False, "lex_rank": 4, "lex_score": 0.1, "score": 0.7, "path": "d"},
    ]
    assert should_trigger_rerank(exact, cfg) is False
    assert should_trigger_rerank(weak, cfg) is True
    assert should_trigger_rerank(weak[:1], cfg) is False
    assert should_trigger_rerank(weak, rerank_config(model_server, mode="off")) is False
    assert should_trigger_rerank(weak[:1] + weak[1:2], rerank_config(model_server, mode="always")) is True


def test_circuit_breaker_fourth_failure_has_zero_network_and_cli_vectors(tmp_path: Path, isolated_env, model_server: LocalModelServer, capsys):
    root = make_bundle(tmp_path, {"semantic/target.md": ("Target", "semantic target")})
    cfg = embedding_config(model_server)
    model_server.failures["/dashscope/embedding"] = (500, {"error": "down"})
    for _ in range(3):
        core.search_index(root, ["semantic target"], embedding_config=cfg)
    calls = len(model_server.requests)
    core.search_index(root, ["semantic target"], embedding_config=cfg)
    assert len(model_server.requests) == calls

    code = cli.main(["embed", "--wiki-root", str(root), "--format", "json"])
    assert code in (0, 2)
    # The command must remain structured and must never expose credentials.
    output = capsys.readouterr().out
    if output:
        payload = json.loads(output)
        assert "vectors" not in payload or isinstance(payload["vectors"], dict)
        assert "test-embedding-key" not in output and "Authorization" not in output


def test_mcp_http_local_lifecycle_and_health(tmp_path: Path, isolated_env, model_server: LocalModelServer):
    root = make_bundle(tmp_path, {"semantic/target.md": ("Target", "semantic target")})
    write_runtime_config(tmp_path, model_server)
    handle = mcp_http.start_mneme_http_server(
        host="127.0.0.1",
        port=0,
        local_port=0,
        state_path=tmp_path / "oauth.json",
        root=root,
        initial_passcode="test-passcode",
        quiet=True,
    )
    try:
        with urlopen(f"http://127.0.0.1:{handle.local_port}/health", timeout=3) as response:
            assert response.status == 200
            assert json.load(response)["ok"] is True
        local_request = Request(
            f"http://127.0.0.1:{handle.local_port}{handle.local_mcp_path}",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "mneme_search", "arguments": {"queries": ["semantic target"]}},
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(local_request, timeout=3) as response:
            assert response.status == 200
            payload = json.load(response)
        assert payload["result"]["structuredContent"]["items"]

        public_request = Request(
            f"http://127.0.0.1:{handle.port}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(HTTPError) as error:
            urlopen(public_request, timeout=3)
        assert error.value.code == 401
    finally:
        handle.close()
