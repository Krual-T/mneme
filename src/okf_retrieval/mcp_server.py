"""Local stdio MCP access to authorized Mneme OKF 0.3 memory bundles."""

import argparse
import asyncio
import os
import re
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from . import core
from .okf03 import uri

DEFAULT_INDEX = """---
title: Mneme Memory
okf_version: '0.3'
---

# Mneme Memory
"""

MCP_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "mneme_info",
        "description": "Inspect the active Mneme memory bundle root path, resolution source, and configured vaults.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {"vault": {"type": ["string", "null"], "default": None}},
            "additionalProperties": False,
        },
    },
    {
        "name": "mneme_search",
        "description": "Search Mneme memories by relevance or update time. Pass 1-4 phrasings or bilingual variants for one search intent (fused via RRF and deduplicated), or [] to list recent memories. Use separate parallel calls for unrelated topics.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 4,
                    "default": [],
                    "description": "0-4 phrasings or bilingual variants for one search intent; [] lists recent memories.",
                },
                "scope": {"type": "string", "enum": ["all", "semantic", "episodic", "archive"], "default": "all"},
                "sort_by": {"type": "string", "enum": ["relevance", "updated_at"]},
                "since": {"type": "string"},
                "until": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
                "include_draft": {"type": "boolean", "default": False},
                "include_file_path": {"type": "boolean", "default": False},
                "vault": {"type": ["string", "null"], "default": None},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "mneme_read",
        "description": "Read one to five Mneme pages as full Markdown, a heading outline, or one heading section.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 5},
                "mode": {"type": "string", "enum": ["outline", "section", "full"], "default": "full"},
                "section": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": 1, "default": 12000},
                "include_file_path": {"type": "boolean", "default": False},
                "vault": {"type": ["string", "null"], "default": None},
            },
            "required": ["paths"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mneme_graph",
        "description": "Inspect incoming and outgoing Mneme page references with one-line excerpts.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "vault": {"type": ["string", "null"], "default": None},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mneme_validate",
        "description": "Validate OKF 0.3 frontmatter, links, and bundle structure.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {"vault": {"type": ["string", "null"], "default": None}},
            "additionalProperties": False,
        },
    },
]


@dataclass(frozen=True)
class MnemeConfig:
    default: Path | None
    vaults: dict[str, Path]


@dataclass(frozen=True)
class ResolvedRoot:
    path: Path
    source: Literal["explicit", "vault", "env", "mcp-root", "workspace", "config", "xdg"]
    vault: str | None = None


def _xdg_config_home() -> Path:
    raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".config"


def _xdg_data_home() -> Path:
    raw = os.environ.get("XDG_DATA_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".local" / "share"


def _ensure_default_bundle(target: Path) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    index = target / "index.md"
    if not index.exists():
        index.write_text(DEFAULT_INDEX, encoding="utf-8")
    (target / "semantic").mkdir(exist_ok=True)
    (target / "episodic").mkdir(exist_ok=True)
    return target.resolve(strict=True)


def _discover_workspace_bundle(start: Path) -> Path | None:
    try:
        cur = start.resolve()
    except OSError:
        return None
    for parent in (cur, *cur.parents):
        for name in (".mneme", "memory"):
            candidate = parent / name
            try:
                if candidate.is_dir() and not candidate.is_symlink() and core.is_v03(candidate):
                    return candidate.resolve(strict=True)
            except (OSError, ValueError):
                continue
    return None


def load_user_config() -> MnemeConfig:
    cfg_path = _xdg_config_home() / "mneme" / "config.toml"
    if not cfg_path.is_file():
        return MnemeConfig(default=None, vaults={})
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    default_path: Path | None = None
    raw_default = data.get("default")
    if isinstance(raw_default, str) and raw_default.strip():
        default_path = Path(raw_default.strip()).expanduser().resolve(strict=True)
    vaults: dict[str, Path] = {}
    raw_vaults = data.get("vaults")
    if isinstance(raw_vaults, dict):
        for name, raw in raw_vaults.items():
            if isinstance(name, str) and isinstance(raw, str) and raw.strip():
                candidate = Path(raw.strip()).expanduser()
                if candidate.exists():
                    vaults[name] = candidate.resolve(strict=True)
    return MnemeConfig(default=default_path, vaults=vaults)


def _file_uri_to_path(uri_str: str) -> Path | None:
    parsed = urlparse(uri_str)
    if parsed.scheme != "file":
        return None
    path_str = unquote(parsed.path)
    return Path(path_str) if path_str else None


def resolve_root_info(
    explicit_root: Path | None = None,
    *,
    vault: str | None = None,
    cwd: Path | None = None,
    mcp_roots: list[Path] | None = None,
) -> ResolvedRoot:
    cfg = load_user_config()
    if vault:
        if vault not in cfg.vaults:
            available = ", ".join(sorted(cfg.vaults)) or "(none)"
            raise ValueError(f"unknown vault {vault!r}; configured vaults: {available}")
        return ResolvedRoot(path=cfg.vaults[vault], source="vault", vault=vault)
    if explicit_root is not None:
        return ResolvedRoot(path=explicit_root.expanduser().resolve(strict=True), source="explicit")
    env_dir = os.environ.get("MNEME_MEMORY_DIR", "").strip()
    if env_dir:
        return ResolvedRoot(path=Path(env_dir).expanduser().resolve(strict=True), source="env")
    if mcp_roots:
        for root_dir in mcp_roots:
            found = _discover_workspace_bundle(root_dir)
            if found is not None:
                return ResolvedRoot(path=found, source="mcp-root")
    workspace_bundle = _discover_workspace_bundle(cwd or Path.cwd())
    if workspace_bundle is not None:
        return ResolvedRoot(path=workspace_bundle, source="workspace")
    if cfg.default is not None:
        return ResolvedRoot(path=cfg.default, source="config")
    return ResolvedRoot(path=_ensure_default_bundle(_xdg_data_home() / "mneme" / "memory"), source="xdg")


def resolve_root(explicit_root: Path | None = None, *, cwd: Path | None = None) -> Path:
    return resolve_root_info(explicit_root, cwd=cwd).path


def _validate_bundle(root: Path) -> Path:
    if not root.is_absolute() or root.resolve(strict=True) != root or not core.is_v03(root):
        raise ValueError("supply the canonical absolute path of an OKF 0.3 bundle")
    return root


def _local_zone() -> Any:
    return datetime.now().astimezone().tzinfo


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, date):
        result = datetime.combine(value, time.min)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            result = datetime.combine(date.fromisoformat(text), time.min)
        else:
            try:
                result = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
    else:
        return None
    if result.tzinfo is None or result.utcoffset() is None:
        result = result.replace(tzinfo=_local_zone())
    return result.astimezone()


def _updated_at(document: core.Document) -> datetime:
    return core.document_updated_at(document.frontmatter, document.source.mtime_ns)


def _age(updated: datetime, now: datetime | None = None) -> str:
    current = now or datetime.now().astimezone()
    seconds = int((current - updated).total_seconds())
    if seconds < 0:
        seconds = abs(seconds)
        suffix = "in "
    else:
        suffix = ""
    if seconds < 60:
        value, unit = seconds, "s"
    elif seconds < 3600:
        value, unit = seconds // 60, "m"
    elif seconds < 86400:
        value, unit = seconds // 3600, "h"
    else:
        value, unit = seconds // 86400, "d"
    return f"{suffix}{max(1, value)}{unit}" if suffix else f"{max(1, value)}{unit} ago"


def _parse_bound(value: str | None, *, upper: bool = False) -> datetime | None:
    if value is None or not value.strip():
        return None
    text = value.strip().lower()
    relative = re.fullmatch(r"(\d+)d", text)
    if relative:
        return datetime.now().astimezone() - timedelta(days=int(relative.group(1)))
    parsed = _timestamp(text)
    if parsed is None:
        raise ValueError(f"invalid time bound: {value!r}")
    if upper and re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
    return parsed


def _load_document(root: Path, requested: str) -> tuple[str, core.Document]:
    path = core.resolve_document_path(root, requested)
    stat = path.stat()
    source = core.SourceFile(path, path.relative_to(root).as_posix(), stat.st_mtime_ns, stat.st_size)
    return source.relative, core.load_document(source, core.load_config(root))


def _summary(document: core.Document) -> str:
    return core.document_summary(document.description, document.abstract, document.body)


def _scope_options(scope: str) -> tuple[tuple[str, ...], str | None, bool, bool]:
    if scope == "all":
        return ("semantic", "episodic"), None, False, False
    if scope == "semantic":
        return ("semantic",), None, False, False
    if scope == "episodic":
        return ("episodic",), None, False, False
    if scope == "archive":
        return (), "archive", True, True
    raise ValueError(f"invalid scope: {scope!r}")


MAX_SEARCH_QUERIES = 4


def search_bundle(
    target: Path,
    *,
    queries: list[str] | None = None,
    scope: str = "all",
    sort_by: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 8,
    include_draft: bool = False,
    include_file_path: bool = False,
) -> dict[str, Any]:
    raw_queries = [] if queries is None else queries
    if not isinstance(raw_queries, list) or any(not isinstance(item, str) for item in raw_queries):
        raise ValueError("queries must be a list of strings")
    if len(raw_queries) > MAX_SEARCH_QUERIES:
        raise ValueError(f"queries must contain at most {MAX_SEARCH_QUERIES} search strings")
    cleaned_queries = [item.strip() for item in raw_queries if item.strip()]
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 20:
        raise ValueError("limit must be an integer from 1 to 20")
    if sort_by is None:
        sort_by = "updated_at" if not cleaned_queries else "relevance"
    if sort_by not in {"relevance", "updated_at"}:
        raise ValueError(f"invalid sort_by: {sort_by!r}")
    since_at = _parse_bound(since)
    until_at = _parse_bound(until, upper=True)
    active, path_prefix, include_deprecated, include_history_drafts = _scope_options(scope)
    result = core.search_index(
        target,
        cleaned_queries,
        limit=limit,
        active_prefixes=active,
        path_prefix=path_prefix,
        include_deprecated=include_deprecated,
        include_draft=include_history_drafts or include_draft,
        ignore_default_prefixes=False,
        sort_by=sort_by,
        since_ts=since_at.timestamp() if since_at is not None else None,
        until_ts=until_at.timestamp() if until_at is not None else None,
    )
    try:
        from . import vector
        vector_cfg = vector.load_embedding_config()
        vector_status = vector.VectorStore(target).status()
        index_path = core.runtime_paths(target)[1]
        stale_vectors = (
            not vector_status["exists"]
            or vector_status["documents"] < int(core.status_index(target).get("documents", 0))
            or (index_path.exists() and vector_status["exists"] and
                index_path.stat().st_mtime_ns > (target / ".okf" / "vectors.sqlite3").stat().st_mtime_ns)
        )
        if vector_cfg.enabled and vector_cfg.auto_embed_debounce_s > 0 and stale_vectors:
            vector.schedule_background_embed(
                target, delay=vector_cfg.auto_embed_debounce_s,
                embedding_config=vector_cfg,
            )
    except Exception:
        pass
    now = datetime.now().astimezone()
    local_tz = _local_zone()
    items: list[dict[str, Any]] = []
    for hit in result["results"]:
        relative = hit["path"]
        updated_ts = float(hit.get("updated_at_ts") or 0.0)
        updated_dt = datetime.fromtimestamp(updated_ts, tz=local_tz).astimezone()
        governance = hit.get("governance") or {}
        item: dict[str, Any] = {
            "path": uri(relative),
            "title": hit["title"],
            "summary": hit.get("summary") or "",
            "type": hit["type"],
            "updated_at": hit.get("updated_at") or updated_dt.isoformat(timespec="seconds"),
            "age": _age(updated_dt, now=now),
            "trust": governance.get("trust") or "unverified",
            "stale": bool(governance.get("stale")),
        }
        if include_file_path:
            item["file_path"] = str((target / relative).resolve())
        if hit.get("matched_section"):
            item["matched_section"] = hit["matched_section"]
        items.append(item)
    total_matched = int(result.get("total_matched", len(items)))
    return {
        "total_matched": total_matched,
        "truncated": total_matched > limit,
        "items": items,
        "warnings": result["warnings"],
    }


def _heading_entries(body: str) -> list[dict[str, Any]]:
    lines = body.splitlines(keepends=True)
    headings: list[tuple[int, int, str]] = []
    for index, line in enumerate(lines):
        match = core.HEADING_RE.match(line.rstrip("\r\n"))
        if match:
            headings.append((index, len(match.group(1)), match.group(2).strip()))
    result: list[dict[str, Any]] = []
    for position, (start, level, title) in enumerate(headings):
        end = len(lines)
        for candidate, candidate_level, _ in headings[position + 1 :]:
            if candidate_level <= level:
                end = candidate
                break
        result.append({"level": level, "title": title, "chars": len("".join(lines[start:end]))})
    return result


def _section_content(body: str, section: str) -> str:
    wanted = section.strip()
    if not wanted:
        raise ValueError("section is required when mode is 'section'")
    lines = body.splitlines(keepends=True)
    headings: list[tuple[int, int, str]] = []
    for index, line in enumerate(lines):
        match = core.HEADING_RE.match(line.rstrip("\r\n"))
        if match:
            headings.append((index, len(match.group(1)), match.group(2).strip()))
    for position, (start, level, title) in enumerate(headings):
        if not title.startswith(wanted):
            continue
        end = len(lines)
        for candidate, candidate_level, _ in headings[position + 1 :]:
            if candidate_level <= level:
                end = candidate
                break
        return "".join(lines[start:end])
    raise ValueError(f"section not found: {section!r}")


def read_bundle(
    target: Path,
    *,
    paths: list[str],
    mode: str = "full",
    section: str | None = None,
    max_chars: int = 12000,
    include_file_path: bool = False,
) -> dict[str, Any]:
    if not isinstance(paths, list) or not 1 <= len(paths) <= 5 or any(not isinstance(path, str) or not path.strip() for path in paths):
        raise ValueError("paths must contain 1 to 5 non-empty page paths")
    if mode not in {"outline", "section", "full"}:
        raise ValueError(f"invalid mode: {mode!r}")
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 1:
        raise ValueError("max_chars must be a positive integer")
    pages: list[dict[str, Any]] = []
    for requested in paths:
        relative, document = _load_document(target, requested)
        updated = _updated_at(document)
        page: dict[str, Any] = {
            "path": uri(relative),
            "title": document.title,
            "updated_at": updated.isoformat(timespec="seconds"),
            "age": _age(updated),
        }
        if mode == "outline":
            page["headings"] = _heading_entries(document.body)
            page["truncated"] = False
            page["total_chars"] = len(document.raw)
        else:
            content = document.raw if mode == "full" else _section_content(document.body, section or "")
            total_chars = len(content)
            page["content"] = content[:max_chars]
            page["truncated"] = total_chars > max_chars
            page["total_chars"] = total_chars
        if include_file_path:
            page["file_path"] = str(document.source.path.resolve())
        pages.append(page)
    return {"pages": pages}


def _one_line(value: Any, limit: int = 160) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def graph_bundle(target: Path, path: str) -> dict[str, Any]:
    raw = core.backlinks(target, path)
    backlinks: list[dict[str, Any]] = []
    for link in raw["links"]:
        source = link["source"]
        relative = source.lstrip("/")
        item: dict[str, Any] = {"path": source, "excerpt": _one_line(link.get("context"))}
        try:
            _, document = _load_document(target, relative)
        except ValueError:
            document = None
        if document is not None:
            item["title"] = document.title
            item["updated_at"] = _updated_at(document).isoformat(timespec="seconds")
        else:
            item["title"] = Path(relative).stem
        backlinks.append(item)
    outbound: list[dict[str, Any]] = []
    for link in raw.get("outbound", []):
        target_path = link["target"]
        item = {"path": target_path, "excerpt": _one_line(link.get("context"))}
        try:
            _, document = _load_document(target, target_path.lstrip("/"))
        except ValueError:
            document = None
        if document is not None:
            item["title"] = document.title
        outbound.append(item)
    return {"path": raw["path"], "backlinks": backlinks, "outbound": outbound}


def make_server(root: Path | None = None):
    from mcp.server.fastmcp import Context, FastMCP
    from mcp.types import ClientCapabilities, RootsCapability, ToolAnnotations
    from pydantic import Field

    fixed_root = _validate_bundle(root) if root is not None else None
    server = FastMCP("mneme")
    read_only = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
    roots_capability = ClientCapabilities(roots=RootsCapability())

    async def active_root(ctx: Context | None, vault: str | None = None) -> ResolvedRoot:
        mcp_roots: list[Path] | None = None
        if fixed_root is None and not vault and ctx is not None and ctx.session.check_client_capability(roots_capability):
            try:
                res = await asyncio.wait_for(ctx.session.list_roots(), timeout=2.0)
                paths = [_file_uri_to_path(str(item.uri)) for item in getattr(res, "roots", [])]
                mcp_roots = [path for path in paths if path is not None]
            except Exception:
                mcp_roots = None
        info = resolve_root_info(fixed_root, vault=vault, mcp_roots=mcp_roots)
        _validate_bundle(info.path)
        return info

    @server.tool(annotations=read_only)
    async def mneme_info(ctx: Context | None = None, vault: str | None = None) -> dict[str, Any]:
        info = await active_root(ctx, vault=vault)
        cfg = load_user_config()
        return {"root": str(info.path), "source": info.source, "vault": info.vault, "configured_vaults": sorted(cfg.vaults)}

    @server.tool(annotations=read_only)
    async def mneme_search(
        queries: list[str] = Field(
            default_factory=list,
            max_length=MAX_SEARCH_QUERIES,
            description="0-4 phrasings or bilingual variants for one search intent (fused via RRF and deduplicated); [] lists recent memories. Use separate parallel calls for unrelated topics.",
        ),
        scope: Literal["all", "semantic", "episodic", "archive"] = "all",
        sort_by: Literal["relevance", "updated_at"] | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 8,
        include_draft: bool = False,
        include_file_path: bool = False,
        vault: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Search Mneme memories by relevance or update time. Pass 1-4 phrasings for one intent (fused via RRF), or [] to list recent memories."""
        target = (await active_root(ctx, vault=vault)).path
        return search_bundle(
            target,
            queries=queries,
            scope=scope,
            sort_by=sort_by,
            since=since,
            until=until,
            limit=limit,
            include_draft=include_draft,
            include_file_path=include_file_path,
        )

    @server.tool(annotations=read_only)
    async def mneme_read(
        paths: list[str],
        mode: Literal["outline", "section", "full"] = "full",
        section: str | None = None,
        max_chars: int = 12000,
        include_file_path: bool = False,
        vault: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        target = (await active_root(ctx, vault=vault)).path
        return read_bundle(target, paths=paths, mode=mode, section=section, max_chars=max_chars, include_file_path=include_file_path)

    @server.tool(annotations=read_only)
    async def mneme_graph(path: str, vault: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
        target = (await active_root(ctx, vault=vault)).path
        return graph_bundle(target, path)

    @server.tool(annotations=read_only)
    async def mneme_validate(vault: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
        target = (await active_root(ctx, vault=vault)).path
        return core.validate_wiki(target)

    return server


def main() -> None:
    parser = argparse.ArgumentParser(prog="mneme-mcp")
    parser.add_argument("--root", type=Path, default=None, help="optional explicit path of one authorized OKF 0.3 bundle")
    args = parser.parse_args()
    try:
        fixed = args.root.expanduser().resolve(strict=True) if args.root is not None else None
        server = make_server(fixed)
    except ModuleNotFoundError as exc:
        parser.error(f"{exc}. Install wiki-retrieval[mcp] or use uv run --extra mcp")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    server.run(transport="stdio")

if __name__ == "__main__":
    main()
