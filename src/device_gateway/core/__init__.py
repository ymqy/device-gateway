"""Core foundations: DG_HOME layout, configuration schema, SQLite store, and helpers."""

from __future__ import annotations

import json
from typing import Any

import mcp.types as types


def json_tool_result(payload: dict[str, Any], *, is_error: bool = False) -> types.CallToolResult:
    """Serialize a structured tool JSON payload into an MCP CallToolResult."""
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        is_error=is_error,
    )
