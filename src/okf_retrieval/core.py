from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time
from pathlib import Path, PurePosixPath
from typing import Any

import yaml


SCHEMA_VERSION = 1
INDEX_SCHEMA_VERSION = "3"
RESERVED_MARKDOWN = {"index.md", "log.md"}
CONFIG_NAME = ".okf-retrieval.yaml"
DEFAULT_L1_LIMIT = 2400
SECTION_EXCERPT_LIMIT = 320
RACY_STAT_WINDOW_NS = 2_000_000_000
RECENCY_HALF_LIFE_DAYS = 45.0
EPISODIC_RECENCY_FLOOR = 0.90
RRF_K = 60
LATIN_RE = re.compile(r"[a-z0-9]+(?:[._+:/-][a-z0-9]+)*", re.IGNORECASE)
LATIN_SPLIT_RE = re.compile(r"[._+:/-]+")
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
FENCE_LINE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^\)]+\)")
CODE_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`([^`]*)`")
WHITESPACE_RE = re.compile(r"\s+")
GENERIC_QUERY_WORDS = ("为什么", "什么", "怎么", "如何", "哪个", "哪些", "那个")
GENERIC_QUERY_MODALS = ("必须", "需要", "应该", "请问")
RELATIONSHIP_SUBJECT_RE = re.compile(
    r"(?P<subject>[\u3400-\u4dbf\u4e00-\u9fff]{2,8})的"
    r"(?:对象|女朋友|男朋友|伴侣|恋人|妻子|丈夫)"
)
GENERIC_RELATIONSHIP_SUBJECTS = {"我们", "你们", "他们", "她们", "大家", "自己"}


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> bool:
        try:
            return bool(super().__exit__(exc_type, exc_value, traceback))
        finally:
            self.close()


@dataclass(frozen=True)
class Config:
    searchable_frontmatter: tuple[str, ...] = ()
    l1_frontmatter: tuple[str, ...] = ()
    default_path_prefixes: tuple[str, ...] = ()
    v03: bool = False

    def serialized(self) -> str:
        # Only values that change indexed content belong in the index fingerprint.
        return json.dumps(
            {
                **({"okf_version": "0.3"} if self.v03 else {}),
                "searchable_frontmatter": list(self.searchable_frontmatter),
                "l1_frontmatter": list(self.l1_frontmatter),
            },
            ensure_ascii=False,
            sort_keys=True,
        )


@dataclass(frozen=True)
class SourceFile:
    path: Path
    relative: str
    mtime_ns: int
    size: int
    ctime_ns: int = 0
    ino: int = 0


@dataclass
class Document:
    source: SourceFile
    frontmatter: dict[str, Any]
    raw: str
    body: str
    title: str
    description: str
    abstract: str
    concept_type: str
    tags: list[str]
    keywords: list[str]
    aliases: list[str]
    status: str
    verified: bool
    trust: str
    stale_after: str
    generated: Any
    headings: list[str]
    configured_search: list[str]
    configured_l1: list[str]
    l0: str
    l1: str
    updated_at: str = ""
    updated_at_ts: float = 0.0
    summary: str = ""


def discover_wiki_root(start: Path | None = None, explicit: Path | None = None) -> Path:
    if explicit is not None:
        root = explicit.expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"Wiki root is not a directory: {root}")
        return root
    current = (start or Path.cwd()).expanduser().resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / "index.md").is_file():
            return candidate
        nested = candidate / "wiki"
        if (nested / "index.md").is_file():
            return nested.resolve()
    raise ValueError(f"could not discover Wiki root from {current}; pass --wiki-root")


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [normalize_space(serialize_scalar(item)) for item in value if normalize_space(serialize_scalar(item))]
    text = normalize_space(serialize_scalar(value))
    return [text] if text else []


def serialize_scalar(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=serialize_scalar, sort_keys=True)
    return str(value)


def normalize_space(text: str) -> str:
    return WHITESPACE_RE.sub(" ", text).strip()


def plain_markdown(text: str) -> str:
    text = CODE_FENCE_RE.sub(" ", text)
    text = INLINE_CODE_RE.sub(lambda match: match.group(1), text)
    text = MARKDOWN_LINK_RE.sub(lambda match: match.group(1), text)
    text = re.sub(r"^[ \t]*(?:[-*+] |\d+[.)] |>+\s*)", "", text, flags=re.MULTILINE)
    return normalize_space(re.sub(r"[*_~]", "", text))


def index_tokens(text: str) -> list[str]:
    """Tokenize text for FTS5 indexing while preserving term frequencies and Latin sub-parts."""
    lowered = text.lower()
    tokens: list[str] = []
    for match in LATIN_RE.finditer(lowered):
        tok = match.group(0)
        tokens.append(tok)
        parts = [part for part in LATIN_SPLIT_RE.split(tok) if part]
        if len(parts) > 1:
            tokens.extend(parts)
    for match in CJK_RE.finditer(lowered):
        sequence = match.group(0)
        length = len(sequence)
        if length <= 2:
            tokens.append(sequence)
        else:
            if length <= 8:
                tokens.append(sequence)
            tokens.extend(sequence[index : index + 2] for index in range(length - 1))
            if length > 3:
                tokens.extend(sequence[index : index + 3] for index in range(length - 2))
    return tokens


def index_document(text: str) -> str:
    return " ".join(index_tokens(text))


def search_tokens(text: str) -> list[str]:
    return list(dict.fromkeys(token for token in index_tokens(text) if token))


def weighted_query_tokens(text: str) -> tuple[dict[str, float], dict[str, int], set[str]]:
    """Return (token -> weight, token -> segment_id, long_run_subgrams)."""
    cleaned = text
    for phrase in GENERIC_QUERY_WORDS:
        cleaned = cleaned.replace(phrase, " ")
    lowered = cleaned.lower()
    weights: dict[str, float] = {}
    seg_ids: dict[str, int] = {}
    long_run_subgrams: set[str] = set()
    segment = 0
    for match in LATIN_RE.finditer(lowered):
        tok = match.group(0)
        segment += 1
        weights[tok] = max(weights.get(tok, 0.0), 1.0)
        seg_ids.setdefault(tok, segment)
        parts = [part for part in LATIN_SPLIT_RE.split(tok) if part]
        if len(parts) > 1:
            sub_weight = 0.5 / len(parts)
            for part in parts:
                if len(part) >= 2:
                    weights[part] = max(weights.get(part, 0.0), sub_weight)
                    seg_ids.setdefault(part, segment)
    for match in CJK_RE.finditer(lowered):
        sequence = match.group(0)
        segment += 1
        length = len(sequence)
        if length <= 2:
            weights[sequence] = max(weights.get(sequence, 0.0), 1.0)
            seg_ids.setdefault(sequence, segment)
            continue
        # 1 Chinese word (~2 chars) carries parity budget with 1 Latin word.
        target_budget = length / 2.0
        parts_list: list[tuple[str, float]] = []
        if length <= 8:
            parts_list.append((sequence, 1.8))
        for index in range(length - 1):
            bg = sequence[index : index + 2]
            parts_list.append((bg, 1.0))
            if length >= 5:
                long_run_subgrams.add(bg)
        if length > 3:
            for index in range(length - 2):
                tg = sequence[index : index + 3]
                parts_list.append((tg, 1.3))
                if length >= 5:
                    long_run_subgrams.add(tg)
        run_weights: dict[str, float] = {}
        for tok, raw_w in parts_list:
            run_weights[tok] = max(run_weights.get(tok, 0.0), raw_w)
        total_raw = sum(run_weights.values()) or 1.0
        for tok, raw_w in run_weights.items():
            scaled = target_budget * (raw_w / total_raw)
            weights[tok] = max(weights.get(tok, 0.0), scaled)
            seg_ids.setdefault(tok, segment)
    return weights, seg_ids, long_run_subgrams


def query_tokens(text: str) -> list[str]:
    return list(weighted_query_tokens(text)[0].keys())


def query_phrases(text: str) -> list[str]:
    cleaned = text.lower()
    for phrase in (*GENERIC_QUERY_WORDS, *GENERIC_QUERY_MODALS):
        cleaned = cleaned.replace(phrase, " ")
    phrases = [match.group(0) for match in LATIN_RE.finditer(cleaned)]
    phrases.extend(match.group(0) for match in CJK_RE.finditer(cleaned) if len(match.group(0)) >= 3)
    return list(dict.fromkeys(phrases))


def search_document(text: str) -> str:
    return " ".join(search_tokens(text))


def _damerau_levenshtein_le1(a: str, b: str) -> bool:
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if a == b:
        return True
    if la == lb:
        diffs = [idx for idx in range(la) if a[idx] != b[idx]]
        if len(diffs) == 1:
            return True
        if len(diffs) == 2 and diffs[1] == diffs[0] + 1:
            i, j = diffs
            return a[i] == b[j] and a[j] == b[i]
        return False
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    i = j = 0
    skipped = False
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        elif not skipped:
            skipped = True
            j += 1
        else:
            return False
    return True


EPISODIC_DATE_RE = re.compile(r"^episodic/(\d{4})/(\d{2})/(\d{2})(?:[/.\-]|$)")
EPISODIC_WEEK_RE = re.compile(r"^episodic/weeks/\d{4}/(\d{4})-W(\d{2})(?:[/.\-]|$)")


def _episodic_event_ts(path: str, fallback_ts: float) -> float:
    """Extract the true event timestamp from dated episodic/ paths for recency ranking."""
    match = EPISODIC_DATE_RE.match(path)
    if match:
        try:
            event_date = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            return datetime.combine(event_date, dt_time(23, 59, 59), tzinfo=_local_zone()).timestamp()
        except ValueError:
            pass
    week_match = EPISODIC_WEEK_RE.match(path)
    if week_match:
        try:
            event_date = date.fromisocalendar(int(week_match.group(1)), int(week_match.group(2)), 7)
            return datetime.combine(event_date, dt_time(23, 59, 59), tzinfo=_local_zone()).timestamp()
        except ValueError:
            pass
    return fallback_ts


def _local_zone() -> Any:
    return datetime.now().astimezone().tzinfo


def parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, date):
        result = datetime.combine(value, dt_time.min)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            result = datetime.combine(date.fromisoformat(text), dt_time.min)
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


def document_updated_at(frontmatter: dict[str, Any], mtime_ns: int) -> datetime:
    generated = frontmatter.get("generated")
    if isinstance(generated, dict):
        parsed = parse_timestamp(generated.get("at"))
        if parsed is not None:
            return parsed
    verified = frontmatter.get("verified")
    events = verified if isinstance(verified, list) else [verified]
    timestamps = [
        parsed
        for event in events
        if isinstance(event, dict)
        for parsed in [parse_timestamp(event.get("at"))]
        if parsed is not None
    ]
    if timestamps:
        return max(timestamps)
    return datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=_local_zone()).astimezone()


def document_summary(description: str, abstract: str, body: str, limit: int = 120) -> str:
    text = description or abstract or first_excerpt(body, limit)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def parse_markdown(path: Path) -> tuple[dict[str, Any], str, str]:
    raw = path.read_text(encoding="utf-8")
    match = FRONTMATTER_RE.match(raw)
    if not match:
        raise ValueError("missing YAML frontmatter")
    try:
        loaded = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML frontmatter: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError("frontmatter must be a mapping")
    _validate_okf_frontmatter(loaded)
    return loaded, raw[match.end() :], raw


def _parse_okf_timestamp(value: Any, field: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field} must be an ISO 8601 datetime with an explicit UTC offset")
        try:
            parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        except ValueError as exc:
            raise ValueError(
                f"{field} must be an ISO 8601 datetime with an explicit UTC offset"
            ) from exc
    else:
        raise ValueError(f"{field} must be an ISO 8601 datetime with an explicit UTC offset")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must be an ISO 8601 datetime with an explicit UTC offset")
    return parsed


def _validate_usage_window(value: Any, field: str) -> None:
    if not isinstance(value, dict):
        return
    for key in ("from", "to"):
        if key in value:
            _parse_okf_timestamp(value[key], f"{field}.{key}")


def _validate_okf_frontmatter(frontmatter: dict[str, Any]) -> None:
    errors: list[str] = []

    def validate_timestamp(value: Any, field: str) -> None:
        try:
            _parse_okf_timestamp(value, field)
        except ValueError as exc:
            errors.append(str(exc))

    concept_type = frontmatter.get("type")
    if not isinstance(concept_type, str) or not concept_type.strip():
        errors.append("type must be a non-empty string")

    generated = frontmatter.get("generated")
    if "generated" in frontmatter:
        if not isinstance(generated, dict):
            errors.append("generated must be a mapping")
        elif not isinstance(generated.get("by"), str) or not generated["by"].strip():
            errors.append("generated.by must be a non-empty string")

    sources = frontmatter.get("sources")
    if "sources" in frontmatter:
        if not isinstance(sources, list):
            errors.append("sources must be a list")
        else:
            for index, source in enumerate(sources):
                if not isinstance(source, dict):
                    errors.append(f"sources[{index}] must be a mapping")
                elif not isinstance(source.get("resource"), str) or not source["resource"].strip():
                    errors.append(f"sources[{index}].resource must be a non-empty string")

    verified = frontmatter.get("verified")
    verification_events: list[Any] = []
    if "verified" in frontmatter:
        if isinstance(verified, dict):
            verification_events = [verified]
        elif isinstance(verified, list):
            verification_events = verified
        else:
            errors.append("verified must be a mapping or a list of mappings")
    for index, event in enumerate(verification_events):
        suffix = f"[{index}]" if isinstance(verified, list) else ""
        if not isinstance(event, dict):
            errors.append(f"verified{suffix} must be a mapping")
            continue
        if not isinstance(event.get("by"), str) or not event["by"].strip():
            errors.append(f"verified{suffix}.by must be a non-empty string")
        if "at" not in event:
            errors.append(f"verified{suffix}.at is required")
        else:
            validate_timestamp(event["at"], f"verified{suffix}.at")

    if isinstance(concept_type, str) and concept_type.strip() == "Attested Computation":
        runtime = frontmatter.get("runtime")
        if not isinstance(runtime, str) or not runtime.strip():
            errors.append("runtime must be a non-empty string for type Attested Computation")

    for field in ("stale_after", "timestamp"):
        if field in frontmatter:
            validate_timestamp(frontmatter[field], field)

    if isinstance(generated, dict) and "at" in generated:
        validate_timestamp(generated["at"], "generated.at")

    try:
        _validate_usage_window(frontmatter.get("usage_window"), "usage_window")
    except ValueError as exc:
        errors.append(str(exc))
    if isinstance(sources, list):
        for index, source in enumerate(sources):
            if not isinstance(source, dict):
                continue
            if "last_modified" in source:
                validate_timestamp(source["last_modified"], f"sources[{index}].last_modified")
            try:
                _validate_usage_window(source.get("usage_window"), f"sources[{index}].usage_window")
            except ValueError as exc:
                errors.append(str(exc))

    if errors:
        raise ValueError("; ".join(errors))


def _parse_optional_frontmatter(path: Path) -> tuple[dict[str, Any] | None, str]:
    raw = path.read_text(encoding="utf-8")
    if not re.match(r"\A---[ \t]*(?:\n|\Z)", raw):
        return None, raw
    match = FRONTMATTER_RE.match(raw)
    if not match:
        raise ValueError("invalid or unterminated YAML frontmatter")
    try:
        loaded = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML frontmatter: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError("frontmatter must be a mapping")
    return loaded, raw[match.end() :]


def _validate_log_body(body: str) -> None:
    fence: str | None = None
    for line_number, line in enumerate(body.splitlines(), start=1):
        fence_match = FENCE_LINE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            continue
        if fence is not None:
            continue
        heading = HEADING_RE.match(line)
        if not heading or len(heading.group(1)) != 2:
            continue
        value = heading.group(2)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(f"line {line_number}: log date heading must use ## YYYY-MM-DD")
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"line {line_number}: invalid log date heading: {value}") from exc


def validate_reserved_file(source: SourceFile) -> None:
    frontmatter, body = _parse_optional_frontmatter(source.path)
    if source.path.name == "index.md":
        if frontmatter is not None and source.relative != "index.md":
            raise ValueError("frontmatter is only permitted in the bundle-root index.md")
        return
    _validate_log_body(body)


def is_v03(root: Path) -> bool:
    index = root / "index.md"
    if index.is_symlink():
        raise ValueError("bundle index must not be a symbolic link")
    if not index.is_file():
        return False
    header, _ = _parse_optional_frontmatter(index)
    return str((header or {}).get("okf_version")) == "0.3"


def load_config(wiki_root: Path) -> Config:
    v03 = is_v03(wiki_root)
    path = wiki_root / CONFIG_NAME
    if not path.exists():
        return Config(v03=v03)
    if path.is_symlink():
        raise ValueError(f"configuration must not be a symbolic link: {path}")
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid {CONFIG_NAME}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError(f"{CONFIG_NAME} must contain a mapping")
    searchable = _validate_dot_paths(loaded.get("searchable_frontmatter"), "searchable_frontmatter")
    l1 = _validate_dot_paths(loaded.get("l1_frontmatter"), "l1_frontmatter")
    unknown = sorted(set(loaded) - {"searchable_frontmatter", "l1_frontmatter", "default_path_prefixes"})
    if unknown:
        raise ValueError(f"unknown {CONFIG_NAME} keys: {', '.join(unknown)}")
    prefixes = loaded.get("default_path_prefixes", [])
    if not isinstance(prefixes, list) or any(not isinstance(item, str) for item in prefixes):
        raise ValueError("default_path_prefixes must be a list of Wiki-relative paths")
    return Config(tuple(searchable), tuple(l1), tuple(dict.fromkeys(
        _safe_filter_path(item, "default_path_prefixes") for item in prefixes
    )), v03=v03)


def _validate_dot_paths(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{field} must be a list of frontmatter dot paths")
    result: list[str] = []
    for raw in value:
        item = raw.strip()
        if not item or item.startswith(".") or item.endswith(".") or ".." in item:
            raise ValueError(f"invalid frontmatter dot path in {field}: {raw!r}")
        result.append(item)
    return list(dict.fromkeys(result))


def frontmatter_value(frontmatter: dict[str, Any], dotted: str) -> Any:
    current: Any = frontmatter
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def flatten_value(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, dict):
        result: list[str] = []
        for key in sorted(value):
            result.extend(flatten_value(value[key]))
        return result
    if isinstance(value, (list, tuple, set)):
        result = []
        for item in value:
            result.extend(flatten_value(item))
        return result
    text = normalize_space(serialize_scalar(value))
    return [text] if text else []


def parse_headings(body: str) -> list[str]:
    return [
        f"{'#' * len(match.group(1))} {plain_markdown(match.group(2))}"
        for line in body.splitlines()
        if (match := HEADING_RE.match(line))
    ]


def split_sections(body: str) -> list[tuple[str, int, str]]:
    sections: list[tuple[str, int, str]] = []
    heading = "Body"
    level = 0
    lines: list[str] = []
    for line in body.splitlines():
        match = HEADING_RE.match(line)
        if match:
            content = "\n".join(lines).strip()
            if content:
                sections.append((heading, level, content))
            heading = plain_markdown(match.group(2))
            level = len(match.group(1))
            lines = []
        else:
            lines.append(line)
    content = "\n".join(lines).strip()
    if content:
        sections.append((heading, level, content))
    return sections


def first_excerpt(markdown: str, limit: int = SECTION_EXCERPT_LIMIT) -> str:
    for block in re.split(r"\n\s*\n", markdown.strip()):
        cleaned = plain_markdown(block)
        if cleaned:
            return cleaned if len(cleaned) <= limit else cleaned[: limit - 1].rstrip() + "…"
    return ""


def build_l0(document: Document) -> str:
    lines = [
        f"path: {document.source.relative}",
        f"title: {document.title}",
        f"type: {document.concept_type}",
        f"status: {document.status}",
        f"verified: {'true' if document.verified else 'false'}",
    ]
    if document.description:
        lines.append(f"description: {document.description}")
    if document.abstract:
        lines.append(f"abstract: {document.abstract}")
    if document.tags:
        lines.append(f"tags: {', '.join(document.tags)}")
    if document.aliases:
        lines.append(f"aliases: {', '.join(document.aliases)}")
    if document.stale_after:
        lines.append(f"stale_after: {document.stale_after}")
    return "\n".join(lines)


def build_l1(document: Document, limit: int = DEFAULT_L1_LIMIT) -> str:
    parts: list[str] = []
    parts.extend(value for value in (document.description, document.abstract) if value)
    parts.extend(document.configured_l1)
    if document.headings:
        parts.append("Outline: " + "; ".join(heading.lstrip("# ") for heading in document.headings))
    for heading, level, content in split_sections(document.body):
        if level not in {1, 2}:
            continue
        excerpt = first_excerpt(content)
        if excerpt:
            parts.append(f"{heading}: {excerpt}")
    rendered = "\n".join(dict.fromkeys(part for part in parts if part)).strip()
    if len(rendered) > limit:
        return rendered[: limit - 16].rstrip() + "\n[overview truncated]"
    return rendered


def load_document(source: SourceFile, config: Config, warnings: list[str] | None = None) -> Document:
    tier = ""
    if config.v03:
        from . import okf03
        raw = source.path.read_bytes().decode("utf-8")
        frontmatter, body = okf03.read(raw)
        issues = []
        tier = okf03.trust(frontmatter, issues)
        if frontmatter.get("stale_after"):
            try:
                okf03.timestamp(frontmatter["stale_after"])
            except ValueError:
                issues.append("malformed stale_after, treating as stale")
        for item in okf03.items(frontmatter.get("sources")):
            if not isinstance(item, dict) or not item.get("resource"):
                issues.append("ignored source without resource")
        if warnings is not None:
            warnings.extend(f"{source.relative}: {issue}" for issue in issues)
    else:
        frontmatter, body, raw = parse_markdown(source.path)
    title = normalize_space(serialize_scalar(frontmatter.get("title"))) or source.path.stem
    description = normalize_space(serialize_scalar(frontmatter.get("description")))
    abstract = normalize_space(serialize_scalar(frontmatter.get("abstract")))
    verified_value = frontmatter.get("verified")
    updated_dt = document_updated_at(frontmatter, source.mtime_ns)
    document = Document(
        source=source,
        frontmatter=frontmatter,
        raw=raw,
        body=body,
        title=title,
        description=description,
        abstract=abstract,
        concept_type=normalize_space(serialize_scalar(frontmatter.get("type"))),
        tags=_string_list(frontmatter.get("tags")),
        keywords=_string_list(frontmatter.get("keywords")),
        aliases=_string_list(frontmatter.get("aliases")),
        status=normalize_space(serialize_scalar(frontmatter.get("status"))) or "stable",
        verified=tier != "unverified" if config.v03 else bool(verified_value),
        trust=tier,
        stale_after=normalize_space(serialize_scalar(frontmatter.get("stale_after"))),
        generated=frontmatter.get("generated"),
        headings=parse_headings(body),
        configured_search=[
            item
            for dotted in config.searchable_frontmatter
            for item in flatten_value(frontmatter_value(frontmatter, dotted))
        ],
        configured_l1=[
            item
            for dotted in config.l1_frontmatter
            for item in flatten_value(frontmatter_value(frontmatter, dotted))
        ],
        l0="",
        l1="",
        updated_at=updated_dt.isoformat(timespec="seconds"),
        updated_at_ts=updated_dt.timestamp(),
        summary=document_summary(description, abstract, body),
    )
    document.l0 = build_l0(document)
    document.l1 = build_l1(document)
    return document


def _contains_symlink(path: Path, root: Path) -> bool:
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _iter_bundle_markdown(wiki_root: Path) -> tuple[list[SourceFile], list[SourceFile]]:
    """Single-pass directory walk collecting concept sources and reserved index/log files."""
    root = wiki_root.resolve(strict=True)
    root_str = str(root)
    prefix_len = len(root_str) + (0 if root_str.endswith(os.sep) else 1)
    sources: list[SourceFile] = []
    reserved: list[SourceFile] = []
    for directory, dirnames, filenames in os.walk(root_str, followlinks=False):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not name.startswith(".") and not os.path.islink(os.path.join(directory, name))
        )
        for filename in sorted(filenames):
            if filename.startswith("."):
                continue
            is_reserved = filename in RESERVED_MARKDOWN
            if not is_reserved and not filename.lower().endswith(".md"):
                continue
            full_path = os.path.join(directory, filename)
            try:
                st = os.lstat(full_path)
            except OSError:
                continue
            if os.path.islink(full_path) or not (st.st_mode & 0o100000):
                continue
            relative = full_path[prefix_len:].replace(os.sep, "/")
            entry = SourceFile(Path(full_path), relative, st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_ino)
            if is_reserved:
                reserved.append(entry)
            else:
                sources.append(entry)
    return sources, reserved


def discover_sources(wiki_root: Path) -> list[SourceFile]:
    return _iter_bundle_markdown(wiki_root)[0]


def discover_reserved_files(wiki_root: Path) -> list[SourceFile]:
    return _iter_bundle_markdown(wiki_root)[1]


def validate_wiki(wiki_root: Path) -> dict[str, Any]:
    return _inspect(wiki_root)[0]


def _inspect(wiki_root: Path, *, unchanged: set[str] | None = None) -> tuple[dict[str, Any], Config, dict[str, Document]]:
    documents = {}
    root = discover_wiki_root(explicit=wiki_root)
    errors: list[str] = []
    warnings: list[str] = []
    try:
        config = load_config(root)
    except ValueError as exc:
        config = Config()
        errors.append(str(exc))
    if config.v03:
        from . import okf03
    for source in discover_sources(root):
        if unchanged and source.relative in unchanged:
            continue
        try:
            document = load_document(source, config, warnings)
            if document.stale_after and not config.v03:
                _parse_stale_after(document.stale_after)
            documents[source.relative] = document
        except ValueError as exc:
            if config.v03 and isinstance(exc, okf03.Asset):
                warnings.append(f"{source.relative}: skipped asset ({exc})")
            else:
                errors.append(f"{source.relative}: {exc}")
    for source in discover_reserved_files(root):
        try:
            validate_reserved_file(source)
        except ValueError as exc:
            errors.append(f"{source.relative}: {exc}")
    return {
        "schema_version": SCHEMA_VERSION,
        "wiki_root": str(root),
        "valid": not errors,
        "documents": len(documents),
        "errors": errors,
        "warnings": warnings,
    }, config, documents


def runtime_paths(wiki_root: Path) -> tuple[Path, Path, Path]:
    runtime = wiki_root / ".okf"
    return runtime, runtime / "index.sqlite3", runtime / "build.lock"


def secure_runtime(runtime: Path) -> None:
    if runtime.is_symlink():
        raise ValueError("index directory must not be a symlink")
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime.chmod(0o700)


def connect(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        connection = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, factory=ClosingConnection)
    else:
        connection = sqlite3.connect(path, factory=ClosingConnection)
    connection.row_factory = sqlite3.Row
    return connection


def create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        PRAGMA foreign_keys = ON;
        CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY,
            path TEXT NOT NULL UNIQUE,
            concept_type TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            abstract TEXT NOT NULL,
            tags_json TEXT NOT NULL,
            keywords_json TEXT NOT NULL,
            aliases_json TEXT NOT NULL,
            status TEXT NOT NULL,
            verified INTEGER NOT NULL,
            stale_after TEXT NOT NULL,
            generated_json TEXT NOT NULL,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            l0 TEXT NOT NULL,
            l1 TEXT NOT NULL,
            headings_json TEXT NOT NULL,
            searchable_extra TEXT NOT NULL,
            body_text TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT '',
            updated_at_ts REAL NOT NULL DEFAULT 0,
            summary TEXT NOT NULL DEFAULT '',
            len_title INTEGER NOT NULL DEFAULT 0,
            len_aliases INTEGER NOT NULL DEFAULT 0,
            len_metadata INTEGER NOT NULL DEFAULT 0,
            len_headings INTEGER NOT NULL DEFAULT 0,
            len_body INTEGER NOT NULL DEFAULT 0,
            len_path INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS documents_updated_at_ts ON documents(updated_at_ts DESC);
        CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(
            document_id UNINDEXED,
            title,
            aliases,
            metadata,
            headings,
            body,
            path,
            tokenize='unicode61'
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS search_vocab USING fts5vocab(search, row);
        """
    )


def _metadata(connection: sqlite3.Connection) -> dict[str, str]:
    return {row["key"]: row["value"] for row in connection.execute("SELECT key, value FROM metadata")}


def db_is_usable(path: Path, *, check_integrity: bool = True) -> bool:
    if not path.is_file():
        return False
    try:
        with connect(path, read_only=True) as connection:
            return (
                (not check_integrity or connection.execute("PRAGMA quick_check").fetchone()[0] == "ok")
                and _metadata(connection).get("index_schema_version") == INDEX_SCHEMA_VERSION
            )
    except sqlite3.Error:
        return False


def _snapshot(connection: sqlite3.Connection) -> dict[str, tuple[int, int]]:
    return {
        row["path"]: (int(row["mtime_ns"]), int(row["size"]))
        for row in connection.execute("SELECT path, mtime_ns, size FROM documents")
    }


def _sources_fresh(path: Path, config: Config, wiki_root: Path) -> bool:
    if not db_is_usable(path):
        return False
    try:
        with connect(path, read_only=True) as connection:
            values = _metadata(connection)
            if (
                values.get("config") != config.serialized()
                or values.get("wiki_root") != str(wiki_root.resolve())
            ):
                return False
            previous_fps = json.loads(values.get("fingerprints", "null")) or {}
            previous_stats = json.loads(values.get("stat_signatures", "null")) or {}
            raw_synced = values.get("synced_at_ns")
            synced_at_ns = int(raw_synced) if raw_synced and raw_synced.isdigit() else None
            current_fps, _ = _resolve_fingerprints(wiki_root, previous_fps, previous_stats, synced_at_ns)
            return previous_fps == current_fps
    except sqlite3.Error:
        return False


def _upsert_document(connection: sqlite3.Connection, document: Document) -> None:
    row = connection.execute("SELECT id FROM documents WHERE path = ?", (document.source.relative,)).fetchone()
    metadata_text = " ".join(
        [document.description, document.abstract, *document.tags, *document.keywords, document.concept_type, *document.configured_search]
    )
    toks_title = index_tokens(document.title)
    toks_aliases = index_tokens(" ".join(document.aliases))
    toks_metadata = index_tokens(metadata_text)
    toks_headings = index_tokens(" ".join(document.headings))
    toks_body = index_tokens(document.body)
    toks_path = index_tokens(document.source.relative)
    values = (
        document.concept_type,
        document.title,
        document.description,
        document.abstract,
        json.dumps(document.tags, ensure_ascii=False),
        json.dumps(document.keywords, ensure_ascii=False),
        json.dumps(document.aliases, ensure_ascii=False),
        document.status,
        2 if document.trust == "human-reviewed" else int(document.verified),
        document.stale_after,
        json.dumps(document.generated, ensure_ascii=False, default=serialize_scalar, sort_keys=True),
        document.source.mtime_ns,
        document.source.size,
        document.l0,
        document.l1,
        json.dumps(document.headings, ensure_ascii=False),
        "\n".join(document.configured_search),
        document.body,
        document.updated_at,
        document.updated_at_ts,
        document.summary,
        len(toks_title),
        len(toks_aliases),
        len(toks_metadata),
        len(toks_headings),
        len(toks_body),
        len(toks_path),
    )
    if row:
        document_id = int(row["id"])
        connection.execute("DELETE FROM search WHERE rowid = ?", (document_id,))
        connection.execute(
            """UPDATE documents SET concept_type=?, title=?, description=?, abstract=?, tags_json=?,
            keywords_json=?, aliases_json=?, status=?, verified=?, stale_after=?, generated_json=?,
            mtime_ns=?, size=?, l0=?, l1=?, headings_json=?, searchable_extra=?, body_text=?,
            updated_at=?, updated_at_ts=?, summary=?, len_title=?, len_aliases=?, len_metadata=?,
            len_headings=?, len_body=?, len_path=? WHERE id=?""",
            (*values, document_id),
        )
    else:
        cursor = connection.execute(
            """INSERT INTO documents(path, concept_type, title, description, abstract, tags_json,
            keywords_json, aliases_json, status, verified, stale_after, generated_json, mtime_ns,
            size, l0, l1, headings_json, searchable_extra, body_text, updated_at, updated_at_ts,
            summary, len_title, len_aliases, len_metadata, len_headings, len_body, len_path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (document.source.relative, *values),
        )
        document_id = int(cursor.lastrowid)
    connection.execute(
        """INSERT INTO search(rowid, document_id, title, aliases, metadata, headings, body, path)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            document_id,
            document_id,
            " ".join(toks_title),
            " ".join(toks_aliases),
            " ".join(toks_metadata),
            " ".join(toks_headings),
            " ".join(toks_body),
            " ".join(toks_path),
        ),
    )


@contextmanager
def bundle_lock(root: Path, timeout: float = 10, *, recovering: bool = False):
    runtime, database, lock = runtime_paths(root)
    secure_runtime(runtime)
    if lock.is_symlink() or database.is_symlink():
        raise ValueError("index files must not be symbolic links")
    with lock.open("a+", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("bundle is busy")
                time.sleep(0.05)
        yield


def sync_index(wiki_root: Path) -> dict[str, Any]:
    root = discover_wiki_root(explicit=wiki_root)
    with bundle_lock(root):
        return _sync_locked(root)


def _fingerprints(root: Path) -> dict[str, str]:
    # Include assets and navigation: edits can change whether a file is a concept.
    sources, reserved = _iter_bundle_markdown(root)
    return {
        item.relative: hashlib.sha256(item.path.read_bytes()).hexdigest()
        for item in (*sources, *reserved)
    }


def _resolve_fingerprints(
    root: Path,
    previous_fps: dict[str, str] | None = None,
    previous_stats: dict[str, list[int]] | None = None,
    synced_at_ns: int | None = None,
) -> tuple[dict[str, str], dict[str, list[int]]]:
    """Stat-first change detection with a git-style racy-stat window for coarse filesystem ticks."""
    prev_fps = previous_fps or {}
    prev_stats = previous_stats or {}
    racy_cutoff = (synced_at_ns - RACY_STAT_WINDOW_NS) if synced_at_ns is not None else None
    fingerprints: dict[str, str] = {}
    stat_signatures: dict[str, list[int]] = {}
    sources, reserved = _iter_bundle_markdown(root)
    for item in (*sources, *reserved):
        sig = [item.mtime_ns, item.ctime_ns, item.size, item.ino]
        stat_signatures[item.relative] = sig
        newest_ns = max(item.mtime_ns, item.ctime_ns)
        if (
            racy_cutoff is not None
            and item.relative in prev_fps
            and prev_stats.get(item.relative) == sig
            and newest_ns < racy_cutoff
        ):
            fingerprints[item.relative] = prev_fps[item.relative]
        else:
            fingerprints[item.relative] = hashlib.sha256(item.path.read_bytes()).hexdigest()
    return fingerprints, stat_signatures


def _sync_locked(root: Path, *, checking_read: bool = False) -> dict[str, Any]:
    runtime, database, _ = runtime_paths(root)
    reusable = db_is_usable(database, check_integrity=not checking_read)
    previous: dict[str, str] = {}
    previous_stats: dict[str, list[int]] = {}
    synced_at_ns: int | None = None
    meta: dict[str, str] = {}
    current_config = load_config(root)
    if reusable:
        with connect(database, read_only=True) as current:
            meta = _metadata(current)
            if meta.get("wiki_root") == str(root) and meta.get("config") == current_config.serialized():
                previous = json.loads(meta.get("fingerprints", "null")) or {}
                previous_stats = json.loads(meta.get("stat_signatures", "null")) or {}
                raw_synced = meta.get("synced_at_ns")
                synced_at_ns = int(raw_synced) if raw_synced and raw_synced.isdigit() else None
    sync_started_ns = time.time_ns()
    fingerprints, stat_signatures = _resolve_fingerprints(root, previous, previous_stats, synced_at_ns)
    if reusable and meta.get("wiki_root") == str(root) and meta.get("config") == current_config.serialized() and previous == fingerprints:
        with connect(database, read_only=True) as current:
            count = current.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        return dict(
            schema_version=SCHEMA_VERSION,
            wiki_root=str(root),
            index_path=str(database),
            exists=True,
            fresh=True,
            built_at=meta["built_at"],
            documents=count,
            source_documents=count,
            changed=0,
            removed=0,
        )
    if checking_read and reusable:
        reusable = db_is_usable(database)
    old_snapshot = {}
    if reusable:
        with connect(database, read_only=True) as current:
            old_snapshot = _snapshot(current)
    unchanged = {name for name, sha in fingerprints.items()
                 if reusable and previous.get(name) == sha}
    validation, config, documents = _inspect(root, unchanged=unchanged)
    if not validation["valid"]:
        raise ValueError("Wiki validation failed:\n" + "\n".join(validation["errors"]))
    # Unchanged Markdown assets are absent from the document table.
    sources = [doc.source for doc in documents.values()]
    sources.extend(SourceFile(root / name, name, *old_snapshot[name])
                   for name in unchanged if name in old_snapshot)
    with tempfile.NamedTemporaryFile(prefix="index-", suffix=".sqlite3", dir=runtime, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        if reusable:
            with connect(database, read_only=True) as source, connect(temporary) as target:
                source.backup(target)
        with connect(temporary) as connection:
            create_schema(connection)
            if config.v03:
                from . import okf03
                connection.execute("""CREATE TABLE IF NOT EXISTS links (
                    source TEXT REFERENCES documents(path) ON DELETE CASCADE,
                    target TEXT, fragment TEXT, location TEXT, context TEXT)""")
                connection.execute("CREATE INDEX IF NOT EXISTS links_target ON links(target)")
            wanted = {source.relative: (source.mtime_ns, source.size) for source in sources}
            removed_paths = sorted(set(old_snapshot) - set(wanted))
            for relative in removed_paths:
                row = connection.execute("SELECT id FROM documents WHERE path = ?", (relative,)).fetchone()
                if row:
                    connection.execute("DELETE FROM search WHERE rowid = ?", (int(row["id"]),))
                    connection.execute("DELETE FROM documents WHERE id = ?", (int(row["id"]),))
            changed_sources = [
                source for source in sources
                if previous.get(source.relative) != fingerprints[source.relative]
                or old_snapshot.get(source.relative) != wanted[source.relative]
            ]
            for source in changed_sources:
                document = documents[source.relative]
                _upsert_document(connection, document)
                if config.v03:
                    connection.execute("DELETE FROM links WHERE source=?", (source.relative,))
                    connection.executemany("INSERT INTO links VALUES (?, ?, ?, ?, ?)",
                        okf03.edges(root, source.relative, document.frontmatter, document.body))
            connection.executemany(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
                (
                    ("index_schema_version", INDEX_SCHEMA_VERSION),
                    ("fingerprints", json.dumps(fingerprints, sort_keys=True)),
                    ("stat_signatures", json.dumps(stat_signatures, sort_keys=True)),
                    ("synced_at_ns", str(sync_started_ns)),
                    ("schema_version", str(SCHEMA_VERSION)),
                    ("built_at", datetime.now().astimezone().isoformat(timespec="seconds")),
                    ("wiki_root", str(root.resolve())),
                    ("config", config.serialized()),
                ),
            )
            connection.commit()
            freelist_pages = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
            if changed_sources or removed_paths or not reusable or freelist_pages > 256:
                # Compact FTS5 b-tree segments and reclaim dead pages copied by backup().
                connection.execute("INSERT INTO search(search) VALUES('optimize')")
                connection.commit()
                connection.execute("VACUUM")
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("new index failed SQLite integrity_check")
        rechecked_fps, _ = _resolve_fingerprints(root, fingerprints, stat_signatures, sync_started_ns)
        if rechecked_fps != fingerprints or config != load_config(root):
            raise ValueError("bundle changed during indexing, retry")
        os.chmod(temporary, 0o600)
        os.replace(temporary, database)
        os.chmod(database, 0o600)
    finally:
        if temporary.exists():
            temporary.unlink()
    return status_index(root, changed=len(changed_sources), removed=len(removed_paths), sources=sources)


def status_index(
    wiki_root: Path,
    *,
    changed: int | None = None,
    removed: int | None = None,
    sources: list[SourceFile] | None = None,
    embedding_config: Any | None = None,
    rerank_config: Any | None = None,
) -> dict[str, Any]:
    root = discover_wiki_root(explicit=wiki_root)
    config = load_config(root)
    if sources is None:
        sources = discover_sources(root)
        if config.v03:
            inspection, _, documents = _inspect(root)
            if inspection["valid"]:
                sources = [doc.source for doc in documents.values()]
    _, database, _ = runtime_paths(root)
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "wiki_root": str(root),
        "index_path": str(database),
        "exists": database.exists(),
        "fresh": False,
        "built_at": None,
        "documents": 0,
        "source_documents": len(sources),
    }
    if db_is_usable(database):
        with connect(database, read_only=True) as connection:
            values = _metadata(connection)
            payload["built_at"] = values.get("built_at")
            payload["documents"] = int(connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        payload["fresh"] = _sources_fresh(database, config, root)
    vectors_path = root / ".okf" / "vectors.sqlite3"
    vector_info: dict[str, Any] = {
        "exists": vectors_path.is_file(), "model": None, "dimension": None,
        "chunks": 0, "documents": 0,
    }
    if vectors_path.is_file():
        try:
            with sqlite3.connect(vectors_path) as connection:
                meta = {row[0]: row[1] for row in connection.execute("SELECT key,value FROM vec_meta")}
                vector_info["model"] = meta.get("model")
                vector_info["dimension"] = int(meta["dimension"]) if meta.get("dimension") else None
                vector_info["chunks"] = int(connection.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
                vector_info["documents"] = int(connection.execute("SELECT COUNT(DISTINCT doc_path) FROM chunks").fetchone()[0])
        except (OSError, sqlite3.Error, ValueError):
            vector_info["exists"] = False
    payload["vectors"] = vector_info
    if changed is not None:
        payload["changed"] = changed
    if removed is not None:
        payload["removed"] = removed
    return payload


def _fts_expression(tokens: list[str]) -> str:
    return " OR ".join(f'"{token.replace(chr(34), chr(34) * 2)}"' for token in tokens)


def _parse_stale_after(value: str) -> datetime:
    return _parse_okf_timestamp(value, "stale_after")


def is_stale(value: str, now: datetime | None = None, *, v03: bool = False) -> bool:
    if not value:
        return False
    if v03:
        from . import okf03
        try:
            parsed = okf03.timestamp(value)
        except ValueError:
            return True
    else:
        parsed = _parse_stale_after(value)
    current = now or datetime.now().astimezone()
    if current.tzinfo is None or current.utcoffset() is None:
        current = current.astimezone()
    return parsed <= current


def _term_in_query(term: str, normalized_query: str) -> bool:
    if not term:
        return False
    if term.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", normalized_query) is not None
    return term in normalized_query


def _bm25f_score(
    row: sqlite3.Row,
    query: str,
    active_tokens: list[tuple[str, str]],
    token_idf: dict[str, float],
    total_idf: float,
    seg_ids: dict[str, int],
    total_segs: int,
    avg_lens: dict[str, float],
    phrases: list[str],
    now_ts: float,
) -> tuple[float, list[str], bool]:
    field_cfg = {
        "title": (4.0, 0.35),
        "aliases": (3.8, 0.30),
        "metadata": (2.5, 0.35),
        "headings": (2.0, 0.35),
        "body": (1.5, 0.25),
        "path": (1.4, 0.30),
    }
    k1 = 1.0
    pseudo_tf: dict[str, float] = {}
    reasons: list[str] = []
    strong = False
    body_segs: set[int] = set()
    body_tok_cnt = 0

    for field, (weight_f, b_f) in field_cfg.items():
        field_terms = row["terms_" + field]
        if not field_terms:
            continue
        padded = f" {field_terms} "
        field_len = int(row["len_" + field]) or 1
        denom = 1.0 - b_f + b_f * (field_len / avg_lens[field])
        field_hit = False
        for tok, needle in active_tokens:
            tf = padded.count(needle)
            if tf:
                field_hit = True
                pseudo_tf[tok] = pseudo_tf.get(tok, 0.0) + weight_f * (tf / denom)
                if field == "body":
                    body_segs.add(seg_ids[tok])
                    body_tok_cnt += 1
        if field_hit:
            reasons.append(field)
            if field in {"title", "aliases", "metadata", "headings", "path"}:
                strong = True

    if not pseudo_tf:
        return 0.0, [], False

    bm25f_raw = 0.0
    matched_idf = 0.0
    for tok, ptf in pseudo_tf.items():
        weight = token_idf[tok]
        matched_idf += weight
        bm25f_raw += weight * (ptf / (ptf + k1))

    score = bm25f_raw / total_idf
    idf_cov = matched_idf / total_idf

    if (
        len(body_segs) >= 2
        or (total_segs == 1 and idf_cov >= 0.50)
        or (body_tok_cnt >= 2 and (idf_cov >= 0.20 or body_tok_cnt / max(1, len(token_idf)) >= 0.25))
    ):
        strong = True

    normalized_query = normalize_space(query).lower()
    title = normalize_space(row["title"]).lower()
    aliases = [normalize_space(item).lower() for item in json.loads(row["aliases_json"])]
    exact = normalized_query == title or normalized_query in aliases
    contained = _term_in_query(title, normalized_query) or any(_term_in_query(alias, normalized_query) for alias in aliases)
    if exact:
        score += 2.0
        reasons.append("exact-title-or-alias")
        strong = True
    elif contained:
        score += 0.9 * max(0.25, idf_cov)
        reasons.append("title-or-alias-phrase")
        strong = True

    if phrases:
        phrase_fields = {
            "title": title,
            "aliases": "\n".join(aliases),
            "metadata": "\n".join(
                [
                    row["description"].lower(),
                    row["abstract"].lower(),
                    row["searchable_extra"].lower(),
                ]
            ),
            "body": row["body_text"].lower(),
        }
        phrase_weights = {"title": 0.30, "aliases": 0.30, "metadata": 0.20, "body": 0.14}
        phrase_boost = 0.0
        for phrase in phrases:
            for field in ("title", "aliases", "metadata", "body"):
                if phrase in phrase_fields[field]:
                    phrase_boost += phrase_weights[field]
                    reasons.append(f"{field}-phrase")
                    if field != "body" or len(phrase) >= 4 or total_segs <= 2:
                        strong = True
                    break
        if phrase_boost:
            score += phrase_boost / math.sqrt(len(phrases))

    # Gentle recency decay for dated episodic logs in (0.90, 1.00], keeping semantic/ canonical at 1.00.
    # Use the episodic path's YYYY/MM/DD event date when present so batch rewrites do not mask old logs.
    if row["path"].startswith("episodic/"):
        event_ts = _episodic_event_ts(row["path"], float(row["updated_at_ts"] or 0.0))
        if event_ts:
            age_days = max(0.0, (now_ts - event_ts) / 86400.0)
            decay = EPISODIC_RECENCY_FLOOR + (1.0 - EPISODIC_RECENCY_FLOOR) * math.exp(
                -math.log(2.0) * age_days / RECENCY_HALF_LIFE_DAYS
            )
            score *= decay

    return score, reasons, strong


def _expand_oov_latin_terms(
    connection: sqlite3.Connection,
    q_weights: dict[str, float],
    seg_ids: dict[str, int],
    df_map: dict[str, int],
) -> tuple[dict[str, float], list[str]]:
    """Expand OOV single Latin tokens (len >= 5) via Damerau-Levenshtein distance <= 1 against corpus vocab."""
    expanded = dict(q_weights)
    fuzzy_notes: list[str] = []
    oov_candidates = [
        (tok, weight)
        for tok, weight in q_weights.items()
        if tok.isascii()
        and len(tok) >= 5
        and df_map.get(tok, 0) == 0
        and re.fullmatch(r"[a-z][a-z0-9]+", tok)
    ]
    if not oov_candidates:
        return expanded, fuzzy_notes

    min_len = min(len(tok) for tok, _ in oov_candidates) - 1
    max_len = max(len(tok) for tok, _ in oov_candidates) + 1
    vocab_rows = connection.execute(
        "SELECT term, doc FROM search_vocab WHERE length(term) BETWEEN ? AND ?",
        (min_len, max_len),
    ).fetchall()
    latin_terms = [
        (row["term"], int(row["doc"]))
        for row in vocab_rows
        if row["term"].isascii() and re.fullmatch(r"[a-z][a-z0-9]+", row["term"])
    ]
    for tok, weight in oov_candidates:
        matches = [
            (cand, doc_cnt)
            for cand, doc_cnt in latin_terms
            if _damerau_levenshtein_le1(tok, cand)
        ]
        if not matches:
            continue
        matches.sort(key=lambda pair: (-pair[1], pair[0]))
        for cand, doc_cnt in matches[:3]:
            expanded[cand] = max(expanded.get(cand, 0.0), weight * 0.85)
            seg_ids.setdefault(cand, seg_ids[tok])
            df_map[cand] = doc_cnt
            fuzzy_notes.append(f"{tok}->{cand}")
    return expanded, fuzzy_notes


def relationship_subjects(query: str) -> tuple[str, ...]:
    """Return explicit named subjects whose relationship must not leak across people."""

    return tuple(
        dict.fromkeys(
            match.group("subject")
            for match in RELATIONSHIP_SUBJECT_RE.finditer(query)
            if match.group("subject") not in GENERIC_RELATIONSHIP_SUBJECTS
        )
    )


def _row_contains_subject(row: sqlite3.Row, subject: str) -> bool:
    searchable = "\n".join(
        (
            row["title"],
            row["description"],
            row["abstract"],
            " ".join(json.loads(row["aliases_json"])),
            " ".join(json.loads(row["tags_json"])),
            " ".join(json.loads(row["keywords_json"])),
            row["searchable_extra"],
            row["body_text"],
        )
    )
    return subject.lower() in searchable.lower()


def _safe_filter_path(value: str, field: str) -> str:
    normalized = value.replace("\\", "/").strip("/")
    path = PurePosixPath(normalized)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"invalid {field}: {value}")
    return path.as_posix()


def search_index(
    wiki_root: Path,
    queries: list[str] | tuple[str, ...],
    *,
    limit: int = 5,
    path_prefix: str | None = None,
    include_journal: bool = False,
    concept_type: str | None = None,
    include_draft: bool = False,
    include_deprecated: bool = False,
    trace_level: str = "summary",
    active_prefixes: tuple[str, ...] = (),
    ignore_default_prefixes: bool = False,
    sort_by: str = "relevance",
    since_ts: float | None = None,
    until_ts: float | None = None,
    embedding_config: Any | None = None,
    rerank_config: Any | None = None,
) -> dict[str, Any]:
    cleaned = [q.strip() for q in queries if q.strip()]
    root = discover_wiki_root(explicit=wiki_root)
    with bundle_lock(root):
        _sync_locked(root, checking_read=True)
    if len(cleaned) <= 1:
        return _query_locked(
            root, cleaned[0] if cleaned else "", limit, path_prefix, include_journal,
            concept_type, include_draft, include_deprecated, trace_level,
            active_prefixes, ignore_default_prefixes, sort_by, since_ts, until_ts,
            embedding_config, rerank_config,
        )
    return _search_multi_locked(
        root, cleaned, limit, path_prefix, include_journal, concept_type,
        include_draft, include_deprecated, trace_level, active_prefixes,
        ignore_default_prefixes, sort_by, since_ts, until_ts,
        embedding_config, rerank_config,
    )


def _rank_single_query(
    connection: sqlite3.Connection,
    config: Config,
    query: str,
    filters: list[str],
    parameters: list[Any],
    active_prefixes: tuple[str, ...],
    stats_row: sqlite3.Row | None,
    now_dt: datetime,
    now_ts: float,
    sort_by: str,
) -> tuple[list[tuple[float, float, float, sqlite3.Row, list[str], bool]], int, list[str], list[str]]:
    q_weights, seg_ids, long_run_subgrams = weighted_query_tokens(query)
    required_relationship_subjects = relationship_subjects(query)
    fuzzy_notes: list[str] = []
    search_terms: list[str] = []
    token_idf: dict[str, float] = {}
    total_idf = 1.0
    avg_lens: dict[str, float] = {}
    rows: list[sqlite3.Row] = []

    if q_weights:
        n_docs = int(stats_row["n"]) if stats_row else 0
        avg_lens = {
            "title": max(1.0, float((stats_row["lt"] if stats_row else 1.0) or 1.0)),
            "aliases": max(1.0, float((stats_row["la"] if stats_row else 1.0) or 1.0)),
            "metadata": max(1.0, float((stats_row["lm"] if stats_row else 1.0) or 1.0)),
            "headings": max(1.0, float((stats_row["lh"] if stats_row else 1.0) or 1.0)),
            "body": max(1.0, float((stats_row["lb"] if stats_row else 1.0) or 1.0)),
            "path": max(1.0, float((stats_row["lp"] if stats_row else 1.0) or 1.0)),
        }
        vocab_terms: set[str] = set()
        for tok in q_weights:
            parts = [part for part in LATIN_SPLIT_RE.split(tok) if part]
            vocab_terms.update(parts if len(parts) > 1 else [tok])
        df_map: dict[str, int] = {}
        if vocab_terms:
            placeholders = ",".join("?" for _ in vocab_terms)
            for vrow in connection.execute(
                f"SELECT term, doc FROM search_vocab WHERE term IN ({placeholders})",
                list(vocab_terms),
            ):
                df_map[vrow["term"]] = int(vrow["doc"])

        expanded, fuzzy_notes = _expand_oov_latin_terms(connection, q_weights, seg_ids, df_map)
        for tok, q_weight in expanded.items():
            parts = [part for part in LATIN_SPLIT_RE.split(tok) if part]
            if len(parts) == 1:
                df = df_map.get(tok, 0)
            else:
                df = min((df_map.get(part, 0) for part in parts), default=0)
            if df > 0:
                search_terms.append(tok)
            elif tok in long_run_subgrams and any(
                seg_ids.get(other) == seg_ids.get(tok) and df_map.get(other, 0) > 0
                for other in expanded
            ):
                continue
            eff_df = max(1, df)
            idf = math.log(1.0 + (n_docs - eff_df + 0.5) / (eff_df + 0.5))
            token_idf[tok] = idf * q_weight
        total_idf = sum(token_idf.values()) or 1.0
        search_terms = list(dict.fromkeys(search_terms))

        if search_terms:
            fts_filters = ["search MATCH ?", *filters]
            fts_params: list[Any] = [_fts_expression(search_terms), *parameters]
            sql = (
                "SELECT documents.*, search.title AS terms_title, search.aliases AS terms_aliases, "
                "search.metadata AS terms_metadata, search.headings AS terms_headings, "
                "search.body AS terms_body, search.path AS terms_path "
                "FROM search JOIN documents ON documents.id = search.document_id WHERE "
                + " AND ".join(fts_filters)
            )
            rows = list(connection.execute(sql, fts_params))
    else:
        where_clause = (" WHERE " + " AND ".join(filters)) if filters else ""
        order_clause = (
            " ORDER BY documents.updated_at_ts DESC, documents.path ASC"
            if sort_by == "updated_at"
            else " ORDER BY documents.path ASC"
        )
        sql = (
            "SELECT id, path, concept_type, title, description, abstract, tags_json, keywords_json, "
            "aliases_json, status, verified, stale_after, generated_json, mtime_ns, size, l0, l1, "
            "headings_json, searchable_extra, '' AS body_text, updated_at, updated_at_ts, summary "
            "FROM documents" + where_clause + order_clause
        )
        rows = list(connection.execute(sql, parameters))

    active_tokens = [(tok, f" {tok} ") for tok in search_terms]
    phrases = query_phrases(query) if q_weights else []
    total_segs = len(set(seg_ids.values())) if seg_ids else 0

    ranked: list[tuple[float, float, float, sqlite3.Row, list[str], bool]] = []
    for row in rows:
        if required_relationship_subjects and any(
            not _row_contains_subject(row, subject) for subject in required_relationship_subjects
        ):
            continue
        stale = is_stale(row["stale_after"], now=now_dt, v03=config.v03)
        if active_prefixes and stale:
            continue
        if q_weights:
            lexical, reasons, strong = _bm25f_score(
                row,
                query,
                active_tokens,
                token_idf,
                total_idf,
                seg_ids,
                total_segs,
                avg_lens,
                phrases,
                now_ts,
            )
        else:
            lexical, reasons, strong = 0.0, [], True
        governance = 0.0
        if row["verified"]:
            governance += 0.08
            reasons.append("verified")
        if stale:
            governance -= 0.22
            reasons.append("stale")
        if row["status"].lower() == "draft":
            governance -= 0.12
            reasons.append("draft")
        if row["status"].lower() == "deprecated":
            governance -= 0.30
            reasons.append("deprecated")
        score = lexical + governance
        if strong or lexical >= 0.35:
            updated_ts = float(row["updated_at_ts"] or 0.0)
            tie_ts = _episodic_event_ts(row["path"], updated_ts) if row["path"].startswith("episodic/") else updated_ts
            ranked.append((score, updated_ts, tie_ts, row, reasons, stale))

    if sort_by == "updated_at":
        ranked.sort(key=lambda item: (-item[1], item[3]["path"]))
    else:
        ranked.sort(key=lambda item: (-round(item[0], 6), -item[2], item[3]["path"]))

    return ranked, len(rows), list(q_weights.keys()), fuzzy_notes


def _build_query_filters(
    config: Config,
    prefixes: tuple[str, ...],
    concept_type: str | None,
    include_draft: bool,
    include_deprecated: bool,
    since_ts: float | None,
    until_ts: float | None,
) -> tuple[list[str], list[Any]]:
    filters: list[str] = []
    parameters: list[Any] = []
    if prefixes:
        prefix_filter = "(documents.path = ? OR substr(documents.path, 1, ?) = ?)"
        filters.append("(" + " OR ".join(prefix_filter for _ in prefixes) + ")")
        for prefix in prefixes:
            parameters.extend((prefix, len(prefix) + 1, prefix + "/"))
    if concept_type:
        filters.append("documents.concept_type = ?")
        parameters.append(concept_type)
    if config.v03:
        filters.append("documents.status IN ('stable', 'draft', 'deprecated')")
    if not include_draft:
        filters.append("lower(documents.status) != 'draft'")
    if not include_deprecated:
        filters.append("lower(documents.status) != 'deprecated'")
    if since_ts is not None:
        filters.append("documents.updated_at_ts >= ?")
        parameters.append(since_ts)
    if until_ts is not None:
        filters.append("documents.updated_at_ts <= ?")
        parameters.append(until_ts)
    return filters, parameters


def _format_ranked_results(
    ranked_slice: list[tuple[float, float, float, sqlite3.Row, list[str], bool]],
    config: Config,
    hybrid_scores: dict[str, tuple[float | None, float | None, str | None, float | None]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    results: list[dict[str, Any]] = []
    warnings: list[str] = []
    for score, updated_ts, _tie_ts, row, reasons, stale in ranked_slice:
        status = row["status"]
        if stale:
            warnings.append(f"{row['path']} is stale after {row['stale_after']}")
        if status.lower() in {"draft", "deprecated"}:
            warnings.append(f"{row['path']} is a {status.lower()} document")
        results.append(
            {
                "path": row["path"],
                "title": row["title"],
                "type": row["concept_type"],
                "description": row["description"],
                "abstract": row["abstract"],
                "summary": row["summary"],
                "updated_at": row["updated_at"],
                "updated_at_ts": updated_ts,
                "aliases": json.loads(row["aliases_json"]),
                "status": status,
                "recommended_level": "l2",
                "l0": row["l0"],
                "l1": row["l1"],
                "governance": {
                    "verified": bool(row["verified"]),
                    "stale": stale,
                    "stale_after": row["stale_after"] or None,
                    **(
                        {"trust": ("unverified", "machine-confirmed", "human-reviewed")[row["verified"]]}
                        if config.v03
                        else {}
                    ),
                },
                "scores": {
                    "lexical": round(
                        hybrid_scores[row["path"]][3]
                        if hybrid_scores and hybrid_scores.get(row["path"], (None, None, None, None))[3] is not None
                        else score,
                        6,
                    ),
                    "semantic": (round(hybrid_scores[row["path"]][0], 6)
                                 if hybrid_scores and hybrid_scores.get(row["path"], (None, None, None, None))[0] is not None
                                 else None),
                    "rerank": (round(hybrid_scores[row["path"]][1], 6)
                               if hybrid_scores and hybrid_scores.get(row["path"], (None, None, None, None))[1] is not None
                               else None),
                },
                "matched": list(dict.fromkeys(reasons)),
            }
        )
        if hybrid_scores and hybrid_scores.get(row["path"], (None, None, None, None))[2]:
            results[-1]["matched_section"] = hybrid_scores[row["path"]][2]
    if not results:
        warnings.append("no sufficiently relevant Wiki document found")
    return results, list(dict.fromkeys(warnings))


def _hybridize_ranked(
    root: Path,
    ranked: list[tuple[float, float, float, sqlite3.Row, list[str], bool]],
    query_list: list[str],
    *,
    embedding_config: Any | None,
    rerank_config: Any | None,
    allowed_paths: set[str] | None = None,
    dense_candidates: list[dict[str, Any]] | None = None,
    dense_error: Exception | None = None,
) -> tuple[list[tuple[float, float, float, sqlite3.Row, list[str], bool]], dict[str, Any], dict[str, tuple[float | None, float | None, str | None, float | None]]]:
    """Apply optional dense retrieval outside the lexical bundle lock."""
    from . import vector

    cfg = embedding_config or vector.load_embedding_config()
    trace: dict[str, Any] = {
        "stage": "semantic", "enabled": bool(cfg.enabled), "used": False,
        "fallback": None, "latency_ms": 0.0, "cache_hits": 0, "vector_docs": 0,
    }
    if not query_list or not cfg.enabled or not (root / ".okf" / "vectors.sqlite3").is_file():
        return ranked, trace, {}
    started = time.monotonic()
    try:
        if dense_error is not None:
            raise dense_error
        dense = dense_candidates if dense_candidates is not None else vector.rank_dense_queries(
            root, query_list, embedding_config=cfg, allowed_paths=allowed_paths
        )
        trace["used"] = bool(dense)
        trace["vector_docs"] = len(dense)
        trace["cache_hits"] = int(getattr(dense, "cache_hits", getattr(vector._usage_local, "cache_hit", 0)))
        lexical = [
            {"path": row["path"], "lexical": score, "reasons": reasons,
             "tie_ts": tie_ts, "row": row, "updated_at_ts": updated_ts}
            for score, updated_ts, tie_ts, row, reasons, _stale in ranked
        ]
        known = {item["path"] for item in lexical}
        indexed_vec_paths = {item["path"] for item in dense}
        eligible_dense = [item for item in dense if float(item.get("semantic", 0.0)) >= cfg.min_cosine]
        extra_paths = [item["path"] for item in eligible_dense[:30] if item["path"] not in known]
        if extra_paths:
            with connect(runtime_paths(root)[1], read_only=True) as connection:
                extra = {
                    row["path"]: row for row in connection.execute(
                        "SELECT * FROM documents WHERE path IN (%s)" %
                        ",".join("?" for _ in extra_paths), extra_paths,
                    )
                }
            for item in eligible_dense[:30]:
                if item["path"] not in known and item["path"] in extra:
                    row = extra[item["path"]]
                    lexical.append({"path": item["path"], "lexical": 0.0, "reasons": [],
                                    "tie_ts": float(row["updated_at_ts"] or 0.0), "row": row,
                                    "updated_at_ts": float(row["updated_at_ts"] or 0.0)})
        fused = vector.fuse_hybrid_single_query(lexical, dense, cfg,
                                                indexed_vec_paths=indexed_vec_paths)
        rerank_cfg = rerank_config or vector.load_rerank_config()
        docs = {item["path"]: item["row"] for item in lexical}
        fused, rerank_trace = vector.rerank_candidates(
            root, fused, query_list, rerank_config=rerank_cfg, documents=docs,
            return_trace=True,
        )
        v03_flag = load_config(root).v03
        output: list[tuple[float, float, float, sqlite3.Row, list[str], bool]] = []
        for item in fused:
            row = docs.get(item["path"])
            if row is None:
                continue
            reasons = list(dict.fromkeys(item.get("reasons", [])))
            if item.get("semantic") is not None:
                reasons.append("semantic")
            output.append((float(item.get("score", 0.0)), float(row["updated_at_ts"] or 0.0),
                           float(item.get("tie_ts", 0.0)), row, reasons,
                           is_stale(row["stale_after"], v03=v03_flag)))
        trace["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
        trace["rerank"] = rerank_trace
        scores = {
            item["path"]: (item.get("semantic"), item.get("rerank"), item.get("matched_section"), float(item.get("lexical", 0.0)))
            for item in fused
        }
        return output, trace, scores
    except Exception as exc:
        trace["fallback"] = type(exc).__name__
        trace["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
        rerank_cfg = rerank_config or vector.load_rerank_config()
        trace["rerank"] = {
            "stage": "rerank", "mode": rerank_cfg.mode, "triggered": False,
            "used": False, "fallback": None, "latency_ms": 0.0,
            "candidate_count": len(ranked),
        }
        return ranked, trace, {}


def _search_multi_locked(
    root: Path,
    queries: list[str],
    limit: int,
    path_prefix: str | None,
    include_journal: bool,
    concept_type: str | None,
    include_draft: bool,
    include_deprecated: bool,
    trace_level: str,
    active_prefixes: tuple[str, ...],
    ignore_default_prefixes: bool,
    sort_by: str = "relevance",
    since_ts: float | None = None,
    until_ts: float | None = None,
    embedding_config: Any | None = None,
    rerank_config: Any | None = None,
) -> dict[str, Any]:
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if trace_level not in {"summary", "full"}:
        raise ValueError("trace must be summary or full")
    if sort_by not in {"relevance", "updated_at"}:
        raise ValueError(f"invalid sort_by: {sort_by!r}")
    config = load_config(root)
    prefixes = () if ignore_default_prefixes else (active_prefixes or config.default_path_prefixes)
    if path_prefix:
        prefixes = (_safe_filter_path(path_prefix, "path-prefix"),)
    elif include_journal and prefixes and "journal" not in prefixes:
        prefixes += ("journal",)
    _, database, _ = runtime_paths(root)
    filters, parameters = _build_query_filters(
        config, prefixes, concept_type, include_draft, include_deprecated, since_ts, until_ts
    )
    now_dt = datetime.now().astimezone()
    now_ts = now_dt.timestamp()
    trace: list[dict[str, Any]] = [{"stage": "scope", "wiki_root": str(root), "path_prefixes": list(prefixes)}]

    # Fuse per-query relevance rankings with Reciprocal Rank Fusion (RRF, k=60) and deduplicate by path.
    fused_by_path: dict[str, dict[str, Any]] = {}
    sub_traces: list[dict[str, Any]] = []
    with connect(database, read_only=True) as connection:
        allowed_paths = {
            row["path"] for row in connection.execute(
                "SELECT documents.path FROM documents" +
                ((" WHERE " + " AND ".join(filters)) if filters else ""),
                parameters,
            )
        }
    if active_prefixes and allowed_paths:
        with connect(database, read_only=True) as connection:
            stale_rows = connection.execute(
                "SELECT path, stale_after FROM documents WHERE path IN (%s)" %
                ",".join("?" for _ in allowed_paths), list(allowed_paths)
            )
            allowed_paths = {
                row["path"] for row in stale_rows
                if not is_stale(row["stale_after"], now=now_dt, v03=config.v03)
            }
    with connect(database, read_only=True) as connection:
        stats_row = connection.execute(
            """SELECT COUNT(*) AS n,
               AVG(len_title) AS lt, AVG(len_aliases) AS la, AVG(len_metadata) AS lm,
               AVG(len_headings) AS lh, AVG(len_body) AS lb, AVG(len_path) AS lp
               FROM documents"""
        ).fetchone()
    from concurrent.futures import ThreadPoolExecutor
    def run_lexical(sub_query: str) -> tuple[str, tuple[Any, ...]]:
        with connect(database, read_only=True) as connection:
            return sub_query, _rank_single_query(
                connection, config, sub_query, filters, parameters, active_prefixes,
                stats_row, now_dt, now_ts, "relevance",
            )
    from . import vector
    vector_cfg = embedding_config or vector.load_embedding_config()
    dense_candidates: list[dict[str, Any]] | None = None
    dense_error: Exception | None = None
    with ThreadPoolExecutor(max_workers=2) as executor:
        lexical_future = executor.map(run_lexical, queries)
        dense_future = (
            executor.submit(
                vector.rank_dense_queries, root, queries,
                embedding_config=vector_cfg, allowed_paths=allowed_paths,
            )
            if sort_by == "relevance" and vector_cfg.enabled and (root / ".okf" / "vectors.sqlite3").is_file()
            else None
        )
        lexical_runs = list(lexical_future)
        if dense_future is not None:
            try:
                dense_candidates = dense_future.result()
            except Exception as exc:
                dense_error = exc
    for sub_query, lexical_result in lexical_runs:
            ranked_i, cand_count, q_toks, fz_notes = lexical_result
            sub_trace: dict[str, Any] = {
                "query": sub_query,
                "tokens": q_toks,
                "candidate_count": cand_count,
                "matched_count": len(ranked_i),
            }
            if fz_notes:
                sub_trace["fuzzy_expanded"] = fz_notes
            sub_traces.append(sub_trace)
            for rank_1based, (score, updated_ts, tie_ts, row, reasons, stale) in enumerate(ranked_i, start=1):
                path = row["path"]
                rrf_add = 1.0 / (RRF_K + rank_1based)
                entry = fused_by_path.get(path)
                if entry is None:
                    fused_by_path[path] = {
                        "rrf": rrf_add,
                        "best_score": score,
                        "updated_ts": updated_ts,
                        "tie_ts": tie_ts,
                        "row": row,
                        "reasons": list(reasons),
                        "stale": stale,
                    }
                else:
                    entry["rrf"] += rrf_add
                    if score > entry["best_score"]:
                        entry["best_score"] = score
                    entry["reasons"].extend(reasons)

    fused_entries = list(fused_by_path.values())
    if sort_by == "updated_at":
        fused_entries.sort(key=lambda item: (-item["updated_ts"], item["row"]["path"]))
    else:
        fused_entries.sort(
            key=lambda item: (-round(item["rrf"], 8), -round(item["best_score"], 6), -item["tie_ts"], item["row"]["path"])
        )

    ranked_tuples = [
        (entry["best_score"], entry["updated_ts"], entry["tie_ts"], entry["row"], entry["reasons"], entry["stale"])
        for entry in fused_entries
    ]
    if sort_by == "relevance":
        ranked_tuples, semantic_trace, hybrid_scores = _hybridize_ranked(
            root, ranked_tuples, queries, embedding_config=embedding_config,
            rerank_config=rerank_config, allowed_paths=allowed_paths,
            dense_candidates=dense_candidates, dense_error=dense_error,
        )
    else:
        semantic_trace = {
            "stage": "semantic", "enabled": bool(vector_cfg.enabled), "used": False,
            "fallback": None, "latency_ms": 0.0, "cache_hits": 0, "vector_docs": 0,
        }
        hybrid_scores = {}
    results, warnings = _format_ranked_results(ranked_tuples[:limit], config, hybrid_scores)
    trace.append({"stage": "lexical", "fusion": "rrf", "rrf_k": RRF_K, "sub_queries": sub_traces})
    if semantic_trace["enabled"]:
        trace.append(semantic_trace)
        trace.append(semantic_trace.get("rerank", {
            "stage": "rerank", "mode": (rerank_config.mode if rerank_config else "off"),
            "triggered": False, "used": False, "fallback": None,
            "latency_ms": 0.0, "candidate_count": len(ranked_tuples),
        }))
    if semantic_trace.get("fallback"):
        warnings.append("semantic search unavailable, fell back to lexical search")
    if semantic_trace.get("rerank", {}).get("fallback"):
        warnings.append("rerank unavailable, kept first-stage hybrid ranking")
    trace.append({"stage": "rank", "result_count": len(results), "total_matched": len(ranked_tuples)})
    if trace_level == "full":
        trace.append(
            {
                "stage": "candidates",
                "items": [
                    {"path": entry["row"]["path"], "rrf": round(entry["rrf"], 6), "score": round(entry["best_score"], 6)}
                    for entry in fused_entries
                ],
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "query": " | ".join(queries),
        "queries": queries,
        "semantic": None,
        "total_matched": len(ranked_tuples),
        "results": results,
        "warnings": warnings,
        "trace": trace,
    }


def query_index(
    wiki_root: Path,
    query: str,
    *,
    limit: int = 5,
    path_prefix: str | None = None,
    include_journal: bool = False,
    concept_type: str | None = None,
    include_draft: bool = False,
    include_deprecated: bool = False,
    trace_level: str = "summary",
    active_prefixes: tuple[str, ...] = (),
    ignore_default_prefixes: bool = False,
    sort_by: str = "relevance",
    since_ts: float | None = None,
    until_ts: float | None = None,
    embedding_config: Any | None = None,
    rerank_config: Any | None = None,
) -> dict[str, Any]:
    root = discover_wiki_root(explicit=wiki_root)
    with bundle_lock(root):
        _sync_locked(root, checking_read=True)
    return _query_locked(
        root, query, limit, path_prefix, include_journal, concept_type,
        include_draft, include_deprecated, trace_level, active_prefixes,
        ignore_default_prefixes, sort_by, since_ts, until_ts,
        embedding_config, rerank_config,
    )


def _query_locked(
    root: Path,
    query: str,
    limit: int,
    path_prefix: str | None,
    include_journal: bool,
    concept_type: str | None,
    include_draft: bool,
    include_deprecated: bool,
    trace_level: str,
    active_prefixes: tuple[str, ...],
    ignore_default_prefixes: bool,
    sort_by: str = "relevance",
    since_ts: float | None = None,
    until_ts: float | None = None,
    embedding_config: Any | None = None,
    rerank_config: Any | None = None,
) -> dict[str, Any]:
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if trace_level not in {"summary", "full"}:
        raise ValueError("trace must be summary or full")
    if sort_by not in {"relevance", "updated_at"}:
        raise ValueError(f"invalid sort_by: {sort_by!r}")
    config = load_config(root)
    prefixes = () if ignore_default_prefixes else (active_prefixes or config.default_path_prefixes)
    if path_prefix:
        prefixes = (_safe_filter_path(path_prefix, "path-prefix"),)
    elif include_journal and prefixes and "journal" not in prefixes:
        prefixes += ("journal",)
    _, database, _ = runtime_paths(root)
    filters, parameters = _build_query_filters(
        config, prefixes, concept_type, include_draft, include_deprecated, since_ts, until_ts
    )
    now_dt = datetime.now().astimezone()
    now_ts = now_dt.timestamp()
    trace: list[dict[str, Any]] = [{"stage": "scope", "wiki_root": str(root), "path_prefixes": list(prefixes)}]

    from concurrent.futures import ThreadPoolExecutor
    from . import vector
    vector_cfg = embedding_config or vector.load_embedding_config()
    dense_candidates: list[dict[str, Any]] | None = None
    dense_error: Exception | None = None
    should_run_dense = bool(
        query.strip() and sort_by == "relevance"
        and vector_cfg.enabled and (root / ".okf" / "vectors.sqlite3").is_file()
    )
    with connect(database, read_only=True) as connection:
        allowed_rows = connection.execute(
            "SELECT documents.path FROM documents" +
            ((" WHERE " + " AND ".join(filters)) if filters else ""),
            parameters,
        ).fetchall()
        allowed_paths = {row["path"] for row in allowed_rows}
        if active_prefixes:
            allowed_paths = {
                row["path"] for row in connection.execute(
                    "SELECT path, stale_after FROM documents WHERE path IN (%s)" %
                    ",".join("?" for _ in allowed_paths), list(allowed_paths)
                )
                if not is_stale(row["stale_after"], now=now_dt, v03=config.v03)
            } if allowed_paths else set()
        stats_row = (
            connection.execute(
                """SELECT COUNT(*) AS n,
                   AVG(len_title) AS lt, AVG(len_aliases) AS la, AVG(len_metadata) AS lm,
                   AVG(len_headings) AS lh, AVG(len_body) AS lb, AVG(len_path) AS lp
                   FROM documents"""
            ).fetchone()
            if query.strip()
            else None
        )
        if should_run_dense:
            with ThreadPoolExecutor(max_workers=1) as executor:
                dense_future = executor.submit(
                    vector.rank_dense_queries, root, [query.strip()],
                    embedding_config=vector_cfg, allowed_paths=allowed_paths,
                )
                ranked, candidate_count, q_toks, fuzzy_notes = _rank_single_query(
                    connection, config, query, filters, parameters, active_prefixes, stats_row, now_dt, now_ts, sort_by
                )
                try:
                    dense_candidates = dense_future.result()
                except Exception as exc:
                    dense_error = exc
        else:
            ranked, candidate_count, q_toks, fuzzy_notes = _rank_single_query(
                connection, config, query, filters, parameters, active_prefixes, stats_row, now_dt, now_ts, sort_by
            )

    if sort_by == "relevance" and query.strip():
        ranked, semantic_trace, hybrid_scores = _hybridize_ranked(
            root, ranked, [query.strip()], embedding_config=embedding_config,
            rerank_config=rerank_config, allowed_paths=allowed_paths,
            dense_candidates=dense_candidates, dense_error=dense_error,
        )
    else:
        semantic_trace = {
            "stage": "semantic", "enabled": bool(vector_cfg.enabled), "used": False,
            "fallback": None, "latency_ms": 0.0, "cache_hits": 0, "vector_docs": 0,
        }
        hybrid_scores = {}
    results, warnings = _format_ranked_results(ranked[:limit], config, hybrid_scores)
    lexical_trace: dict[str, Any] = {
        "stage": "lexical",
        "tokens": q_toks,
        "candidate_count": candidate_count,
        "path_prefix": prefixes[0] if path_prefix else None,
        "type": concept_type,
    }
    if fuzzy_notes:
        lexical_trace["fuzzy_expanded"] = fuzzy_notes
    trace.append(lexical_trace)
    rerank_cfg_eff = rerank_config or vector.load_rerank_config()
    rerank_mode = str(rerank_cfg_eff.mode)
    rerank_trace = semantic_trace.get("rerank", {
        "stage": "rerank", "mode": rerank_mode, "triggered": False,
        "used": False, "fallback": None, "latency_ms": 0.0,
        "candidate_count": len(ranked),
    })
    has_active_vector_stage = bool(
        embedding_config is not None
        or rerank_config is not None
        or semantic_trace.get("used")
        or semantic_trace.get("fallback")
        or rerank_trace.get("triggered")
        or rerank_trace.get("fallback")
        or (semantic_trace["enabled"] and (root / ".okf" / "vectors.sqlite3").is_file())
    )
    if has_active_vector_stage:
        trace.append(semantic_trace)
        trace.append(rerank_trace)
    if semantic_trace.get("fallback"):
        warnings.append("semantic search unavailable, fell back to lexical search")
    if semantic_trace.get("rerank", {}).get("fallback"):
        warnings.append("rerank unavailable, kept first-stage hybrid ranking")
    trace.append({"stage": "rank", "result_count": len(results), "total_matched": len(ranked)})
    if trace_level == "full":
        trace.append(
            {
                "stage": "candidates",
                "items": [
                    {"path": row["path"], "score": round(score, 6), "matched": reasons}
                    for score, _, _, row, reasons, _ in ranked
                ],
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "query": query,
        "semantic": None,
        "total_matched": len(ranked),
        "results": results,
        "warnings": warnings,
        "trace": trace,
    }


def resolve_document_path(wiki_root: Path, requested: str) -> Path:
    root = discover_wiki_root(explicit=wiki_root)
    if is_v03(root):
        from . import okf03
        relative, _ = okf03.resolve(root, "index.md", requested)
        candidate = root / relative
        if not candidate.is_file() or candidate.suffix != ".md" or candidate.name in RESERVED_MARKDOWN:
            raise ValueError("expected a readable Markdown concept")
        return candidate
    normalized = requested.replace("\\", "/").strip()
    if normalized.startswith("wiki/") and root.name == "wiki":
        normalized = normalized[5:]
    relative = _safe_filter_path(normalized, "Wiki path")
    candidate = root / relative
    if _contains_symlink(candidate, root):
        raise ValueError(f"Wiki retrieval rejects symbolic links: {candidate}")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError(f"Wiki document does not exist: {requested}") from exc
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"path is outside Wiki root: {requested}") from exc
    if resolved.suffix.lower() != ".md" or resolved.name in RESERVED_MARKDOWN:
        raise ValueError(f"path is not a retrievable Markdown document: {requested}")
    return resolved


def get_document(wiki_root: Path, requested: str, level: str) -> dict[str, Any]:
    if level not in {"l0", "l1", "l2"}:
        raise ValueError("level must be l0, l1, or l2")
    root = discover_wiki_root(explicit=wiki_root)
    if is_v03(root):
        with bundle_lock(root):
            return _get_locked(root, requested, level)
    return _get_locked(root, requested, level)


def _get_locked(root: Path, requested: str, level: str) -> dict[str, Any]:
    path = resolve_document_path(root, requested)
    stat = path.stat()
    source = SourceFile(path, path.relative_to(root).as_posix(), stat.st_mtime_ns, stat.st_size)
    document = load_document(source, load_config(root))

    content = {"l0": document.l0, "l1": document.l1, "l2": document.raw}[level]
    return {
        "schema_version": SCHEMA_VERSION,
        "path": source.relative,
        "level": level,
        "semantic": None,
        "content": content,
        **({"revision": hashlib.sha256(document.raw.encode()).hexdigest(), "status": document.status,
            "trust": document.trust, "stale": is_stale(document.stale_after, v03=True)} if document.trust else {}),
    }


def backlinks(wiki_root: Path, requested: str) -> dict[str, Any]:
    root = discover_wiki_root(explicit=wiki_root)
    with bundle_lock(root):
        if not is_v03(root):
            raise ValueError("backlinks require an OKF 0.3 bundle")
        from . import okf03
        target, _ = okf03.resolve(root, "index.md", requested)
        _sync_locked(root, checking_read=True)
        with connect(runtime_paths(root)[1], read_only=True) as connection:
            if not connection.execute("SELECT 1 FROM documents WHERE path=?", (target,)).fetchone():
                raise ValueError("target is not a concept")
            rows = connection.execute(
                """SELECT source, fragment, location, context, status FROM links
                   JOIN documents ON documents.path=links.source WHERE target=?
                   ORDER BY source, location, fragment""", (target,)
            )
            outbound = connection.execute(
                """SELECT target, fragment, location, context FROM links
                   WHERE source=? ORDER BY target, location, fragment""", (target,)
            )
            return {
                "path": okf03.uri(target),
                "links": [dict(row, source=okf03.uri(row["source"])) for row in rows],
                "outbound": [dict(row, target=okf03.uri(row["target"])) for row in outbound],
            }
