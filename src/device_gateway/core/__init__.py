"""Core foundations: DG_HOME layout, configuration schema, SQLite store, and helpers."""

from __future__ import annotations

import json
from typing import Any

import mcp.types as types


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
