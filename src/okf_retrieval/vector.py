from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import sqlite3
import struct
import threading
import time
import tomllib
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping
from urllib.parse import urlparse

try:
    import numpy as np  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    np = None


@dataclass(frozen=True)
class EmbeddingConfig:
    enabled: bool = False
    provider: str = "dashscope"
    base_url: str = "https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding"
    model: str = "qwen3.7-text-embedding"
    api_key_env: str = "MNEME_EMBEDDING_API_KEY"
    dimension: int = 1024
    query_instruct: str = "Given a personal memory search query, retrieve relevant memory notes and project records"
    batch_size: int = 20
    max_concurrency: int = 4
    query_timeout_ms: int = 1500
    embed_timeout_ms: int = 20000
    bypass_proxy: bool = True
    proxy: str = ""
    include_scopes: tuple[str, ...] = ("semantic", "episodic")
    exclude_paths: tuple[str, ...] = ()
    min_cosine: float = 0.52
    rel_cosine_drop: float = 0.14
    dual_gate_lex_floor: float = 0.35
    lex_conf_ref: float = 0.75
    rrf_k_lex: int = 50
    rrf_k_vec: int = 50
    exact_title_bonus: float = 0.015
    auto_embed_debounce_s: float = 2.0


@dataclass(frozen=True)
class RerankConfig:
    mode: Literal["off", "auto", "always"] = "off"
    provider: str = "dashscope"
    base_url: str = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    model: str = "qwen3.7-text-rerank"
    api_key_env: str = "MNEME_RERANK_API_KEY"
    instruct: str = "Given a personal memory search query, retrieve relevant memory notes that answer or provide context for the query."
    top_n_candidates: int = 12
    max_doc_chars: int = 1400
    timeout_ms: int = 1500
    bypass_proxy: bool = True
    proxy: str = ""
    rrf_weight: float = 0.65
    rrf_k: int = 30
    auto_min_candidates: int = 4
    auto_skip_exact_lex_score: float = 1.2
    auto_weak_lex_threshold: float = 0.75
    auto_close_score_ratio: float = 0.85


def _xdg_config_home() -> Path:
    raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".config"


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool): return value
    if isinstance(value, (int, float)): return bool(value)
    if isinstance(value, str): return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _env(data: dict[str, Any], key: str, conv, default: Any) -> Any:
    raw = os.environ.get(key)
    if raw is None or raw == "": return data.get(key.lower().replace("mneme_embedding_", "").replace("mneme_rerank_", ""), default)
    try: return conv(raw)
    except (ValueError, TypeError): return default


def _config_data() -> dict[str, Any]:
    path = _xdg_config_home() / "mneme" / "config.toml"
    if not path.is_file(): return {}
    try: return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError): return {}


def load_embedding_config() -> EmbeddingConfig:
    raw = _config_data().get("embedding")
    section = dict(raw) if isinstance(raw, dict) else {}
    has_section = isinstance(raw, dict)
    def val(name: str, env: str, conv, default: Any) -> Any:
        value = section.get(name, default)
        if env in os.environ:
            try: value = conv(os.environ[env])
            except (ValueError, TypeError): pass
        return value
    enabled = val("enabled", "MNEME_EMBEDDING_ENABLED", lambda x: _as_bool(x, False), True if has_section else False)
    return EmbeddingConfig(
        enabled=bool(enabled), provider=str(val("provider", "MNEME_EMBEDDING_PROVIDER", str, "dashscope")),
        base_url=str(val("base_url", "MNEME_EMBEDDING_BASE_URL", str, EmbeddingConfig.base_url)),
        model=str(val("model", "MNEME_EMBEDDING_MODEL", str, EmbeddingConfig.model)),
        api_key_env=str(section.get("api_key_env", EmbeddingConfig.api_key_env)),
        dimension=max(1, int(val("dimension", "MNEME_EMBEDDING_DIMENSION", int, 1024))),
        query_instruct=str(section.get("query_instruct", EmbeddingConfig.query_instruct)),
        batch_size=max(1, min(64, int(section.get("batch_size", 20)))), max_concurrency=max(1, min(8, int(section.get("max_concurrency", 4)))),
        query_timeout_ms=max(100, int(section.get("query_timeout_ms", 1500))), embed_timeout_ms=max(500, int(section.get("embed_timeout_ms", 20000))),
        bypass_proxy=_as_bool(section.get("bypass_proxy", True), True), proxy=str(section.get("proxy", "")),
        include_scopes=tuple(section.get("include_scopes", ("semantic", "episodic"))), exclude_paths=tuple(section.get("exclude_paths", ())),
        min_cosine=float(section.get("min_cosine", .52)), rel_cosine_drop=float(section.get("rel_cosine_drop", .14)),
        dual_gate_lex_floor=float(section.get("dual_gate_lex_floor", .35)), lex_conf_ref=float(section.get("lex_conf_ref", .75)),
        rrf_k_lex=int(section.get("rrf_k_lex", 50)), rrf_k_vec=int(section.get("rrf_k_vec", 50)), exact_title_bonus=float(section.get("exact_title_bonus", .015)),
        auto_embed_debounce_s=float(section.get("auto_embed_debounce_s", 2.0)),
    )


def load_rerank_config() -> RerankConfig:
    raw = _config_data().get("rerank")
    section = dict(raw) if isinstance(raw, dict) else {}
    has_section = isinstance(raw, dict)
    def val(name: str, env: str, conv, default: Any) -> Any:
        value = section.get(name, default)
        if env in os.environ:
            try: value = conv(os.environ[env])
            except (ValueError, TypeError): pass
        return value
    mode = str(val("mode", "MNEME_RERANK_MODE", str, "auto" if has_section else "off")).lower()
    if mode not in {"off", "auto", "always"}: mode = "off"
    return RerankConfig(mode=mode, provider=str(val("provider", "MNEME_RERANK_PROVIDER", str, "dashscope")), base_url=str(val("base_url", "MNEME_RERANK_BASE_URL", str, RerankConfig.base_url)), model=str(val("model", "MNEME_RERANK_MODEL", str, RerankConfig.model)), api_key_env=str(section.get("api_key_env", "MNEME_RERANK_API_KEY")), instruct=str(section.get("instruct", RerankConfig.instruct)), top_n_candidates=int(section.get("top_n_candidates", 12)), max_doc_chars=int(section.get("max_doc_chars", 1400)), timeout_ms=int(section.get("timeout_ms", 1500)), bypass_proxy=_as_bool(section.get("bypass_proxy", True), True), proxy=str(section.get("proxy", "")), rrf_weight=float(section.get("rrf_weight", .65)), rrf_k=int(section.get("rrf_k", 30)), auto_min_candidates=int(section.get("auto_min_candidates", 4)), auto_skip_exact_lex_score=float(section.get("auto_skip_exact_lex_score", 1.2)), auto_weak_lex_threshold=float(section.get("auto_weak_lex_threshold", .75)), auto_close_score_ratio=float(section.get("auto_close_score_ratio", .85)))


def clean_markdown_for_embedding(body: str) -> str:
    lines = body.splitlines()
    out: list[str] = []; in_code = False; lang = ""; code: list[str] = []
    for line in lines:
        if re.match(r"^\s*延伸阅读(?:[\u3000\s:：]|$).*$", line):
            continue
        if re.match(r"^\s*\[[^\]]+\]\(conversation://[^)]*\)\s*$", line):
            continue
        if re.match(r"^\s*conversation://", line):
            continue
        fence = re.match(r"^\s*```([^\s`]*)", line)
        if fence and not in_code: in_code, lang, code = True, fence.group(1), []; continue
        if in_code and re.match(r"^\s*```", line):
            text = "\n".join(code)
            if len(text) <= 240: out.append(text)
            else: out.append(f"[{lang or 'code'} code] {text[:160]} ... {text[-80:]}")
            in_code = False; continue
        if in_code: code.append(line); continue
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"(?:https?|git|conversation)://\S+", "", line)
        if line.strip().startswith("|") and re.match(r"^\s*\|?\s*:?-{2,}", line): continue
        if line.strip().startswith("|"): line = " | ".join(part.strip() for part in line.strip().strip("|").split("|"))
        out.append(line)
    text = "\n".join(out)
    text = re.sub(r"\A\s*#\s+[^\n]+\n+", "", text, count=1)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


@dataclass(frozen=True)
class ChunkSpec:
    chunk_id: str; doc_path: str; section_heading: str; chunk_kind: Literal["doc", "summary", "section"]; text: str; text_hash: str; char_len: int; updated_at_ts: float


def _hash(text: str) -> str: return hashlib.sha256(text.encode("utf-8")).hexdigest()

def _doc_value(row: Mapping[str, Any], key: str, default: Any = "") -> Any:
    try: return row[key]
    except (KeyError, IndexError, TypeError): return default


def build_chunks_for_document(doc_row: Mapping[str, Any], *, split_threshold: int = 2000) -> list[ChunkSpec]:
    path = str(_doc_value(doc_row, "path")); title = str(_doc_value(doc_row, "title", Path(path).stem)); body = str(_doc_value(doc_row, "body_text", _doc_value(doc_row, "body", ""))); abstract = str(_doc_value(doc_row, "abstract", _doc_value(doc_row, "description", ""))); aliases = _doc_value(doc_row, "aliases", [])
    if isinstance(aliases, str):
        try: aliases = json.loads(aliases)
        except Exception: aliases = [aliases]
    tags = _doc_value(doc_row, "tags", [])
    if isinstance(tags, str):
        try: tags = json.loads(tags)
        except Exception: tags = [tags]
    prefix = f"[path] {path}\n[type] {_doc_value(doc_row, 'concept_type', _doc_value(doc_row, 'type', ''))} {title}\n"
    meta = prefix + (f"别名: {', '.join(map(str, aliases))}\n" if aliases else "") + (f"标签: {', '.join(map(str, tags))}\n" if tags else "") + (f"摘要: {abstract}\n" if abstract else "")
    clean = clean_markdown_for_embedding(body); full = meta + "正文:\n" + clean
    ts = float(_doc_value(doc_row, "updated_at_ts", time.time()) or 0)
    def make(cid: str, heading: str, kind: Literal["doc", "summary", "section"], text: str) -> ChunkSpec: return ChunkSpec(cid, path, heading, kind, text, _hash(text), len(text), ts)
    if len(clean) <= split_threshold: return [make(f"{path}#doc", "", "doc", full)]
    headings = list(re.finditer(r"^##\s+(.+?)\s*$", body, re.M)); summary = meta + "章节目录:\n" + "\n".join(f"- {m.group(1).strip()}" for m in headings)
    chunks = [make(f"{path}#summary", "", "summary", summary)]
    boundaries = [(m.start(), m.group(1).strip()) for m in headings]
    if not boundaries: boundaries = [(0, "")]
    for i, (start, heading) in enumerate(boundaries):
        part = body[start:(boundaries[i + 1][0] if i + 1 < len(boundaries) else len(body))]
        c = clean_markdown_for_embedding(part)
        if len(c) <= split_threshold: chunks.append(make(f"{path}#sec:{i}", heading, "section", meta + f"章节: {heading}\n" + c)); continue
        hs = list(re.finditer(r"^###\s+(.+?)\s*$", part, re.M))
        subs = [(m.start(), m.group(1).strip()) for m in hs] or [(0, heading)]
        for j, (s, subheading) in enumerate(subs):
            sub = clean_markdown_for_embedding(part[s:(subs[j + 1][0] if j + 1 < len(subs) else len(part))])
            if len(sub) <= split_threshold: chunks.append(make(f"{path}#sec:{i}:{j}", subheading, "section", meta + f"章节: {subheading}\n" + sub)); continue
            step, overlap = 1850, 160
            for k, pos in enumerate(range(0, len(sub), step - overlap)):
                piece = sub[pos:pos + step]
                if not piece: break
                chunks.append(make(f"{path}#sec:{i}:{j}:{k}", subheading, "section", meta + f"章节: {subheading}\n" + piece))
                if pos + step >= len(sub): break
    return chunks


def extract_rerank_passage(doc_row: Mapping[str, Any], query: str, *, matched_section: str = "", max_chars: int = 1400) -> str:
    body = clean_markdown_for_embedding(str(_doc_value(doc_row, "body_text", _doc_value(doc_row, "body", "")))); path = str(_doc_value(doc_row, "path")); title = str(_doc_value(doc_row, "title", Path(path).stem)); abstract = str(_doc_value(doc_row, "abstract", "")); prefix = f"[path] {path} [type] {_doc_value(doc_row, 'concept_type', _doc_value(doc_row, 'type', ''))} {title}\n"
    if matched_section:
        raw = str(_doc_value(doc_row, "body_text", _doc_value(doc_row, "body", "")))
        match = re.search(rf"^(#{2,3})\s+{re.escape(matched_section)}\s*$", raw, re.M)
        if match:
            level = len(match.group(1))
            end = len(raw)
            for heading in re.finditer(r"^(#{1,6})\s+.+?$", raw[match.end():], re.M):
                if len(heading.group(1)) <= level:
                    end = match.end() + heading.start()
                    break
            body = clean_markdown_for_embedding(raw[match.start():end])
        text = prefix + f"章节: {matched_section}\n摘要: {abstract}\n" + body
        return text[:max_chars]
    text = prefix + (f"摘要: {abstract}\n" if abstract else "") + body
    if len(text) <= max_chars: return text
    terms = re.findall(r"[\w\u3400-\u9fff]+", query.lower())
    best_pos, best_score = 0, -1
    lowered = body.lower()
    for term in terms:
        pos = lowered.find(term)
        if pos >= 0:
            score = lowered.count(term)
            if score > best_score:
                best_pos, best_score = pos, score
    header = prefix + (f"摘要: {abstract}\n" if abstract else "")
    budget = max(1, max_chars - len(header))
    start = max(0, min(best_pos - budget // 3, max(0, len(body) - budget)))
    return header + body[start:start + budget]


class CircuitBreaker:
    def __init__(self, failures: int = 3, cooldown_s: float = 60.0): self.failures = failures; self.cooldown_s = cooldown_s; self.count = 0; self.opened_at = 0.0; self._lock = threading.Lock()
    def allow(self) -> bool:
        with self._lock:
            if not self.opened_at: return True
            if time.monotonic() - self.opened_at >= self.cooldown_s: self.opened_at = 0.0; self.count = 0; return True
            return False
    def success(self) -> None:
        with self._lock: self.count = 0; self.opened_at = 0.0
    def failure(self, *, immediate: bool = False) -> None:
        with self._lock:
            self.count += 1
            if immediate or self.count >= self.failures: self.opened_at = time.monotonic()


class VectorStore:
    """Small public facade for the on-disk vector bundle."""

    def __init__(self, wiki_root: Path, *, dimension: int | None = None) -> None:
        self.wiki_root = Path(wiki_root).expanduser().resolve()
        self.runtime = self.wiki_root / ".okf"
        self.path = self.runtime / "vectors.sqlite3"
        self.lock_path = self.runtime / "vectors.lock"
        self.dimension = dimension

    def status(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"exists": False, "model": None, "dimension": None, "chunks": 0, "documents": 0}
        try:
            with sqlite3.connect(self.path) as conn:
                meta = dict(conn.execute("SELECT key,value FROM vec_meta"))
                return {"exists": True, "model": meta.get("model"),
                        "dimension": int(meta["dimension"]) if meta.get("dimension") else None,
                        "chunks": int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]),
                        "documents": int(conn.execute("SELECT COUNT(DISTINCT doc_path) FROM chunks").fetchone()[0])}
        except (OSError, sqlite3.Error, ValueError):
            return {"exists": False, "model": None, "dimension": None, "chunks": 0, "documents": 0}

    def load(self) -> tuple[list[dict[str, Any]], int]:
        return _load_vectors(self.wiki_root)

    def embed(self, *, force: bool = False, config: EmbeddingConfig | None = None) -> dict[str, Any]:
        return embed_bundle(self.wiki_root, force=force, embedding_config=config)


class _HttpClient:
    _pool_lock = threading.Lock()
    _pool: dict[tuple[str, int, str], list[http.client.HTTPConnection]] = {}

    def __init__(self, base_url: str, api_key: str, timeout_ms: int, bypass_proxy: bool = True, proxy: str = ""):
        self.url = urlparse(base_url)
        self.api_key = api_key
        self.timeout = timeout_ms / 1000
        self.bypass_proxy = bypass_proxy
        self.proxy = proxy

    @classmethod
    def _acquire(cls, conn_key: tuple[str, int, str], timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        with cls._pool_lock:
            bucket = cls._pool.get(conn_key)
            if bucket:
                conn = bucket.pop()
                conn.timeout = timeout
                return conn, True
        host, port, scheme = conn_key
        conn = http.client.HTTPSConnection(host, port, timeout=timeout) if scheme == "https" else http.client.HTTPConnection(host, port, timeout=timeout)
        return conn, False

    @classmethod
    def _release(cls, conn_key: tuple[str, int, str], conn: http.client.HTTPConnection) -> None:
        with cls._pool_lock:
            bucket = cls._pool.setdefault(conn_key, [])
            if len(bucket) < 8:
                bucket.append(conn)
                return
        try:
            conn.close()
        except Exception:
            pass

    def post(self, payload: dict[str, Any]) -> dict[str, Any]:
        target = urlparse(self.proxy) if self.proxy else self.url
        host = target.hostname or ""
        port = target.port or (443 if target.scheme == "https" else 80)
        path = self.url.geturl() if self.proxy else (self.url.path or "/")
        req_path = path + (("?" + self.url.query) if (not self.proxy and self.url.query) else "")
        body = json.dumps(payload, ensure_ascii=False).encode()
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        conn_key = (host, port, target.scheme)
        for attempt in range(2):
            conn, reused = self._acquire(conn_key, self.timeout)
            try:
                conn.request("POST", req_path, body, headers)
                response = conn.getresponse()
                data = response.read()
                keep = (response.getheader("Connection") or "").lower() != "close" and not response.will_close
                if response.status >= 400:
                    if keep:
                        self._release(conn_key, conn)
                    else:
                        conn.close()
                    error = RuntimeError(f"HTTP {response.status}")
                    error.status = response.status  # type: ignore[attr-defined]
                    raise error
                parsed = json.loads(data.decode("utf-8"))
                if keep:
                    self._release(conn_key, conn)
                else:
                    conn.close()
                return parsed
            except Exception as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                # Retry once transparently if an idle pooled keep-alive socket was closed by server
                if reused and attempt == 0 and getattr(exc, "status", None) is None:
                    continue
                raise
        raise RuntimeError("http request failed")


_breakers: dict[tuple[str, str], CircuitBreaker] = {}
_breakers_lock = threading.Lock()
_embed_breaker = CircuitBreaker(); _rerank_breaker = CircuitBreaker()
_query_cache: OrderedDict[tuple[Any, ...], list[list[float]]] = OrderedDict(); _cache_lock = threading.Lock()
_matrix_cache: dict[tuple[str, int, int], tuple[list[dict[str, Any]], int, Any]] = {}
_matrix_cache_lock = threading.Lock()
_usage_local = threading.local()

def _api_key(env_name: str, fallback: str | None = None) -> str: return os.environ.get(env_name, "") or (os.environ.get(fallback, "") if fallback else "")


def _breaker(kind: str, provider: str, base_url: str) -> CircuitBreaker:
    key = (kind, provider + "|" + base_url)
    with _breakers_lock:
        return _breakers.setdefault(key, CircuitBreaker())

def _embedding_request(texts: list[str], cfg: EmbeddingConfig, text_type: str, *, use_breaker: bool = True) -> list[list[float]]:
    key = _api_key(cfg.api_key_env)
    breaker = _breaker("embedding", cfg.provider, cfg.base_url)
    if not key or (use_breaker and not breaker.allow()): raise RuntimeError("embedding unavailable")
    client = _HttpClient(cfg.base_url, key, cfg.query_timeout_ms if text_type == "query" else cfg.embed_timeout_ms, cfg.bypass_proxy, cfg.proxy)
    if cfg.provider == "openai": payload = {"model": cfg.model, "input": texts, "dimensions": cfg.dimension}
    else:
        params: dict[str, Any] = {"text_type": text_type, "dimension": cfg.dimension}
        if text_type == "query" and cfg.query_instruct: params["instruct"] = cfg.query_instruct
        payload = {"model": cfg.model, "input": {"texts": texts}, "parameters": params}
    try:
        data = client.post(payload)
        if cfg.provider == "openai": items = sorted(data.get("data", []), key=lambda x: x.get("index", 0)); vectors = [x["embedding"] for x in items]
        else: items = sorted(data.get("output", {}).get("embeddings", []), key=lambda x: x.get("text_index", 0)); vectors = [x["embedding"] for x in items]
        if len(vectors) != len(texts): raise RuntimeError("embedding response length mismatch")
        usage = data.get("usage", {}) if isinstance(data, dict) else {}
        _usage_local.total_tokens = int(usage.get("total_tokens", 0) or 0)
        if use_breaker:
            _embed_breaker.success(); breaker.success()
        return vectors
    except Exception as exc:
        status = getattr(exc, "status", None)
        if use_breaker:
            breaker.failure(immediate=status in {401, 403})
            _embed_breaker.failure(immediate=status in {401, 403})
            with _cache_lock:
                for cache_key in list(_query_cache):
                    if cache_key[:3] == (cfg.provider, cfg.model, cfg.dimension):
                        _query_cache.pop(cache_key, None)
        raise


def _norm(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0; return [x / n for x in v]

def _dot(a: list[float], b: list[float]) -> float: return sum(x * y for x, y in zip(a, b))

def embed_bundle(wiki_root: Path, *, force: bool = False, embedding_config: EmbeddingConfig | None = None) -> dict[str, Any]:
    from . import core
    cfg = embedding_config or load_embedding_config(); started = time.monotonic(); root = core.discover_wiki_root(explicit=wiki_root)
    if not cfg.enabled: return {"status": "disabled", "model": cfg.model, "provider": cfg.provider, "dimension": cfg.dimension, "documents": 0, "chunks": 0, "embedded": 0, "reused": 0, "removed": 0, "tokens": 0, "elapsed_ms": 0.0, "index_path": str(root / ".okf" / "vectors.sqlite3")}
    db = core.runtime_paths(root)[1]
    if not db.is_file(): core.sync_index(root)
    with core.connect(db, read_only=True) as conn: rows = list(conn.execute("SELECT * FROM documents"))
    rows = [r for r in rows if any(str(r["path"]).startswith(scope + "/") for scope in cfg.include_scopes) and not any(str(r["path"]).startswith(p) for p in cfg.exclude_paths)]
    runtime = root / ".okf"; core.secure_runtime(runtime); vdb = runtime / "vectors.sqlite3"; lock = runtime / "vectors.lock"
    if vdb.is_symlink() or lock.is_symlink():
        raise ValueError("vector index files must not be symbolic links")
    tokens = 0
    with lock.open("a+") as fh:
        os.fchmod(fh.fileno(), 0o600); import fcntl; fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        conn = sqlite3.connect(vdb)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS vec_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS chunks(chunk_id TEXT PRIMARY KEY,doc_path TEXT NOT NULL,section_heading TEXT NOT NULL DEFAULT '',chunk_kind TEXT NOT NULL,text_hash TEXT NOT NULL,char_len INTEGER NOT NULL,embedding BLOB NOT NULL,updated_at_ts REAL NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS chunks_doc_path ON chunks(doc_path)")
            conn.execute("CREATE INDEX IF NOT EXISTS chunks_text_hash ON chunks(text_hash)")
            old_meta = dict(conn.execute("SELECT key,value FROM vec_meta"))
            identity = {"vector_schema_version": "1", "provider": cfg.provider, "model": cfg.model, "dimension": str(cfg.dimension), "dtype": "float16", "normalize": "l2", "chunker_version": "v1-adaptive-h2-2000"}
            rebuild = force or any(old_meta.get(k) != v for k, v in identity.items())
            if rebuild:
                conn.execute("DELETE FROM chunks")
                conn.execute("DELETE FROM vec_meta")
                conn.executemany("INSERT INTO vec_meta VALUES (?,?)", identity.items())
                conn.commit()
            chunks = [c for r in rows for c in build_chunks_for_document(r)]; reused = embedded = 0
            old_ids = {r[0] for r in conn.execute("SELECT chunk_id FROM chunks")}
            existing_hash: dict[str, bytes] = {r[0]: r[1] for r in conn.execute("SELECT text_hash,embedding FROM chunks")}
            wanted = {c.chunk_id for c in chunks}; pending = []
            for c in chunks:
                row = conn.execute("SELECT text_hash,embedding FROM chunks WHERE chunk_id=?", (c.chunk_id,)).fetchone()
                blob = row[1] if row and row[0] == c.text_hash else existing_hash.get(c.text_hash)
                if blob is not None and len(blob) == cfg.dimension * 2:
                    conn.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?,?,?,?,?)", (c.chunk_id, c.doc_path, c.section_heading, c.chunk_kind, c.text_hash, c.char_len, blob, c.updated_at_ts))
                    reused += 1
                else:
                    pending.append(c)
            from concurrent.futures import ThreadPoolExecutor, as_completed
            batches = [pending[i:i + cfg.batch_size] for i in range(0, len(pending), cfg.batch_size)]
            def embed_batch(batch: list[ChunkSpec]) -> tuple[list[ChunkSpec], list[list[float]], int]:
                last: Exception | None = None
                for attempt in range(5):
                    try:
                        vectors = _embedding_request([c.text for c in batch], cfg, "document", use_breaker=False)
                        return batch, vectors, int(getattr(_usage_local, "total_tokens", 0))
                    except Exception as exc:
                        last = exc
                        status = getattr(exc, "status", None)
                        if status not in {429, 500, 502, 503, 504} and not isinstance(exc, (ConnectionError, TimeoutError, OSError)):
                            break
                        if attempt < 4:
                            time.sleep(0.6 * (2 ** attempt))
                raise last or RuntimeError("embedding batch failed")
            with ThreadPoolExecutor(max_workers=cfg.max_concurrency) as pool:
                futures = [pool.submit(embed_batch, batch) for batch in batches]
                for future in as_completed(futures):
                    batch, vectors, batch_tokens = future.result()
                    tokens += batch_tokens
                    for c, v in zip(batch, vectors):
                        blob = struct.pack("<" + "e" * cfg.dimension, *_norm(v))
                        conn.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?,?,?,?,?)", (c.chunk_id, c.doc_path, c.section_heading, c.chunk_kind, c.text_hash, c.char_len, blob, c.updated_at_ts))
                        embedded += 1
                    conn.commit()
            removed = len(old_ids - wanted)
            conn.execute("DELETE FROM chunks WHERE chunk_id NOT IN (%s)" % (",".join("?" for _ in wanted) or "''"), tuple(wanted))
            meta = {**identity, "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "doc_count": str(len(rows)), "chunk_count": str(len(chunks))}
            conn.execute("DELETE FROM vec_meta")
            conn.executemany("INSERT INTO vec_meta VALUES (?,?)", meta.items())
            conn.commit()
        finally:
            conn.close()
        os.chmod(vdb, 0o600)
    return {"status":"ok","model":cfg.model,"provider":cfg.provider,"dimension":cfg.dimension,"documents":len(rows),"chunks":len(chunks),"embedded":embedded,"reused":reused,"removed":max(0,int(removed)),"tokens":tokens,"elapsed_ms":round((time.monotonic()-started)*1000,3),"index_path":str(vdb)}


def _load_vectors(root: Path) -> tuple[list[dict[str, Any]], int]:
    vdb = root / ".okf" / "vectors.sqlite3"
    if not vdb.is_file(): return [], 0
    stat = vdb.stat()
    cache_key = (str(vdb), stat.st_mtime_ns, stat.st_size)
    with _matrix_cache_lock:
        cached = _matrix_cache.get(cache_key)
        if cached is not None:
            return cached[0], cached[1]
    with sqlite3.connect(vdb) as conn:
        meta = dict(conn.execute("SELECT key,value FROM vec_meta")); dim = int(meta.get("dimension", 0)); rows = []
        for cid, path, heading, kind, blob, ts in conn.execute("SELECT chunk_id,doc_path,section_heading,chunk_kind,embedding,updated_at_ts FROM chunks"):
            vals = list(struct.unpack("<" + "e" * dim, blob)); rows.append({"chunk_id":cid,"path":path,"section_heading":heading,"chunk_kind":kind,"vector":vals,"tie_ts":float(ts or 0)})
    matrix = np.asarray([row["vector"] for row in rows], dtype="float32") if np is not None and rows else None
    with _matrix_cache_lock:
        _matrix_cache.clear()
        _matrix_cache[cache_key] = (rows, dim, matrix)
    return rows, dim


def embed_bundle_queries(queries: list[str], cfg: EmbeddingConfig) -> list[list[float]]: # public helper used by core
    key = (cfg.provider,cfg.model,cfg.dimension,tuple(queries))
    with _cache_lock:
        if key in _query_cache:
            value = _query_cache.pop(key); _query_cache[key] = value
            _usage_local.cache_hit = 1
            return value
    _usage_local.cache_hit = 0
    result = [_norm(v) for v in _embedding_request(queries, cfg, "query")]
    with _cache_lock:
        _query_cache[key] = result
        while len(_query_cache) > 512: _query_cache.popitem(last=False)
    return result


class _DenseResults(list):
    def __init__(self, items: list[dict[str, Any]], *, cache_hits: int = 0) -> None:
        super().__init__(items)
        self.cache_hits = cache_hits


def rank_dense_queries(
    root: Path,
    queries: list[str],
    *,
    embedding_config: EmbeddingConfig | None = None,
    allowed_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    cfg = embedding_config or load_embedding_config();
    if not cfg.enabled: return _DenseResults([])
    all_vectors, dim = _load_vectors(root)
    if not all_vectors or dim != cfg.dimension: return _DenseResults([])
    qvecs = embed_bundle_queries(queries, cfg); cache_hits = int(getattr(_usage_local, "cache_hit", 0)); best: dict[str, dict[str, Any]] = {}
    if allowed_paths is not None:
        selected_pairs = [(i, item) for i, item in enumerate(all_vectors) if item["path"] in allowed_paths]
        if not selected_pairs:
            return []
    else:
        selected_pairs = list(enumerate(all_vectors))
    blocked: set[str] = set()
    try:
        from . import core
        subjects = set().union(*(core.relationship_subjects(q) for q in queries))
        if subjects:
            db = core.runtime_paths(root)[1]
            with core.connect(db, read_only=True) as conn:
                for row in conn.execute("SELECT * FROM documents"):
                    if any(not core._row_contains_subject(row, subject) for subject in subjects):
                        blocked.add(row["path"])
    except Exception:
        blocked = set()
    matrix = None
    vdb = root / ".okf" / "vectors.sqlite3"
    try:
        st = vdb.stat()
        cached = _matrix_cache.get((str(vdb), st.st_mtime_ns, st.st_size))
        matrix = cached[2] if cached else None
    except OSError:
        pass
    if np is not None and matrix is not None:
        selected_idx = [i for i, _ in selected_pairs]
        scores = matrix[selected_idx, :] @ np.asarray(qvecs, dtype="float32").T
        for j, (_, item) in enumerate(selected_pairs):
            if item["path"] in blocked:
                continue
            cos = float(np.max(scores[j, :]))
            current = best.get(item["path"])
            if current is None or cos > current["semantic"]:
                best[item["path"]] = {**item, "semantic": cos}
    else:
        for qv in qvecs:
            for _, item in selected_pairs:
                if item["path"] in blocked:
                    continue
                cos = _dot(qv, item["vector"]); current = best.get(item["path"])
                if current is None or cos > current["semantic"]: best[item["path"]] = {**item, "semantic": cos}
    for item in best.values():
        if item.get("chunk_kind") == "section" and item.get("section_heading"):
            item["matched_section"] = item["section_heading"]
        else:
            item["matched_section"] = None
    return _DenseResults(sorted(best.values(), key=lambda x: (-x["semantic"], -x["tie_ts"], x["path"])), cache_hits=cache_hits)


def fuse_hybrid_single_query(
    lexical_candidates: list[Mapping[str, Any]],
    vector_candidates: Mapping[str, Any] | list[Mapping[str, Any]],
    cfg: EmbeddingConfig | None = None,
    *legacy: Any,
    indexed_vec_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    # Accept the historical positional form (..., indexed_paths, cfg) while
    # keeping the documented keyword-only indexed_vec_paths contract.
    if legacy:
        indexed_vec_paths = set(vector_candidates) if indexed_vec_paths is None and isinstance(vector_candidates, Mapping) else indexed_vec_paths
        cfg = legacy[0]
    if isinstance(vector_candidates, Mapping):
        vector_candidates = [{"path": path, "semantic": value} for path, value in vector_candidates.items()]
    cfg = cfg or load_embedding_config()
    if indexed_vec_paths is None:
        indexed_vec_paths = {str(x.get("path")) for x in vector_candidates}
    vec_map = {
        str(x["path"]): float(x.get("semantic", x.get("cos", x.get("cosine", 0.0))))
        for x in vector_candidates
    }
    vec_details = {str(x["path"]): x for x in vector_candidates}
    top1 = max(vec_map.values(), default=0.0); exact_names = {"exact-title-or-alias", "title-or-alias-phrase"}; result = []
    lexical_by_path = {str(x["path"]): x for x in lexical_candidates}
    ordered_paths = list(lexical_by_path)
    ordered_paths.extend(path for path in vec_map if path not in lexical_by_path)
    eligible = [
        p for p in vec_map
        if vec_map[p] >= cfg.min_cosine and vec_map[p] >= top1 - cfg.rel_cosine_drop
    ]
    eligible.sort(key=lambda p: (-vec_map[p], p))
    eligible_rank = {p: idx for idx, p in enumerate(eligible[:30], 1)}
    for lr, path in enumerate(ordered_paths, 1):
        item = lexical_by_path.get(path, {"path": path, "lexical": 0.0, "reasons": []})
        path = str(item["path"]); lex = float(item.get("lexical", item.get("lex_score", item.get("score", 0.0)))); reasons = set(item.get("reasons", item.get("matched", []))); exact = bool(reasons & exact_names); cos = vec_map.get(path, 0.0)
        if path in indexed_vec_paths and not exact and lex < cfg.dual_gate_lex_floor and cos < cfg.min_cosine: continue
        pure_vector = path not in lexical_by_path
        lex_conf = 1.0 if exact else max(.15, min(1.0, lex / cfg.lex_conf_ref))
        score = 0.0 if pure_vector else lex_conf / (cfg.rrf_k_lex + lr)
        if exact:
            score += cfg.exact_title_bonus
        vrank = eligible_rank.get(path)
        if vrank is not None:
            score += (0.85 + 0.50 * max(0.0, min(1.0, (cos - cfg.min_cosine) / 0.25))) / (cfg.rrf_k_vec + vrank)
        detail = vec_details.get(path, {})
        result.append({
            **item, "score": score, "lexical": lex, "semantic": cos if path in vec_map else None,
            "matched_section": (detail.get("matched_section") or detail.get("section_heading"))
                if detail.get("chunk_kind") == "section" and (detail.get("matched_section") or detail.get("section_heading")) else None,
            "is_exact": exact, "lex_rank": lr,
            "tie_ts": float(item.get("tie_ts", item.get("updated_at_ts", detail.get("tie_ts", 0.0))) or 0.0),
        })
    result.sort(key=lambda x: (-round(x["score"], 8), -x["tie_ts"], x["path"])); return result


def should_trigger_rerank(candidates: list[Mapping[str, Any]], cfg: RerankConfig | None = None) -> bool:
    cfg = cfg or load_rerank_config()
    if cfg.mode == "off" or len(candidates) < 2: return False
    if cfg.mode == "always": return True
    if len(candidates) < cfg.auto_min_candidates: return False
    first = candidates[0];
    if first.get("is_exact") and int(first.get("lex_rank", 0)) == 1 and float(first.get("lexical", first.get("lex_score", 0))) >= cfg.auto_skip_exact_lex_score: return False
    paths = [str(c.get("path")) for c in candidates]; lex_top = min(candidates, key=lambda c: int(c.get("lex_rank", 999))).get("path"); vecs = [c for c in candidates if c.get("semantic") is not None]; vec_top = max(vecs, key=lambda c: float(c.get("semantic", 0))).get("path") if vecs else None
    return (lex_top != vec_top and vec_top is not None) or float(max(c.get("lexical", c.get("lex_score", 0)) for c in candidates)) < cfg.auto_weak_lex_threshold or float(candidates[1].get("score", 0)) / max(float(first.get("score", 0)), 1e-9) >= cfg.auto_close_score_ratio


def episodic_decay(path: str, tie_ts: float = 0.0) -> float:
    if not str(path).startswith("episodic/"):
        return 1.0
    try:
        from . import core
        event_ts = core._episodic_event_ts(str(path), float(tie_ts or 0.0))
        age_days = max(0.0, (time.time() - event_ts) / 86400.0)
        return max(0.90, 2.0 ** (-age_days / 45.0))
    except Exception:
        return 0.90


def rerank_candidates(root: Path, candidates: list[Mapping[str, Any]], queries: list[str], *, rerank_config: RerankConfig | None = None, documents: Mapping[str, Mapping[str, Any]] | None = None, return_trace: bool = False) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], dict[str, Any]]:
    cfg = rerank_config or load_rerank_config(); base = [dict(c) for c in candidates]
    started = time.monotonic()
    trace = {"stage": "rerank", "mode": cfg.mode, "triggered": False, "used": False,
             "fallback": None, "latency_ms": 0.0, "candidate_count": len(base)}
    def done(value: list[dict[str, Any]]) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], dict[str, Any]]:
        trace["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
        return (value, trace) if return_trace else value
    if not should_trigger_rerank(base, cfg):
        return done(base)
    trace["triggered"] = True
    key = _api_key(cfg.api_key_env, "MNEME_EMBEDDING_API_KEY");
    breaker = _breaker("rerank", cfg.provider, cfg.base_url)
    if not key or not breaker.allow():
        trace["fallback"] = "circuit_open" if key else "missing_api_key"
        return done(base)
    docs = documents or {}; chosen = base[:cfg.top_n_candidates]; passages = [extract_rerank_passage(docs.get(c["path"], c), " ; ".join(queries), matched_section=str(c.get("matched_section") or ""), max_chars=cfg.max_doc_chars) for c in chosen]
    if cfg.provider == "openai":
        payload = {"model": cfg.model, "query": " ; ".join(queries), "documents": passages,
                   "top_n": len(passages), "return_documents": False}
        if cfg.instruct: payload["instruct"] = cfg.instruct
    else:
        payload = {"model":cfg.model,"input":{"query":" ; ".join(queries),"documents":passages},"parameters":{"top_n":len(passages),"return_documents":False}}
        if cfg.instruct: payload["parameters"]["instruct"] = cfg.instruct
    try:
        data = _HttpClient(cfg.base_url,key,cfg.timeout_ms,cfg.bypass_proxy,cfg.proxy).post(payload); rows = data.get("output",{}).get("results",[]) if cfg.provider == "dashscope" else data.get("results",[]); scores = {int(r["index"]):float(r.get("relevance_score",r.get("score",0))) for r in rows}; order = sorted(range(len(chosen)), key=lambda i: (-scores.get(i,0), chosen[i].get("path",""))); rr = {idx: rank for rank, idx in enumerate(order,1)}
        for i,c in enumerate(chosen):
            raw = scores.get(i, 0.0)
            c["rerank"] = round(raw, 6)
            c["score"] = 1/(cfg.rrf_k + i + 1) + (cfg.rrf_weight/(cfg.rrf_k + rr[i]) if i in rr else 0) + (.012 if c.get("is_exact") else 0)
            c["score"] += .012 if c.get("verified") else 0.0
            c["score"] *= episodic_decay(str(c.get("path", "")), float(c.get("tie_ts", 0.0)))
        base[:len(chosen)] = chosen; base.sort(key=lambda c: (-round(float(c.get("score",0)),8), -float(c.get("tie_ts",0)), c.get("path",""))); _rerank_breaker.success(); breaker.success(); trace["used"] = True; return done(base)
    except Exception as exc:
        status = getattr(exc, "status", None)
        _rerank_breaker.failure(immediate=status in {401, 403}); breaker.failure(immediate=status in {401, 403})
        trace["fallback"] = "http_error" if status else type(exc).__name__
        return done(base)


_embed_timers: dict[str, threading.Timer] = {}
_embed_timers_lock = threading.Lock()


def schedule_background_embed(*args: Any, **kwargs: Any) -> None:
    delay = float(kwargs.pop("delay", 2.0))
    key = str(Path(args[0]).resolve()) if args else "default"
    def _run() -> None:
        try:
            embed_bundle(*args, **kwargs)
        except Exception:
            pass
    with _embed_timers_lock:
        previous = _embed_timers.get(key)
        if previous is not None:
            previous.cancel()
        timer = threading.Timer(delay, _run)
        timer.daemon = True
        _embed_timers[key] = timer
        timer.start()


def cancel_background_embeds() -> None:
    with _embed_timers_lock:
        for timer in _embed_timers.values():
            timer.cancel()
        _embed_timers.clear()
