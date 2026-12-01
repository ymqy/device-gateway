"""Mounted stdio MCP servers (M3, DESIGN.md sections 3/4/5.3).

Each enabled `mounts.<prefix>` entry is spawned as a stdio MCP child process
when the gateway starts (ASGI lifespan) and stays up for the whole process
lifetime: one shared ClientSession for every device, never per-request spawns
(GUI session state would be lost). The child's tool table is pulled once per
connection, filtered by the `tools` whitelist, and merged into the gateway
tool surface as `<prefix>.<original>` with the source description (prefixed
with a `[mounted from <prefix>]` line), annotations and schemas passed
through.

Calls are forwarded verbatim over the single session, serialized with an
asyncio.Lock (GUI semantics require ordering). If the child dies, a supervisor
task reconnects with exponential backoff (1s -> 2s -> 4s -> ... capped at
60s); the tool table stays registered across the gap and calls return a
structured `{ok:false, error:"mount <prefix> is restarting", hint}` instead
of a bare exception. On gateway shutdown the children are terminated (the
SDK transport closes stdin, then kills the process tree).

Statuses reported to device.info: connected | restarting (was up, reconnect-
ing) | failed (never connected since this gateway started) | disabled.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import mcp_types as types
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.tools.base import Tool as RegisteredTool
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase
from mcp.shared.exceptions import MCPError
from pydantic import ConfigDict

from ..config import Config, MountConfig

log = logging.getLogger(__name__)

BACKOFF_START = 1.0  # first reconnect delay; doubles per failed attempt
BACKOFF_MAX = 60.0
WATCH_INTERVAL = 1.0  # ping cadence while a mount is idle
PING_TIMEOUT = 3.0  # a child that misses a ping is considered dead
ERR_METHOD_NOT_FOUND = -32601  # JSON-RPC: server alive but cannot answer ping

STATUS_CONNECTED = "connected"
STATUS_RESTARTING = "restarting"
STATUS_FAILED = "failed"
STATUS_DISABLED = "disabled"


class _PassthroughArgs(ArgModelBase):
    """Argument model for forwarded tools: accepts any object, forwards it verbatim."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="allow")

    def model_dump_one_level(self) -> dict[str, Any]:
        return {**self.__dict__, **(self.model_extra or {})}


@dataclass
class _Mount:
    """Live state of one configured mount (single gateway event loop)."""

    prefix: str
    cfg: MountConfig
    status: str = STATUS_RESTARTING
    ever_connected: bool = False
    tool_count: int = 0
    registered: dict[str, str] = field(default_factory=dict)  # gateway name -> original
    last_error: str | None = None
    session: ClientSession | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    dead: asyncio.Event = field(default_factory=asyncio.Event)  # set on death / shutdown


class MountManager:
    """Spawns/monitors/restarts mounted stdio servers and forwards tool calls."""

    def __init__(self, cfg: Config):
        self._mounts: dict[str, _Mount] = {
            prefix: _Mount(
                prefix=prefix,
                cfg=mount,
                status=STATUS_DISABLED if not mount.enabled else STATUS_RESTARTING,
            )
            for prefix, mount in cfg.mounts.items()
        }
        self._server: MCPServer | None = None
        self._tasks: list[asyncio.Task] = []
        self._stopping = False

    def attach(self, server: MCPServer) -> None:
        """Wire the gateway server (tool surface) this manager registers into."""
        self._server = server

    # -- lifecycle (ASGI lifespan) -------------------------------------------------

    @asynccontextmanager
    async def lifespan(self, app: MCPServer):  # noqa: ARG002 - MCPServer lifespan signature
        await self.start()
        try:
            yield
        finally:
            await self.stop()

    async def start(self) -> None:
        for mount in self._mounts.values():
            if mount.cfg.enabled:
                self._tasks.append(
                    asyncio.create_task(self._supervise(mount), name=f"dg-mount-{mount.prefix}")
                )

    async def stop(self) -> None:
        self._stopping = True
        for mount in self._mounts.values():
            mount.dead.set()  # wake watchers so supervisors leave the stdio context
        for task in self._tasks:
            task.cancel()  # stdio_client's shutdown is shielded: stdin closes, tree dies
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()

    # -- supervisor ------------------------------------------------------------------

    async def _supervise(self, mount: _Mount) -> None:
        backoff = BACKOFF_START
        params = StdioServerParameters(
            command=mount.cfg.command,
            args=list(mount.cfg.args),
            env=dict(mount.cfg.env) or None,
        )
        while not self._stopping:
            try:
                async with (
                    stdio_client(params) as (read, write),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    await self._sync_tools(mount, session)
                    mount.session = session
                    mount.dead.clear()
                    mount.ever_connected = True
                    mount.status = STATUS_CONNECTED
                    mount.last_error = None
                    backoff = BACKOFF_START
                    log.info("mount %s connected (%d tools)", mount.prefix, mount.tool_count)
                    await self._watch(mount, session)
                    log.warning("mount %s lost its child process", mount.prefix)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # spawn failure, init failure or a dead child
                mount.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("mount %s failed: %s", mount.prefix, mount.last_error)
            finally:
                mount.session = None
            if self._stopping:
                break
            mount.status = STATUS_RESTARTING if mount.ever_connected else STATUS_FAILED
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    async def _watch(self, mount: _Mount, session: ClientSession) -> None:
        """Return when the child dies (ping fails/hangs) or the gateway stops.

        Only pings while the mount is idle: an in-flight forwarded call is the
        liveness signal for a busy child (a long GUI action must not be killed
        by a missed ping). A server that answers `ping` with method-not-found
        is alive but ping-incapable: detection then relies on call failures.
        """
        while not self._stopping and not mount.dead.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(mount.dead.wait(), timeout=WATCH_INTERVAL)
            if self._stopping or mount.dead.is_set() or mount.lock.locked():
                continue
            try:
                await asyncio.wait_for(session.send_ping(), timeout=PING_TIMEOUT)
            except asyncio.CancelledError:
                raise
            except MCPError as exc:
                if exc.error.code == ERR_METHOD_NOT_FOUND:
                    log.info(
                        "mount %s: server has no ping; watchdog relies on call errors", mount.prefix
                    )
                    return
                return  # connection-level protocol failure: treat as dead
            except Exception:
                return  # dead or unresponsive child: reconnect cycle takes over

    # -- tool surface -----------------------------------------------------------------

    async def _sync_tools(self, mount: _Mount, session: ClientSession) -> None:
        """(Re)register the whitelisted source tools as `<prefix>.<original>`."""
        if self._server is None:
            raise RuntimeError("MountManager.attach(server) was never called")
        result = await session.list_tools()
        allowed = set(mount.cfg.tools) or None
        desired = {t.name: t for t in result.tools if allowed is None or t.name in allowed}
        if allowed is not None:
            missing = sorted(allowed - {t.name for t in result.tools})
            if missing:
                log.warning(
                    "mount %s: whitelist entries not offered by server: %s", mount.prefix, missing
                )
        for name in list(mount.registered):
            with contextlib.suppress(Exception):
                self._server.remove_tool(name)
            mount.registered.pop(name)
        for original, tool in desired.items():
            gw_name = f"{mount.prefix}.{original}"
            self._register_tool(mount, gw_name, original, tool)
            mount.registered[gw_name] = original
        mount.tool_count = len(mount.registered)

    def _register_tool(self, mount: _Mount, gw_name: str, original: str, tool: types.Tool) -> None:
        assert self._server is not None  # noqa: S101 - set in attach(), checked in _sync_tools

        async def forward(**arguments: Any) -> types.CallToolResult:
            return await self.call(mount, original, arguments)

        description = f"[mounted from {mount.prefix}]\n{tool.description or ''}".strip()
        self._server.add_tool(
            forward,
            name=gw_name,
            title=tool.title,
            description=description,
            annotations=tool.annotations,
            structured_output=False,  # the child's CallToolResult passes through untouched
        )
        registered = self._server._tool_manager.get_tool(gw_name)  # noqa: SLF001 - no public accessor
        assert registered is not None  # noqa: S101
        _publish_source_schema(registered, tool)

    # -- forwarding --------------------------------------------------------------------

    async def call(
        self, mount: _Mount, original: str, arguments: dict[str, Any]
    ) -> types.CallToolResult:
        async with mount.lock:  # one call at a time on the shared session (GUI ordering)
            session = mount.session
            if session is None:
                return self._unavailable(mount)
            try:
                return await session.call_tool(original, arguments)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # child died mid-call: report, then let the supervisor heal it
                mount.last_error = f"{type(exc).__name__}: {exc}"
                mount.dead.set()
                if mount.ever_connected:
                    mount.status = STATUS_RESTARTING
                log.warning("mount %s call %s failed: %s", mount.prefix, original, mount.last_error)
                return self._unavailable(mount)

    def _unavailable(self, mount: _Mount) -> types.CallToolResult:
        if mount.status == STATUS_DISABLED:
            error, hint = (
                f"mount {mount.prefix} is disabled",
                f"set mounts.{mount.prefix}.enabled=true in the gateway config to use these tools",
            )
        else:
            # status is kept current by the supervisor and the call path below
            error = f"mount {mount.prefix} is {mount.status}"
            detail = f" (last error: {mount.last_error})" if mount.last_error else ""
            hint = (
                "the mounted server is being restarted automatically with backoff; "
                "retry shortly, and check device.info mounts or the gateway log if it persists"
                f"{detail}"
            )
        payload = {"ok": False, "error": error, "hint": hint}
        text = json.dumps(payload)
        # is_error=True: the call failed (spec-exempt from the source outputSchema),
        # but the payload stays structured JSON - never a bare exception (convention 2).
        content = [types.TextContent(type="text", text=text)]
        return types.CallToolResult(content=content, is_error=True)

    # -- device.info ---------------------------------------------------------------------

    def statuses(self) -> list[dict[str, Any]]:
        """[{name, status, toolCount}] for the device.info mounts field."""
        return [
            {"name": m.prefix, "status": m.status, "toolCount": m.tool_count}
            for m in self._mounts.values()
        ]


def _publish_source_schema(registered: RegisteredTool, source: types.Tool) -> None:
    """Advertise the source input/output schemas and accept any arguments verbatim."""
    registered.parameters = dict(source.input_schema or {"type": "object"})
    registered.fn_metadata.arg_model = _PassthroughArgs
    if source.output_schema is not None:
        # published but not re-validated: the child owns its own output contract
        registered.fn_metadata.output_schema = dict(source.output_schema)
