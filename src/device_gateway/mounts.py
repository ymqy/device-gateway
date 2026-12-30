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
import json  # noqa: E402
import logging  # noqa: E402
import secrets  # noqa: E402
import time  # noqa: E402
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from pathlib import Path  # noqa: E402
from urllib.parse import urlparse  # noqa: E402

import httpx2  # noqa: E402
import mcp.types as types  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402
from mcp.client.streamable_http import (  # noqa: E402
    create_mcp_http_client,
    streamable_http_client,
)
from mcp.shared.exceptions import MCPError  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from .core import (  # noqa: E402
    json_tool_result,
    normalize_tool_annotations,
    sanitize_tool_parameters,
)
from .core.config import Config, MountConfig, MountOAuthConfig  # noqa: E402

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


# --- Remote HTTP Transport & OAuth 2.1 Refresh Helpers -----------------------------

OAUTH_REFRESH_SKEW_SECONDS = 60.0


class _ResolveTransport(httpx2.AsyncHTTPTransport):
    """Overrides DNS resolution for specific hosts while preserving Host & TLS SNI."""

    def __init__(self, host_map: dict[str, str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._host_map = dict(host_map)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        host = request.url.host
        if host in self._host_map:
            orig_host = host
            new_url = request.url.copy_with(host=self._host_map[host])
            headers = request.headers.copy()
            if "host" not in headers:
                port = request.url.port
                headers["host"] = f"{orig_host}:{port}" if port else orig_host
            ext = dict(request.extensions)
            ext["sni_hostname"] = orig_host
            request = httpx2.Request(
                request.method,
                new_url,
                headers=headers,
                stream=request.stream,
                extensions=ext,
            )
        return await super().handle_async_request(request)


class _OAuthRefreshAuth(httpx2.Auth):
    """Bearer auth backed by a JSON token file with automatic OAuth 2.1 refresh."""

    def __init__(self, cfg: MountOAuthConfig, host_map: dict[str, str] | None = None) -> None:
        self._token_url = cfg.tokenUrl
        self._client_id = cfg.clientId
        self._token_file = Path(cfg.tokenFile).expanduser()
        self._host_map = dict(host_map or {})
        self._lock = asyncio.Lock()
        self._access_token = ""
        self._refresh_token = ""
        self._expires_at = 0.0
        self._load_tokens()

    def _load_tokens(self) -> None:
        if not self._token_file.is_file():
            return
        try:
            data = json.loads(self._token_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("failed to read oauth token file %s: %s", self._token_file, exc)
            return
        if isinstance(data, dict):
            self._access_token = str(data.get("access_token") or "")
            self._refresh_token = str(data.get("refresh_token") or "")
            raw_exp = data.get("expires_at")
            self._expires_at = float(raw_exp) if isinstance(raw_exp, (int, float)) else 0.0

    def _save_tokens(self) -> None:
        self._token_file.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            self._token_file.parent.chmod(0o700)
        payload = {
            "access_token": self._access_token,
            "refresh_token": self._refresh_token,
            "expires_at": self._expires_at,
            "client_id": self._client_id,
            "token_url": self._token_url,
        }
        tmp = self._token_file.with_suffix(f"{self._token_file.suffix}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        with contextlib.suppress(OSError):
            tmp.chmod(0o600)
        os.replace(tmp, self._token_file)

    def _needs_refresh(self) -> bool:
        if not self._access_token:
            return True
        return bool(
            self._expires_at and time.time() >= self._expires_at - OAUTH_REFRESH_SKEW_SECONDS
        )

    async def _ensure_token(self, *, failed_token: str | None = None) -> str:
        if failed_token is None and not self._needs_refresh():
            return self._access_token
        async with self._lock:
            if (
                failed_token is not None
                and self._access_token
                and self._access_token != failed_token
            ):
                return self._access_token
            if failed_token is None and not self._needs_refresh():
                return self._access_token
            if not self._refresh_token:
                self._load_tokens()
            if not self._refresh_token:
                raise RuntimeError(f"oauth refresh_token missing in {self._token_file}")
            kwargs: dict[str, Any] = {"timeout": httpx2.Timeout(15.0)}
            if self._host_map:
                kwargs["transport"] = _ResolveTransport(self._host_map)
            async with httpx2.AsyncClient(**kwargs) as client:
                resp = await client.post(
                    self._token_url,
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": self._refresh_token,
                        "client_id": self._client_id,
                    },
                )
            resp.raise_for_status()
            body = resp.json()
            new_access = str(body.get("access_token") or "")
            if not new_access:
                raise RuntimeError("oauth token refresh response missing access_token")
            self._access_token = new_access
            if new_refresh := body.get("refresh_token"):
                self._refresh_token = str(new_refresh)
            expires_in = body.get("expires_in")
            self._expires_at = (
                time.time() + float(expires_in)
                if isinstance(expires_in, (int, float)) and expires_in > 0
                else 0.0
            )
            self._save_tokens()
            log.info("refreshed oauth token for %s", self._token_url)
            return self._access_token

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = await self._ensure_token()
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            await response.aread()
            token = await self._ensure_token(failed_token=token)
            request.headers["Authorization"] = f"Bearer {token}"
            yield request


@contextlib.asynccontextmanager
async def open_remote_mcp_streams(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    resolve_ip: str = "",
    oauth: MountOAuthConfig | None = None,
) -> AsyncIterator[tuple[Any, Any]]:
    """Open a Streamable HTTP MCP transport with optional IP override & OAuth 2.1 refresh."""
    host_map: dict[str, str] = {}
    if resolve_ip:
        url_host = urlparse(url).hostname
        if url_host:
            host_map[url_host] = resolve_ip
        if oauth is not None:
            token_host = urlparse(oauth.tokenUrl).hostname
            if token_host and token_host == url_host:
                host_map[token_host] = resolve_ip
    auth: httpx2.Auth | None = (
        _OAuthRefreshAuth(oauth, host_map=host_map) if oauth is not None else None
    )
    if host_map:
        client_kwargs: dict[str, Any] = {
            "timeout": httpx2.Timeout(30.0, read=300.0),
            "transport": _ResolveTransport(host_map),
        }
        if headers is not None:
            client_kwargs["headers"] = headers
        if auth is not None:
            client_kwargs["auth"] = auth
        http_cm: Any = httpx2.AsyncClient(**client_kwargs)
    elif auth is not None:
        http_cm = create_mcp_http_client(headers=headers, auth=auth)
    else:
        http_cm = create_mcp_http_client(headers=headers)
    async with (
        http_cm as http_client,
        streamable_http_client(url, http_client=http_client) as streams,
    ):
        yield streams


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
    last_activity_at: float | None = None
    active_call: bool = False
    gui_session_id: str | None = None
    revision: str = field(default_factory=lambda: secrets.token_hex(16))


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
        self._gui_calls: set[asyncio.Task[Any]] = set()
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
        for t in self._gui_calls:
            t.cancel()
        for t in list(self._gui_calls):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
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

    @contextlib.asynccontextmanager
    async def _open_transport(self, mount: _Mount) -> AsyncIterator[tuple[Any, Any]]:
        if mount.cfg.is_remote:
            async with open_remote_mcp_streams(
                mount.cfg.url.strip(),
                headers=dict(mount.cfg.headers) or None,
                resolve_ip=mount.cfg.resolveIp.strip(),
                oauth=mount.cfg.oauth,
            ) as streams:
                yield streams
        else:
            params = self._stdio_params(mount)
            async with stdio_client(params) as streams:
                yield streams

    async def _supervise(self, mount: _Mount) -> None:
        backoff = BACKOFF_START
        while not self._stopping:
            try:
                async with self._open_transport(mount) as (r, w), ClientSession(r, w) as session:
                    await session.initialize()
                    await self._sync_tools(mount, session)
                    mount.session = session
                    mount.dead.clear()
                    mount.dirty = False
                    mount.last_used_at = None
                    mount.last_activity_at = None
                    mount.gui_session_id = None
                    mount.revision = secrets.token_hex(16)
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

    @staticmethod
    def _idle_seconds(mount: _Mount) -> int:
        return (
            mount.cfg.taskIdleResetSeconds if mount.gui_session_id else mount.cfg.idleResetSeconds
        )

    def _idle_due(self, mount: _Mount) -> bool:
        reset = mount.cfg.resetTool.strip()
        return bool(
            reset
            and self._idle_seconds(mount) > 0
            and (mount.dirty or mount.gui_session_id is not None)
            and mount.last_used_at is not None
            and time.monotonic() - mount.last_used_at >= self._idle_seconds(mount)
            and reset in mount.all_tool_map.values()
        )

    @staticmethod
    def _reset_completed(mount: _Mount) -> None:
        mount.dirty = False
        mount.last_used_at = None
        mount.gui_session_id = None
        mount.revision = secrets.token_hex(16)

    async def _reset_locked(
        self, mount: _Mount, session: ClientSession, arguments: dict[str, Any] | None = None
    ) -> types.CallToolResult:
        was_active = mount.active_call
        mount.active_call = True
        try:
            result = await asyncio.wait_for(
                session.call_tool(mount.cfg.resetTool.strip(), arguments or {}), timeout=120.0
            )
        finally:
            mount.active_call = was_active
        if not result.is_error:
            payloads = [result.structured_content]
            for block in result.content:
                if isinstance(block, types.TextContent) and block.text.lstrip().startswith("{"):
                    with contextlib.suppress(ValueError):
                        payloads.append(json.loads(block.text))
            if any(isinstance(p, dict) and p.get("ok") is False for p in payloads):
                return result.model_copy(update={"is_error": True})
            self._reset_completed(mount)
        return result

    async def _settle_gui(
        self, coro: Awaitable[Any], started: asyncio.Event, abandoned: asyncio.Event
    ) -> Any:
        # Caller disconnect/cancel is not a downstream completion acknowledgement.
        # Keep the operation and its lock alive independently until the upstream reply.
        task = asyncio.create_task(coro)
        self._gui_calls.add(task)

        def finished(done: asyncio.Task[Any]) -> None:
            self._gui_calls.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            abandoned.set()
            if not started.is_set():
                task.cancel()
            raise

    async def release(
        self, prefix: str = "gui", *, expected_revision: str | None = None
    ) -> dict[str, Any]:
        started = asyncio.Event()
        return await self._settle_gui(
            self._release(prefix, expected_revision, started), started, asyncio.Event()
        )

    async def _release(
        self, prefix: str, expected_revision: str | None, started: asyncio.Event
    ) -> dict[str, Any]:
        """Release an idle mounted session without interrupting an in-flight call."""
        mount = self._mounts.get(prefix)
        if mount is None or mount.session is None or mount.dead.is_set():
            return {"ok": False, "error": f"mount {prefix} unavailable"}
        if mount.lock.locked():
            return {"ok": False, "error": f"mount {prefix} busy; retry after the call"}
        async with mount.lock:
            started.set()
            session = mount.session
            if session is None or mount.dead.is_set():
                return {"ok": False, "error": f"mount {prefix} unavailable"}
            if expected_revision is not None and expected_revision != mount.revision:
                return {"ok": False, "error": "GUI session changed; refresh and retry"}
            if mount.cfg.resetTool.strip() not in mount.all_tool_map.values():
                return {"ok": False, "error": f"mount {prefix} has no reset tool"}
            try:
                result = await self._reset_locked(mount, session)
            except Exception as exc:
                mount.dead.set()
                return {"ok": False, "error": f"reset failed: {type(exc).__name__}"}
            return {
                "ok": not bool(result.is_error),
                **({"error": "reset tool reported an error"} if result.is_error else {}),
            }

    async def _watch(self, mount: _Mount, session: ClientSession) -> None:
        ping_supported = True
        while not self._stopping and not mount.dead.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(mount.dead.wait(), timeout=WATCH_INTERVAL)
            if self._stopping or mount.dead.is_set() or mount.lock.locked():
                continue
            try:
                async with mount.lock:
                    if self._idle_due(mount):
                        log.info("mount %s idle; releasing session", mount.prefix)
                        result = await self._reset_locked(mount, session)
                        if result.is_error:
                            log.warning("mount %s idle reset failed", mount.prefix)
                            # Do not advertise a released session; retry after the idle interval.
                            mount.last_used_at = time.monotonic()
                            mount.last_activity_at = time.time()
                    if ping_supported:
                        try:
                            await asyncio.wait_for(session.send_ping(), timeout=PING_TIMEOUT)
                        except MCPError as exc:
                            if exc.error.code != ERR_METHOD_NOT_FOUND:
                                raise
                            ping_supported = False
            except asyncio.CancelledError:
                raise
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
            schema = sanitize_tool_parameters(dict(t.input_schema or {"type": "object"}))
            if mount.prefix == "gui" and t.name in ("js", mount.cfg.resetTool):
                schema["properties"] = {
                    **schema.get("properties", {}),
                    "gui_session_id": {
                        "type": "string",
                        "description": (
                            "Task handle returned by gui.session_begin. "
                            "Required while a task owns the GUI."
                        ),
                    },
                }
            wrapped = types.Tool(
                name=gw_name,
                title=t.title,
                description=desc,
                input_schema=schema,
                output_schema=dict(t.output_schema) if t.output_schema is not None else None,
                annotations=self._effective_annotations(mount, t.name, t.annotations),
                icons=getattr(t, "icons", None),
            )
            all_tools.append(wrapped)
            all_map[gw_name] = t.name
            if allowed is None or t.name in allowed:
                pinned.append(wrapped)
                pinned_map[gw_name] = t.name
        if (
            mount.prefix == "gui"
            and "gui.js" in pinned_map
            and mount.cfg.resetTool in pinned_map.values()
        ):
            begin = types.Tool(
                name="gui.session_begin",
                description=(
                    "Acquire an exclusive, temporary GUI task handle. Pass gui_session_id to every "
                    "gui.js and gui.js_reset call; reset once when the complete GUI task ends. "
                    "If busy, wait or ask the owner to release; never reset another task."
                ),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                annotations=types.ToolAnnotations(
                    read_only_hint=False, destructive_hint=False, open_world_hint=False
                ),
            )
            pinned.append(begin)
            all_tools.append(begin)
            pinned_map[begin.name] = "__session_begin__"
            all_map[begin.name] = "__session_begin__"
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
        if mount.prefix == "gui":
            if mount.lock.locked():
                return json_tool_result(
                    {"ok": False, "error": "GUI busy; retry from fresh state"}, is_error=True
                )
            started, abandoned = asyncio.Event(), asyncio.Event()
            return await self._settle_gui(
                self._call(mount, original, arguments, started, abandoned), started, abandoned
            )
        return await self._call(mount, original, arguments)

    async def _call(
        self,
        mount: _Mount,
        original: str,
        arguments: dict[str, Any],
        started: asyncio.Event | None = None,
        abandoned: asyncio.Event | None = None,
    ) -> types.CallToolResult:
        async with mount.lock:
            if started is not None:
                started.set()
            if (session := mount.session) is None or mount.dead.is_set():
                return self._unavailable(mount)
            mount.active_call = True
            try:
                reset_tool = mount.cfg.resetTool.strip()
                is_gui = mount.prefix == "gui"
                begin = is_gui and original == "__session_begin__"
                arguments = dict(arguments) if is_gui else arguments
                ident = arguments.pop("gui_session_id", None) if is_gui else None
                if is_gui and not begin and ident != mount.gui_session_id:
                    error = (
                        "GUI session owned by another task"
                        if mount.gui_session_id
                        else "GUI session expired; acquire a new handle"
                    )
                    return json_tool_result({"ok": False, "error": error}, is_error=True)
                if original != reset_tool and self._idle_due(mount):
                    result = await self._reset_locked(mount, session)
                    if result.is_error:
                        return result
                    if ident is not None:
                        return json_tool_result(
                            {"ok": False, "error": "GUI session expired; acquire a new handle"},
                            is_error=True,
                        )
                if abandoned is not None and abandoned.is_set():
                    return json_tool_result(
                        {"ok": False, "error": "request cancelled"}, is_error=True
                    )
                if begin:
                    if mount.gui_session_id or mount.dirty:
                        return json_tool_result(
                            {"ok": False, "error": "GUI session busy"}, is_error=True
                        )
                    mount.gui_session_id = secrets.token_urlsafe(24)
                    mount.revision = secrets.token_hex(16)
                    mount.last_used_at = time.monotonic()
                    mount.last_activity_at = time.time()
                    return json_tool_result({"ok": True, "gui_session_id": mount.gui_session_id})
                if reset_tool and original == reset_tool:
                    return await self._reset_locked(mount, session, arguments)
                # Mark dirty before dispatch: an interrupted call can still have side effects.
                mount.dirty = True
                mount.revision = secrets.token_hex(16)
                try:
                    if mount.prefix == "gui":
                        # Hard transport watchdog, longer than a legitimate tool/approval pause.
                        # The client may time out sooner, but the lock stays held until this reply.
                        return await asyncio.wait_for(
                            session.call_tool(original, arguments), timeout=600.0
                        )
                    return await session.call_tool(original, arguments)
                finally:
                    mount.last_used_at = time.monotonic()
                    mount.last_activity_at = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                mount.last_error = f"{type(exc).__name__}: {exc}"
                mount.dead.set()
                if mount.ever_connected:
                    mount.status = STATUS_RESTARTING
                log.warning("mount %s call %s failed: %s", mount.prefix, original, mount.last_error)
                return self._unavailable(mount)
            finally:
                mount.active_call = False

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
        result = []
        for m in self._mounts.values():
            occupied = m.dirty or m.gui_session_id is not None
            idle_seconds = self._idle_seconds(m)
            available = m.status == STATUS_CONNECTED and not m.dead.is_set() and m.session
            state = (
                "unavailable"
                if not available
                else "busy"
                if m.active_call
                else "idle"
                if occupied
                else "released"
            )
            remaining = (
                max(0, round(idle_seconds - (time.monotonic() - m.last_used_at)))
                if state == "idle" and m.last_used_at is not None and idle_seconds > 0
                else None
            )
            result.append(
                {
                    "name": m.prefix,
                    "status": m.status,
                    "toolCount": m.tool_count,
                    "totalToolCount": len(m.all_tools),
                    "sessionState": state,
                    "taskOwned": m.gui_session_id is not None,
                    "sessionRevision": m.revision,
                    "lastActivityAt": m.last_activity_at,
                    "idleResetSeconds": idle_seconds,
                    "releaseInSeconds": remaining,
                    "releaseAt": (
                        m.last_activity_at + idle_seconds
                        if remaining is not None and m.last_activity_at is not None
                        else None
                    ),
                }
            )
        return result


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
