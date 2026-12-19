"""Local stdio MCP access to authorized Mneme OKF 0.3 memory bundles."""

import argparse
import asyncio
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from . import core

DEFAULT_INDEX = """---
title: Mneme Memory
okf_version: '0.3'
---

# Mneme Memory
"""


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
    if not path_str:
        return None
    return Path(path_str)


def resolve_root_info(
    explicit_root: Path | None = None,
    *,
    vault: str | None = None,
    cwd: Path | None = None,
    mcp_roots: list[Path] | None = None,
) -> ResolvedRoot:
    """Resolve the active Mneme bundle root in standard priority order:
    1. Named vault from user config (when `vault` is explicitly passed)
    2. Explicit --root CLI argument
    3. MNEME_MEMORY_DIR environment variable
    4. MCP client `roots/list` workspace `.mneme/` or OKF 0.3 `memory/`
    5. Current working directory `.mneme/` or OKF 0.3 `memory/`
    6. User global config ($XDG_CONFIG_HOME/mneme/config.toml -> default)
    7. XDG data fallback ($XDG_DATA_HOME/mneme/memory, auto-initialized)
    """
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


def make_server(root: Path | None = None, *, writable: bool = False):
    from mcp.server.fastmcp import Context, FastMCP
    from mcp.types import ClientCapabilities, RootsCapability, ToolAnnotations

    from .okf03 import uri

    fixed_root = _validate_bundle(root) if root is not None else None
    server = FastMCP("mneme")
    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    recovered_roots: set[Path] = set()
    roots_capability = ClientCapabilities(roots=RootsCapability())

    async def active_root(ctx: Context | None, vault: str | None = None) -> ResolvedRoot:
        mcp_roots: list[Path] | None = None
        if (
            fixed_root is None
            and not vault
            and ctx is not None
            and ctx.session.check_client_capability(roots_capability)
        ):
            try:
                res = await asyncio.wait_for(ctx.session.list_roots(), timeout=2.0)
                paths = [_file_uri_to_path(str(r.uri)) for r in getattr(res, "roots", [])]
                mcp_roots = [p for p in paths if p is not None]
            except Exception:
                mcp_roots = None
        info = resolve_root_info(fixed_root, vault=vault, mcp_roots=mcp_roots)
        _validate_bundle(info.path)
        return info

    @server.tool(annotations=read_only)
    async def mneme_info(ctx: Context | None = None, vault: str | None = None) -> dict[str, Any]:
        """Inspect the active Mneme memory bundle path, resolution source, writable flag, and configured vaults."""
        info = await active_root(ctx, vault=vault)
        cfg = load_user_config()
        return {
            "root": str(info.path),
            "source": info.source,
            "vault": info.vault,
            "writable": writable,
            "configured_vaults": sorted(cfg.vaults.keys()),
        }

    @server.tool(annotations=read_only)
    async def mneme_search(
        query: str,
        limit: int = 3,
        include_draft: bool = False,
        scope: Literal["current", "semantic", "episodic", "archive"] = "current",
        vault: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Search current memories. Use include_draft for duplicate checks and archive for past evidence."""
        target = (await active_root(ctx, vault=vault)).path
        if not query.strip() or not 1 <= limit <= 20:
            raise ValueError("provide a search term and a limit from 1 to 20")
        active = ("semantic", "episodic") if scope == "current" else (scope,)
        history = scope == "archive"
        result = core.query_index(
            target,
            query,
            limit=limit,
            active_prefixes=() if history else active,
            path_prefix="archive" if history else None,
            include_deprecated=history,
            include_draft=history or include_draft,
        )
        fields = ("title", "description", "type", "status", "governance", "matched")
        hits = [dict({key: hit[key] for key in fields}, path=uri(hit["path"])) for hit in result["results"]]
        return {"results": hits, "warnings": result["warnings"]}

    @server.tool(annotations=read_only)
    async def mneme_read_page(
        path: str,
        level: Literal["l0", "l1", "l2"] = "l2",
        vault: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Use a bundle path starting with /, e.g. /semantic/entities/you.md. Includes historical evidence. l2 returns the original page."""
        target = (await active_root(ctx, vault=vault)).path
        result = core.get_document(target, path, level)
        result["path"] = uri(result["path"])
        return result

    @server.tool(annotations=read_only)
    async def mneme_backlinks(
        path: str,
        vault: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List incoming references from concepts across this bundle, including historical pages."""
        target = (await active_root(ctx, vault=vault)).path
        return core.backlinks(target, path)

    if writable:
        from . import changes

        if fixed_root is not None:
            changes.recover(fixed_root)
            recovered_roots.add(fixed_root)

        @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
        async def mneme_save_pages(
            edits: list[changes.PageEdit],
            vault: str | None = None,
            ctx: Context | None = None,
        ) -> dict[str, Any]:
            """Save complete pages together. Every path must start with /, e.g. /episodic/2026/12/15.md. Use the mneme_read_page revision as expected, null to create."""
            target = (await active_root(ctx, vault=vault)).path
            if target not in recovered_roots:
                changes.recover(target)
                recovered_roots.add(target)
            return changes.save_pages(target, edits)

    return server


def main() -> None:
    parser = argparse.ArgumentParser(prog="mneme-mcp")
    parser.add_argument("--root", type=Path, default=None, help="optional explicit path of one authorized OKF 0.3 bundle")
    parser.add_argument("--writable", action="store_true", help="enable reviewed batch edits and recovery")
    args = parser.parse_args()
    try:
        fixed = args.root.expanduser().resolve(strict=True) if args.root is not None else None
        server = make_server(fixed, writable=args.writable)
    except ModuleNotFoundError as exc:
        parser.error(f"{exc}. Install wiki-retrieval[mcp] or use uv run --extra mcp")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
