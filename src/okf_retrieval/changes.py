"""Optimistic batch edits to trusted local OKF 0.3 bundles, under the retrieval lock."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import core, okf03

PENDING = ".mneme-pending.json"


@dataclass
class PageEdit:
    path: str
    content: str
    expected: str | None  # SHA-256 from read_page, or null for creation


def revision(text: str | None) -> str | None:
    return hashlib.sha256(text.encode()).hexdigest() if text is not None else None


def _page(root: Path, uri: str) -> Path:
    relative, _ = okf03.resolve(root, "index.md", uri)
    path = root / relative
    if (not uri.startswith("/") or urlsplit(uri).query or "#" in uri or path.suffix != ".md"
            or path.name in core.RESERVED_MARKDOWN or path.exists() and not path.is_file()):
        raise ValueError(f"expected an absolute concept URI without a fragment: {uri}")
    return path


def _content(path: Path) -> str | None:
    return path.read_bytes().decode() if path.exists() else None


def _replace(path: Path, text: str | None) -> None:
    if text is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".mneme-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode())
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _rollback(root: Path) -> None:
    pending = root / PENDING
    if pending.is_symlink():
        raise ValueError("invalid recovery manifest")
    if not pending.exists():
        return
    restored = {}
    conflicts = []
    for uri, entry in json.loads(pending.read_text(encoding="utf-8")).items():
        path = _page(root, uri)
        current = _content(path)
        if current == entry["before"]:
            continue
        if revision(current) != entry["after"]:
            conflicts.append(uri)
        else:
            restored[path] = entry["before"]
    if conflicts:
        raise ValueError("external edits block recovery: " + ", ".join(conflicts))
    for path, content in restored.items():
        _replace(path, content)
    core._sync_locked(root)
    pending.unlink()


def recover(root: Path) -> None:
    with core.bundle_lock(root, recovering=True):
        if not core.is_v03(root):
            raise ValueError("recovery requires an OKF 0.3 bundle")
        _rollback(root)


def save_pages(root: Path, edits: list[PageEdit]) -> dict:
    """Apply proposed page texts as a single batch. A retried completed batch is a no-op."""
    if not edits:
        raise ValueError("empty batch")
    with core.bundle_lock(root, recovering=True):
        if not core.is_v03(root):
            raise ValueError("writing requires an OKF 0.3 bundle")
        _rollback(root)
        plan = {}
        updates = {}
        seen = set()
        for edit in edits:
            path = _page(root, edit.path)
            if path in seen:
                raise ValueError(f"duplicate target: {edit.path}")
            seen.add(path)
            header, _ = okf03.read(edit.content)
            if any(not isinstance(header.get(k), str) or not header[k].strip() for k in ("title", "description")):
                raise ValueError(f"Mneme needs a title and description: {edit.path}")
            before = _content(path)
            if before == edit.content:
                continue
            if revision(before) != edit.expected:
                raise ValueError(f"version conflict: {edit.path}")
            if before is not None:
                okf03.read(before)  # do not overwrite a Markdown asset
            plan[edit.path] = {"before": before, "after": revision(edit.content)}
            updates[path] = edit.content
        if not plan:
            return {"saved": [], "fresh": core._sync_locked(root)["fresh"]}
        pending = root / PENDING
        _replace(pending, json.dumps(plan, ensure_ascii=False))
        try:
            for uri, entry in plan.items():
                path = _page(root, uri)
                if _content(path) != entry["before"]:
                    raise ValueError(f"changed during save: {uri}")
                _replace(path, updates[path])
            state = core._sync_locked(root)
            if not state["fresh"]:
                raise ValueError("index could not be refreshed")
            pending.unlink()
        except Exception:
            _rollback(root)
            raise
        return {"saved": list(plan), "fresh": True}
