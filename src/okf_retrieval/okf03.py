"""OKF 0.3 reader. All paths in the index are decoded, bundle-relative POSIX paths."""
from __future__ import annotations

import re
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterator
from urllib.parse import quote, unquote, urlsplit

from markdown_it import MarkdownIt
from ruamel.yaml import YAML, YAMLError

MARKDOWN = MarkdownIt("commonmark").enable("table")


class Asset(ValueError):
    """Markdown without a concept type."""


def read(raw: str) -> tuple[dict[str, Any], str]:
    raw = raw.replace("\r\n", "\n")
    if not raw.startswith("---\n"):
        raise Asset("no frontmatter")
    end = re.compile(r"^---(?:\n|\Z)", re.MULTILINE).search(raw, 4)
    if end is None:
        raise ValueError("unterminated YAML frontmatter")
    try:
        header = YAML(typ="safe").load(raw[4:end.start()])
    except YAMLError as exc:
        raise ValueError(f"invalid YAML frontmatter: {exc}") from exc
    if header is None or isinstance(header, dict) and not header.get("type"):
        raise Asset("no concept type")
    if not isinstance(header, dict) or not isinstance(header["type"], str) or not header["type"].strip():
        raise ValueError("type must be a non-empty string")
    for key in ("title", "description", "status", "generated", "stale_after"):
        if header.get(key) in (None, "", []):
            header.pop(key, None)
    return header, raw[end.end():]


def items(value: Any) -> list[Any]:
    if value is None or value == "":
        return []
    return value if isinstance(value, list) else [value]


def timestamp(value: Any) -> datetime:
    if isinstance(value, date) and not isinstance(value, datetime):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC)
    text = str(value).strip()
    if re.fullmatch(r"\d{4}-\d\d-\d\d", text):
        return datetime.fromisoformat(text).replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(text)
    if parsed.utcoffset() is None:
        raise ValueError("expected UTC offset")
    return parsed


def trust(header: dict, warnings: list[str]) -> str:
    generated = header.get("generated")
    changed = None
    if "generated" in header:
        if not isinstance(generated, dict) or not isinstance(generated.get("by"), str) or not generated["by"].strip():
            warnings.append("invalid generated.by, cannot establish current verification")
            return "unverified"
        else:
            try:
                changed = timestamp(generated.get("at"))
            except ValueError:
                warnings.append("missing or malformed generated.at, cannot establish current verification")
                return "unverified"
    tier = "unverified"
    for event in items(header.get("verified")):
        try:
            if not isinstance(event, dict) or not isinstance(event.get("by"), str) or not event["by"].strip():
                raise ValueError
            checked = timestamp(event.get("at"))
            if changed is not None and checked < changed:
                continue
        except ValueError:
            warnings.append("ignored verified entry without valid by and at")
            continue
        if re.fullmatch(r"human:\S+", event["by"]):
            tier = "human-reviewed"
        elif tier == "unverified":
            tier = "machine-confirmed"
    return tier


def uri(path: str) -> str:
    return "/" + quote(path)


def resolve(root: Path, source: str, value: str) -> tuple[str, str]:
    """Resolve one URI reference, even for a missing page. Never open a target."""
    ref = urlsplit(value)
    if ref.scheme or ref.netloc or value.startswith("//") or not value:
        raise ValueError("expected a bundle-local URI")
    if re.search(r"%(?![0-9a-fA-F]{2})", ref.path + ref.fragment):
        raise ValueError("invalid percent encoding")
    path = unquote(ref.path, errors="strict")
    if "\\" in path or "\0" in path or path.startswith("//"):
        raise ValueError("invalid bundle path")
    if not path:
        path = "/" + source
    parts = [] if path.startswith("/") else list(PurePosixPath(source).parent.parts)
    for part in path.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                raise ValueError("path escapes the bundle")
            parts.pop()
        elif part.startswith(".") or root.joinpath(*parts, part).is_symlink():
            raise ValueError("hidden paths and symbolic links are outside the readable scope")
        else:
            parts.append(part)
    if not parts:
        raise ValueError("expected a file path")
    return "/".join(parts), unquote(ref.fragment, errors="strict")


def references(header: dict, body: str) -> Iterator[tuple[str, str, str]]:
    """Yield URI, location and context. MarkdownIt resolves named references and skips code."""
    for key in ("resource", "computation", "superseded_by"):
        if key == "superseded_by" and header.get("status") != "deprecated":
            continue
        if isinstance(header.get(key), str):
            yield header[key], key, header[key]
    for key in ("executor", "attester", "sources"):
        for i, item in enumerate(items(header.get(key))):
            if isinstance(item, dict) and isinstance(item.get("resource"), str):
                label = f"sources[{i}]" if key == "sources" else key
                yield item["resource"], label + ".resource", item["resource"]
    for token in MARKDOWN.parse(body):
        if token.type == "inline":
            for child in token.children or ():
                if child.type == "link_open":
                    yield child.attrGet("href") or "", f"body:{token.map[0] + 1}", token.content[:240]


def edges(root: Path, source: str, header: dict, body: str) -> Iterator[tuple[str, ...]]:
    for value, location, context in references(header, body):
        try:
            target, fragment = resolve(root, source, value)
        except ValueError:
            continue
        if target.endswith(".md"):
            yield source, target, fragment, location, context
