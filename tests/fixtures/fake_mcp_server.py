"""Fake stdio MCP server for M3 mount tests (mcp SDK, run as a plain script).

Tools:
  alpha(text)  - always available; echoes the text in a JSON payload
  beta(x)      - second tool, used to prove whitelist filtering hides it
  boom()       - hard-exits the process mid-call (simulated crash)

Environment controls (read at startup):
  FAKE_PID_FILE   - write os.getpid() here so tests can SIGKILL the child
  FAKE_FAIL_START - "1": exit(3) immediately, never serving (spawn-failure path)
"""

from __future__ import annotations

import json
import os
import sys

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations


def main() -> None:
    if os.environ.get("FAKE_FAIL_START") == "1":
        os._exit(3)
    pid_file = os.environ.get("FAKE_PID_FILE")
    if pid_file:
        with open(pid_file, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))

    server = MCPServer(name="fake-mcp")

    @server.tool(
        description="Alpha tool: returns {ok, tool:'alpha', echo:<text>}.",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def alpha(text: str = "hello") -> str:
        return json.dumps({"ok": True, "tool": "alpha", "echo": text})

    @server.tool(
        description="Beta tool: returns {ok, tool:'beta', x:<x>}.",
        annotations=ToolAnnotations(destructive_hint=True),
    )
    def beta(x: int = 1) -> str:
        return json.dumps({"ok": True, "tool": "beta", "x": x})

    @server.tool(description="Boom tool: kills this server process (crash drill).")
    def boom() -> str:
        sys.stdout.flush()
        os._exit(7)
        return "unreachable"

    if os.environ.get("FAKE_GUI") == "1":

        @server.tool()
        def js(code: str) -> str:
            return json.dumps({"ok": True, "code": code})

        @server.tool()
        def js_reset() -> str:
            return json.dumps({"ok": True, "reset": True})

    server.run()  # stdio transport


if __name__ == "__main__":
    main()
