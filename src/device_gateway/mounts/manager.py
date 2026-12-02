"""Mounted stdio MCP servers: long-lived shared sessions, auto-restart, and forwarding."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import mcp.types as types
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.exceptions import MCPError

from ..core import json_tool_result
from ..core.config import Config, MountConfig

log = logging.getLogger(__name__)

BACKOFF_START = 1.0
BACKOFF_MAX = 60.0
WATCH_INTERVAL = 1.0
PING_TIMEOUT = 3.0
STARTUP_WARMUP_TIMEOUT = 3.0
ERR_METHOD_NOT_FOUND = -32601

STATUS_CONNECTED = "connected"
STATUS_RESTARTING = "restarting"
STATUS_FAILED = "failed"
STATUS_DISABLED = "disabled"


@dataclass
class _Mount:
    prefix: str
    cfg: MountConfig
    status: str = STATUS_RESTARTING
    ever_connected: bool = False
    tool_count: int = 0
    last_error: str | None = None
    session: ClientSession | None = None
    tools: list[types.Tool] = field(default_factory=list)
    tool_map: dict[str, str] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    dead: asyncio.Event = field(default_factory=asyncio.Event)
    initial_done: asyncio.Event = field(default_factory=asyncio.Event)


class MountManager:
    """Spawns/monitors/restarts mounted stdio servers and forwards tool calls."""

    def __init__(self, cfg: Config):
        self._mounts = {
            prefix: _Mount(
                prefix=prefix,
                cfg=mount,
                status=STATUS_DISABLED if not mount.enabled else STATUS_RESTARTING,
            )
            for prefix, mount in cfg.mounts.items()
        }
        self._on_tools_changed: Callable[[], Awaitable[None]] | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._stopping = False
        self._warmed_up = False

    def attach(self, on_tools_changed: Callable[[], Awaitable[None]]) -> None:
        self._on_tools_changed = on_tools_changed

    async def start(self) -> None:
        enabled = [m for m in self._mounts.values() if m.cfg.enabled]
        for mount in enabled:
            self._tasks.append(
                asyncio.create_task(self._supervise(mount), name=f"dg-mount-{mount.prefix}")
            )
        if enabled:
            waiters = [asyncio.create_task(m.initial_done.wait()) for m in enabled]
            _, pending = await asyncio.wait(waiters, timeout=STARTUP_WARMUP_TIMEOUT)
            for t in pending:
                t.cancel()
        self._warmed_up = True

    async def stop(self) -> None:
        self._stopping = True
        for m in self._mounts.values():
            m.dead.set()
            m.initial_done.set()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()

    def list_tools(self) -> list[types.Tool]:
        return [tool for mount in self._mounts.values() for tool in mount.tools]

    def owns_tool(self, name: str) -> bool:
        return any(name in mount.tool_map for mount in self._mounts.values())

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        for mount in self._mounts.values():
            if (original := mount.tool_map.get(name)) is not None:
                return await self.call(mount, original, arguments)
        return json_tool_result({"ok": False, "error": f"unknown tool: {name}"}, is_error=True)

    @staticmethod
    def _stdio_params(mount: _Mount) -> StdioServerParameters:
        if sys.platform == "darwin" and mount.cfg.disclaim:
            command = sys.executable
            args = ["-m", "device_gateway.mounts.disclaim", mount.cfg.command, *mount.cfg.args]
        else:
            command = mount.cfg.command
            args = list(mount.cfg.args)
        return StdioServerParameters(command=command, args=args, env=dict(mount.cfg.env) or None)

    async def _supervise(self, mount: _Mount) -> None:
        backoff = BACKOFF_START
        while not self._stopping:
            params = self._stdio_params(mount)
            try:
                async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                    await session.initialize()
                    await self._sync_tools(mount, session)
                    mount.session = session
                    mount.dead.clear()
                    mount.ever_connected = True
                    mount.status = STATUS_CONNECTED
                    mount.last_error = None
                    mount.initial_done.set()
                    backoff = BACKOFF_START
                    if self._warmed_up and self._on_tools_changed is not None:
                        await self._on_tools_changed()
                    await self._watch(mount, session)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                mount.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("mount %s failed: %s", mount.prefix, mount.last_error)
            finally:
                mount.session = None
            if self._stopping:
                break
            mount.status = STATUS_RESTARTING if mount.ever_connected else STATUS_FAILED
            mount.initial_done.set()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    async def _watch(self, mount: _Mount, session: ClientSession) -> None:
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
                    await mount.dead.wait()
                return
            except Exception:
                return

    @staticmethod
    def _effective_annotations(
        mount: _Mount, tool_name: str, source: types.ToolAnnotations | None
    ) -> types.ToolAnnotations | None:
        if tool_name in mount.cfg.readOnlyTools:
            return types.ToolAnnotations(
                read_only_hint=True, destructive_hint=False, open_world_hint=False
            )
        if tool_name in mount.cfg.destructiveTools:
            return types.ToolAnnotations(
                read_only_hint=False, destructive_hint=True, open_world_hint=False
            )
        return source

    async def _sync_tools(self, mount: _Mount, session: ClientSession) -> None:
        result = await session.list_tools()
        allowed = set(mount.cfg.tools) or None
        tools: list[types.Tool] = []
        tool_map: dict[str, str] = {}
        for t in result.tools:
            if allowed is not None and t.name not in allowed:
                continue
            gw_name = f"{mount.prefix}.{t.name}"
            tool_map[gw_name] = t.name
            tools.append(
                types.Tool(
                    name=gw_name,
                    title=t.title,
                    description=f"[mounted from {mount.prefix}]\n{t.description or ''}".strip(),
                    input_schema=dict(t.input_schema or {"type": "object"}),
                    output_schema=dict(t.output_schema) if t.output_schema is not None else None,
                    annotations=self._effective_annotations(mount, t.name, t.annotations),
                    icons=getattr(t, "icons", None),
                )
            )
        mount.tools = tools
        mount.tool_map = tool_map
        mount.tool_count = len(tools)

    async def call(
        self, mount: _Mount, original: str, arguments: dict[str, Any]
    ) -> types.CallToolResult:
        async with mount.lock:
            if (session := mount.session) is None:
                return self._unavailable(mount)
            try:
                return await session.call_tool(original, arguments)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                mount.last_error = f"{type(exc).__name__}: {exc}"
                mount.dead.set()
                if mount.ever_connected:
                    mount.status = STATUS_RESTARTING
                log.warning("mount %s call %s failed: %s", mount.prefix, original, mount.last_error)
                return self._unavailable(mount)

    def _unavailable(self, mount: _Mount) -> types.CallToolResult:
        if mount.status == STATUS_DISABLED:
            err, hint = (
                f"mount {mount.prefix} is disabled",
                f"set mounts.{mount.prefix}.enabled=true in the gateway config to use these tools",
            )
        else:
            err = f"mount {mount.prefix} is {mount.status}"
            detail = f" (last error: {mount.last_error})" if mount.last_error else ""
            hint = f"the mounted server is restarting automatically; retry shortly.{detail}"
        return json_tool_result({"ok": False, "error": err, "hint": hint}, is_error=True)

    def statuses(self) -> list[dict[str, Any]]:
        return [
            {"name": m.prefix, "status": m.status, "toolCount": m.tool_count}
            for m in self._mounts.values()
        ]
