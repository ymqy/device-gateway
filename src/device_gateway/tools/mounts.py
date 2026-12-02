"""mount.tools / mount.call: full-catalog discovery & invocation for mounted MCP servers."""

from __future__ import annotations

from typing import Any

import mcp.types as types
from mcp.types import ToolAnnotations

from ..mounts.manager import MountManager


def _mount_tools(mounts: MountManager, mount: str = "", tool: str = "") -> dict[str, Any]:
    return mounts.inspect_tools(mount_prefix=mount, tool_name=tool)


async def _mount_call(
    mounts: MountManager, tool: str, arguments: dict[str, Any] | None = None
) -> types.CallToolResult:
    return await mounts.call_any(tool, arguments or {})


def register(server: Any, mounts: MountManager) -> None:
    server.register_tool(
        _mount_tools,
        mounts,
        name="mount.tools",
        title="Inspect mounted MCP tools",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        error_hint="call mount.tools() to list all mounted tools, or pass `tool` for full schema.",
        description=(
            "List all mounted MCP tools (including unpinned/advanced tools beyond the top-level "
            "shortcuts) or fetch the full schema for a specific `tool` (e.g. `gui.run_script`)."
        ),
    )
    server.register_tool(
        _mount_call,
        mounts,
        name="mount.call",
        title="Call any mounted MCP tool",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, open_world_hint=False
        ),
        error_hint="pass `tool` (e.g. `gui.run_script`) and `arguments` object.",
        description=(
            "Invoke any tool on a mounted MCP server (pinned or unpinned) over the shared "
            "long-lived session. Check schema first with `mount.tools(tool=...)`."
        ),
    )
