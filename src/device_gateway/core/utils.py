"""Shared low-level file, Markdown frontmatter, and MCP schema/result helpers."""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Any

import mcp.types as types

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_KEY_RE = re.compile(r"^([A-Za-z_][\w-]*):\s*(.*)$")


def atomic_write(path: Path, data: bytes | str, mode: int | None = None) -> None:
    """Atomically write bytes or UTF-8 text via a same-directory temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    raw = data.encode("utf-8") if isinstance(data, str) else data
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Extract YAML-lite frontmatter pairs and remaining body from Markdown text."""
    m_block = _FRONTMATTER_RE.match(text)
    if m_block is None:
        return {}, text
    block, body = m_block.group(1), text[m_block.end() :]
    lines = block.splitlines()
    meta: dict[str, str] = {}
    i = 0
    while i < len(lines):
        m = _KEY_RE.match(lines[i])
        if not m:
            i += 1
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in (">-", ">", "|", "|-", ""):
            collected: list[str] = []
            j = i + 1
            while j < len(lines):
                cont = lines[j]
                if cont.strip() and not cont.startswith((" ", "\t")):
                    break
                if cont.strip():
                    collected.append(cont.strip())
                j += 1
            val = " ".join(collected)
            i = j
        else:
            i += 1
        s = val.strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
            s = s[1:-1].strip()
        if s:
            meta[key] = s
    return meta, body


def sanitize_tool_parameters(schema: dict[str, Any]) -> dict[str, Any]:
    """Simplify Pydantic `T | None` and free-form `object` schemas for Gemini compatibility."""
    out = dict(schema)
    props = out.get("properties")
    if not isinstance(props, dict):
        return out
    required = set(out.get("required") or ())
    cleaned: dict[str, Any] = {}
    for name, raw_prop in props.items():
        if not isinstance(raw_prop, dict):
            cleaned[name] = raw_prop
            continue
        prop = dict(raw_prop)
        any_of = prop.get("anyOf")
        if name not in required and isinstance(any_of, list) and len(any_of) == 2:
            non_null = [b for b in any_of if b != {"type": "null"} and isinstance(b, dict)]
            if len(non_null) == 1 and {"type": "null"} in any_of:
                merged = dict(non_null[0])
                for meta_key in ("title", "description"):
                    if meta_key in prop and meta_key not in merged:
                        merged[meta_key] = prop[meta_key]
                if prop.get("default") is not None and "default" not in merged:
                    merged["default"] = prop["default"]
                prop = merged
        if (
            prop.get("type") == "object"
            and "properties" not in prop
            and prop.get("additionalProperties") is True
        ):
            prop.pop("additionalProperties", None)
        cleaned[name] = prop
    out["properties"] = cleaned
    return out


def normalize_tool_annotations(annotations: types.ToolAnnotations) -> types.ToolAnnotations:
    """Normalize MCP ToolAnnotations so read-only tools explicitly declare destructiveHint=False."""
    updates: dict[str, Any] = {}
    if annotations.read_only_hint is True:
        if annotations.destructive_hint is None:
            updates["destructive_hint"] = False
        if annotations.idempotent_hint is None:
            updates["idempotent_hint"] = True
    elif annotations.destructive_hint is True and annotations.read_only_hint is None:
        updates["read_only_hint"] = False
    return annotations.model_copy(update=updates) if updates else annotations


def json_tool_result(payload: dict[str, Any], *, is_error: bool = False) -> types.CallToolResult:
    """Serialize a structured tool JSON payload into an MCP CallToolResult."""
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        is_error=is_error,
    )
