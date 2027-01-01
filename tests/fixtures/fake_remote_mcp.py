"""Fake Streamable-HTTP MCP server used as a virtual remoteNode in tests.

Usage: python fake_remote_mcp.py <port>
Env: FAKE_REMOTE_INSTRUCTIONS sets the MCP initialize instructions.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

from mcp.server import MCPServer
from mcp.types import ToolAnnotations


def main() -> None:
    port = int(sys.argv[1])
    instructions = os.environ.get("FAKE_REMOTE_INSTRUCTIONS", "").strip() or None
    server = MCPServer(
        name="fake-remote",
        version="1.0.0",
        instructions=instructions,
    )

    @server.tool(
        description="Device context: returns a fixed status payload.",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    def context(action: str = "status") -> str:
        return json.dumps({"ok": True, "action": action, "device": {"name": "Fake Phone"}})

    asyncio.run(
        server.run_streamable_http_async(
            host="127.0.0.1",
            port=port,
            streamable_http_path="/mcp",
            stateless_http=True,
        )
    )


if __name__ == "__main__":
    main()
