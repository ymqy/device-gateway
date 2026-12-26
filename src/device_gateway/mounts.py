"""Mounted stdio MCP servers: macOS TCC disclaim launcher, long-lived sessions, & mount.* tools."""

from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import sys
from typing import Any, NoReturn

POSIX_SPAWN_SETEXEC = 0x0040


# --- macOS TCC Responsibility Disclaim Launcher (zero-import fast path) ------------


def resolve_mount_executable(command: str) -> str:
    """Resolve `~`, PATH lookup, and follow symlinks that target a macOS `.app` bundle."""
    expanded = os.path.expanduser(command)
    found = shutil.which(expanded) or expanded
    if not os.path.exists(found):
        return found
    real = os.path.realpath(found)
    return real if ".app/" in real else found


def _darwin_exec_disclaimed(target: str, exec_argv: list[str]) -> None:
    """Replace the current process image via posix_spawn(POSIX_SPAWN_SETEXEC) + setdisclaim."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.posix_spawnattr_init.argtypes = [ctypes.c_void_p]
    lib.posix_spawnattr_init.restype = ctypes.c_int
    lib.posix_spawnattr_destroy.argtypes = [ctypes.c_void_p]
    lib.posix_spawnattr_destroy.restype = ctypes.c_int
    lib.posix_spawnattr_setflags.argtypes = [ctypes.c_void_p, ctypes.c_short]
    lib.posix_spawnattr_setflags.restype = ctypes.c_int
    lib.responsibility_spawnattrs_setdisclaim.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.responsibility_spawnattrs_setdisclaim.restype = ctypes.c_int
    lib.posix_spawn.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_char_p),
        ctypes.POINTER(ctypes.c_char_p),
    ]
    lib.posix_spawn.restype = ctypes.c_int

    attr = ctypes.create_string_buffer(128)
    if lib.posix_spawnattr_init(attr) != 0:
        return
    try:
        if lib.posix_spawnattr_setflags(attr, POSIX_SPAWN_SETEXEC) != 0:
            return
        if lib.responsibility_spawnattrs_setdisclaim(attr, 1) != 0:
            return
        c_argv = (ctypes.c_char_p * (len(exec_argv) + 1))(
            *(os.fsencode(a) for a in exec_argv), None
        )
        env_bytes = [
            f"{k}={v}".encode("utf-8", errors="surrogateescape") for k, v in os.environ.items()
        ]
        c_envp = (ctypes.c_char_p * (len(env_bytes) + 1))(*env_bytes, None)
        pid = ctypes.c_int(0)
        lib.posix_spawn(ctypes.byref(pid), os.fsencode(target), None, attr, c_argv, c_envp)
    finally:
        lib.posix_spawnattr_destroy(attr)


def exec_disclaimed(argv: list[str]) -> NoReturn:
    """Exec the target command directly, disclaiming macOS TCC responsibility when supported."""
    if not argv:
        raise ValueError("argv must not be empty")
    target = resolve_mount_executable(argv[0])
    exec_argv = [target, *argv[1:]]
    if sys.platform == "darwin":
        with contextlib.suppress(OSError, AttributeError):
            _darwin_exec_disclaimed(target, exec_argv)
    os.execvpe(target, exec_argv, os.environ)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.stderr.write("usage: python -m device_gateway.mounts <cmd> [args...]\n")
        raise SystemExit(2)
    exec_disclaimed(sys.argv[1:])

import asyncio  # noqa: E402
import logging  # noqa: E402
import time  # noqa: E402
from collections.abc import Awaitable, Callable  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402

import mcp.types as types  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402
from mcp.shared.exceptions import MCPError  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from .core import (  # noqa: E402
    json_tool_result,
    normalize_tool_annotations,
    sanitize_tool_parameters,
)
from .core.config import Config, MountConfig  # noqa: E402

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


# --- Persistent Mount Manager ------------------------------------------------------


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
    all_tools: list[types.Tool] = field(default_factory=list)
    all_tool_map: dict[str, str] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    dead: asyncio.Event = field(default_factory=asyncio.Event)
    initial_done: asyncio.Event = field(default_factory=asyncio.Event)
    dirty: bool = False
    last_used_at: float | None = None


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

    def is_tool_read_only(self, tool_name: str) -> bool:
        resolved = self._resolve_any(tool_name.strip())
        if resolved is None:
            return False
        mount, orig = resolved
        gw_name = f"{mount.prefix}.{orig}"
        tool_obj = next((t for t in mount.all_tools if t.name == gw_name), None)
        return bool(tool_obj and tool_obj.annotations and tool_obj.annotations.read_only_hint)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        for mount in self._mounts.values():
            if (original := mount.tool_map.get(name)) is not None:
                return await self.call(mount, original, arguments)
        return json_tool_result({"ok": False, "error": f"unknown tool: {name}"}, is_error=True)

    @staticmethod
    def _stdio_params(mount: _Mount) -> StdioServerParameters:
        cmd = os.path.expanduser(mount.cfg.command)
        if sys.platform == "darwin" and mount.cfg.disclaim:
            command = sys.executable
            args = ["-m", "device_gateway.mounts", cmd, *mount.cfg.args]
        else:
            command = cmd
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
                    mount.dirty = False
                    mount.last_used_at = None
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
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            )
        if tool_name in mount.cfg.destructiveTools:
            return types.ToolAnnotations(
                read_only_hint=False, destructive_hint=True, open_world_hint=False
            )
        return normalize_tool_annotations(source) if source is not None else None

    async def _sync_tools(self, mount: _Mount, session: ClientSession) -> None:
        result = await session.list_tools()
        allowed = set(mount.cfg.tools) or None
        pinned: list[types.Tool] = []
        pinned_map: dict[str, str] = {}
        all_tools: list[types.Tool] = []
        all_map: dict[str, str] = {}
        note = mount.cfg.descriptionNote.strip()
        for t in result.tools:
            gw_name = f"{mount.prefix}.{t.name}"
            base_desc = f"[mounted from {mount.prefix}]\n{t.description or ''}".strip()
            desc = f"{base_desc}\n\n[gateway note] {note}" if note else base_desc
            wrapped = types.Tool(
                name=gw_name,
                title=t.title,
                description=desc,
                input_schema=sanitize_tool_parameters(dict(t.input_schema or {"type": "object"})),
                output_schema=dict(t.output_schema) if t.output_schema is not None else None,
                annotations=self._effective_annotations(mount, t.name, t.annotations),
                icons=getattr(t, "icons", None),
            )
            all_tools.append(wrapped)
            all_map[gw_name] = t.name
            if allowed is None or t.name in allowed:
                pinned.append(wrapped)
                pinned_map[gw_name] = t.name
        mount.tools = pinned
        mount.tool_map = pinned_map
        mount.all_tools = all_tools
        mount.all_tool_map = all_map
        mount.tool_count = len(pinned)

    def _resolve_any(self, name: str, mount_prefix: str = "") -> tuple[_Mount, str] | None:
        if mount_prefix:
            mount = self._mounts.get(mount_prefix)
            if mount is None:
                return None
            if orig := mount.all_tool_map.get(name):
                return mount, orig
            full = f"{mount_prefix}.{name}"
            if orig := mount.all_tool_map.get(full):
                return mount, orig
            return None
        for mount in self._mounts.values():
            if orig := mount.all_tool_map.get(name):
                return mount, orig
        matches = [
            (mount, orig)
            for mount in self._mounts.values()
            if (orig := mount.all_tool_map.get(f"{mount.prefix}.{name}")) is not None
        ]
        return matches[0] if len(matches) == 1 else None

    def inspect_tools(self, mount_prefix: str = "", tool_name: str = "") -> dict[str, Any]:
        """Return full schemas for one mounted tool or summarize all available mounted tools."""
        if tool_name.strip():
            resolved = self._resolve_any(tool_name.strip(), mount_prefix.strip())
            if resolved is None:
                return {
                    "ok": False,
                    "error": f"mounted tool not found: {tool_name}",
                    "hint": "call mount.tools() without tool to list all available names.",
                }
            mount, orig = resolved
            gw_name = f"{mount.prefix}.{orig}"
            tool_obj = next((t for t in mount.all_tools if t.name == gw_name), None)
            if tool_obj is None:
                return {"ok": False, "error": f"mounted tool schema unavailable: {gw_name}"}
            return {
                "ok": True,
                "mount": mount.prefix,
                "name": gw_name,
                "pinned": gw_name in mount.tool_map,
                "description": tool_obj.description or "",
                "input_schema": tool_obj.input_schema,
            }

        mounts_out: list[dict[str, Any]] = []
        for prefix, mount in self._mounts.items():
            if mount_prefix.strip() and prefix != mount_prefix.strip():
                continue
            mounts_out.append(
                {
                    "mount": prefix,
                    "status": mount.status,
                    "pinnedCount": mount.tool_count,
                    "totalCount": len(mount.all_tools),
                    "tools": [
                        {
                            "name": t.name,
                            "pinned": t.name in mount.tool_map,
                            "summary": (t.description or "").splitlines()[-1][:140]
                            if (t.description or "").strip()
                            else "",
                        }
                        for t in mount.all_tools
                    ],
                }
            )
        return {"ok": True, "mounts": mounts_out}

    async def call_any(
        self, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> types.CallToolResult:
        """Invoke any mounted tool (pinned or unpinned) over the shared long-lived session."""
        resolved = self._resolve_any(tool_name.strip())
        if resolved is None:
            return json_tool_result(
                {
                    "ok": False,
                    "error": f"unknown mounted tool: {tool_name}",
                    "hint": "call mount.tools() to inspect available mounted tool names.",
                },
                is_error=True,
            )
        mount, original = resolved
        return await self.call(mount, original, arguments or {})

    async def call(
        self, mount: _Mount, original: str, arguments: dict[str, Any]
    ) -> types.CallToolResult:
        async with mount.lock:
            if (session := mount.session) is None:
                return self._unavailable(mount)
            try:
                reset_tool = mount.cfg.resetTool.strip()
                idle_s = mount.cfg.idleResetSeconds
                if (
                    reset_tool
                    and idle_s > 0
                    and original != reset_tool
                    and mount.dirty
                    and mount.last_used_at is not None
                    and (time.monotonic() - mount.last_used_at) >= idle_s
                    and reset_tool in mount.all_tool_map.values()
                ):
                    log.info("mount %s idle >= %ss; running %s", mount.prefix, idle_s, reset_tool)
                    await session.call_tool(reset_tool, {})
                    mount.dirty = False
                result = await session.call_tool(original, arguments)
                if reset_tool and original == reset_tool:
                    mount.dirty = False
                    mount.last_used_at = None
                else:
                    mount.dirty = True
                    mount.last_used_at = time.monotonic()
                return result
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
            {
                "name": m.prefix,
                "status": m.status,
                "toolCount": m.tool_count,
                "totalToolCount": len(m.all_tools),
            }
            for m in self._mounts.values()
        ]


# --- MCP Tool Registration (mount.tools / mount.call) ------------------------------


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
            "shortcuts) or fetch the full schema for a specific `tool` (e.g. `gui.js`)."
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
        error_hint="pass `tool` (e.g. `gui.js`) and `arguments` object.",
        description=(
            "Invoke any tool on a mounted MCP server (pinned or unpinned) over the shared "
            "long-lived session. Check schema first with `mount.tools(tool=...)`."
        ),
    )
