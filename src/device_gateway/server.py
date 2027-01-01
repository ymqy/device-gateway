"""Unified MCP Server, Global Safety Gate, Egress Scrubber, Tail Audit Reader, and ASGI App."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hmac
import inspect
import json
import os
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, get_type_hints
from urllib.parse import urlparse

import anyio
import mcp.types as types
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.middleware.bearer_auth import RequireAuthMiddleware
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.context import CallNext, Context, HandlerResult, ServerRequestContext
from mcp.server.lowlevel.server import Server as LowlevelServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.subscriptions import InMemorySubscriptionBus, ToolsListChanged
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, ValidationError
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute, request_response
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__, auth
from . import mounts as mounts_mod
from .console.routes import register_console_routes
from .core import (
    config as paths,
)
from .core import (
    json_tool_result,
    normalize_tool_annotations,
    sanitize_tool_parameters,
)
from .core.config import Config
from .core.db import GatewayDB
from .guard import paths as fs_guard
from .guard.shell import (
    ensure_rm_shim,
    redact_command_secrets,
    scrub_egress_text,
    trash_or_vault_available,
)
from .guard.snapshots import SnapshotStore
from .mounts import MountManager
from .nodes import NodeRegistry, NodeWorker, RemoteNodeManager, strictest_mode
from .orchestration import adapters, jobs, rules, workflows
from .tls import auto_renew_loop
from .tools import fs as fs_tools
from .tools import system as sys_tools
from .tunnel_health import TunnelHealthMonitor, disabled_snapshot, should_monitor_tunnel

_PINNED_NODE_CTX: ContextVar[str | None] = ContextVar("dg_pinned_node", default=None)
_TARGET_NODE_CTX: ContextVar[str | None] = ContextVar("dg_target_node", default=None)

_MAX_VALUE_CHARS = 120
AUDIT_RETENTION_DAYS = 30
_AUDIT_CHUNK_BYTES = 65536
_SHOT_MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
SHOT_RETENTION_SECONDS = 7 * 24 * 3600

_INSTRUCTIONS = (
    "DeviceGateway exposes this Mac as your Commander endpoint. device.info reports status, "
    "host rule files and installed skills; shell.exec runs commands with reversible guardrails "
    "(rm -> ~/.Trash, Red "
    "Zone & batch-limit protections, irreversible hard-delete blocked); fs.read/list/search have "
    "full-disk read-only visibility (credentials/keychains always off-limits; fs.read supports "
    "ocr=true on images); fs.write/edit capture automatic SHA-256 pre-write snapshots reversible "
    "via fs.undo. Call `rules.read(node=...)` BEFORE acting on a node to load that node's "
    "current host rules (per-node, read fresh); call `skill.list(node=..., name=...)` BEFORE "
    "specialized tasks (browser, virtual screens, "
    "iOS, Jev closed loops) to read the full SKILL.md read-only; use `job.start`/`job.wait`/"
    "`workflow.run` for async coding/agent work or Code Mode multi-file batch operations (`fs_*`/"
    "`mount_call` inside `workflow.run`). Tools named <prefix>.<tool> (e.g. gui.js, gui.js_reset) "
    "are pinned shortcuts for mounted MCP servers sharing one persistent backend — use "
    "`mount.tools` and `mount.call` to inspect and call ANY mounted tool beyond the pinned "
    "shortcuts. For GUI control (`gui.js` / `gui.js_reset` via LCU): the gateway auto-resets the "
    "shared CUA JS state after configurable idle time. Use gui.session_begin to acquire the device "
    "for a complete GUI task, pass its gui_session_id with every gui.js call, and pass the same "
    "handle to gui.js_reset immediately after completion or cancellation. A competing task must "
    "not reset or reuse the session. If the handle expired, acquire a fresh one and reinitialize. "
    "Legacy clients without a handle may use an unowned session only. In a fresh session, run a "
    "single bootstrap expression "
    '(`await cua.getState()` or `let app = await cua.getApp("...")`) to load the API '
    "documentation. If LCU reports that an app requires approval (`lcu apps allow <App>`), inform "
    "the user (requires Touch ID on the Mac) instead of retrying in a loop. For screenshot links "
    "viewable in chat, save images under ~/.config/device-gateway/shots/<name>.png and reference "
    "<same-origin>/shots/<name>.png."
)


def auth_enabled() -> bool:
    return os.environ.get("DG_AUTH", "").strip().lower() != "disable"


# --- JSONL Audit Writer, Middleware & Tail Block Reader ----------------------------


def local_now() -> datetime:
    return datetime.now().astimezone()


def project_audit_entries(
    entries: list[dict[str, Any]], *, is_local: bool
) -> list[dict[str, Any]]:
    """Return view-safe shallow copies; strip `cmd_local` for remote viewers."""
    projected: list[dict[str, Any]] = []
    for entry in entries:
        copy = dict(entry)
        if not is_local:
            copy.pop("cmd_local", None)
        projected.append(copy)
    return projected


def _get(obj: Any, *keys: str) -> Any:
    for key in keys:
        val = obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)
        if val is not None:
            return val
    return None


def summarize_args(tool: str, args: dict[str, Any], shell_full: bool) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for k, v in args.items():
        if k == "gui_session_id":
            summary[k] = "<redacted>"
        elif tool == "mount.call" and k == "arguments" and isinstance(v, dict):
            summary[k] = summarize_args(str(args.get("tool") or ""), v, shell_full)
        elif tool == "shell.exec" and k == "cmd":
            summary[k] = (
                redact_command_secrets(str(v), max_chars=2000)
                if shell_full
                else f"<{len(str(v).split())} words>"
            )
        elif tool == "gui.js" and k == "code":
            summary[k] = redact_command_secrets(str(v), max_chars=240)
        elif isinstance(v, str) and len(v) > _MAX_VALUE_CHARS:
            summary[k] = redact_command_secrets(v, max_chars=_MAX_VALUE_CHARS)
        else:
            summary[k] = v
    return summary


def _iter_text_blocks(result: Any) -> list[str]:
    content = _get(result, "content") or ()
    texts: list[str] = []
    for item in content:
        txt = _get(item, "text")
        if isinstance(txt, str) and txt.strip():
            texts.append(txt)
    return texts


def _extract_snapshot_id(result: Any) -> str | None:
    for text in _iter_text_blocks(result):
        if text.lstrip().startswith("{"):
            with contextlib.suppress(ValueError):
                obj = json.loads(text)
                if isinstance(obj, dict) and isinstance(obj.get("snapshot_id"), str):
                    return str(obj["snapshot_id"])
    return None


def inspect_tool_result(result: Any) -> tuple[bool, str | None, str | None]:
    """Return `(ok, error, rule)` from serialized wire dicts or CallToolResult objects."""
    is_err = bool(_get(result, "isError", "is_error"))
    texts = _iter_text_blocks(result)

    parsed: dict[str, Any] | None = None
    for text in texts:
        if text.lstrip().startswith("{"):
            with contextlib.suppress(ValueError):
                obj = json.loads(text)
                if isinstance(obj, dict):
                    parsed = obj
                    break

    if is_err or (parsed is not None and parsed.get("ok") is False):
        if parsed is not None:
            err = str(parsed["error"])[:200] if parsed.get("error") else None
            rule = parsed["rule"] if isinstance(parsed.get("rule"), str) else None
            return False, err, rule
        first_text = texts[0].strip()[:200] if texts else None
        return False, first_text, None
    return True, None, None


def _entry_local_day(entry: dict[str, Any], fallback_day: str) -> str:
    raw = entry.get("ts")
    if isinstance(raw, str) and raw:
        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(raw).astimezone().strftime("%Y-%m-%d")
    return fallback_day


def _tail_scan_jsonl(
    file: Path, target_day: str, stem: str, need: int
) -> tuple[list[dict[str, Any]], int]:
    """Scan a JSONL file from EOF in chunks: returns `(newest_first_up_to_need, total_count)`."""
    newest: list[dict[str, Any]] = []
    total = 0
    try:
        with file.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            carry = b""
            while pos > 0:
                step = min(_AUDIT_CHUNK_BYTES, pos)
                pos -= step
                fh.seek(pos)
                buf = fh.read(step) + carry
                if pos > 0:
                    nl_idx = buf.find(b"\n")
                    if nl_idx == -1:
                        carry = buf
                        continue
                    carry = buf[: nl_idx + 1]
                    lines_bytes = buf[nl_idx + 1 :].splitlines()
                else:
                    carry = b""
                    lines_bytes = buf.splitlines()

                for raw_line in reversed(lines_bytes):
                    s = raw_line.strip()
                    if not s:
                        continue
                    with contextlib.suppress(ValueError):
                        obj = json.loads(s.decode("utf-8", "replace"))
                        if isinstance(obj, dict) and _entry_local_day(obj, stem) == target_day:
                            total += 1
                            if len(newest) < need:
                                newest.append(obj)
    except OSError:
        return [], 0
    return newest, total


def read_audit_day(
    audit_dir: Path, day: str | None = None, limit: int = 500
) -> tuple[list[dict[str, Any]], int]:
    """Read recent JSONL audit records for one local calendar day (newest first) and total count."""
    target = day or local_now().strftime("%Y-%m-%d")
    try:
        dt = datetime.strptime(target, "%Y-%m-%d")
        stems = [
            (dt + timedelta(days=1)).strftime("%Y-%m-%d"),
            target,
            (dt - timedelta(days=1)).strftime("%Y-%m-%d"),
        ]
    except ValueError:
        stems = [target]

    collected: list[dict[str, Any]] = []
    total = 0
    for stem in stems:
        file = audit_dir / f"{stem}.jsonl"
        if not file.is_file():
            continue
        rem = max(0, limit - len(collected))
        part, cnt = _tail_scan_jsonl(file, target, stem, rem)
        collected.extend(part)
        total += cnt
    return collected[:limit], total


def read_audit_entries(
    audit_dir: Path, day: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    entries, _ = read_audit_day(audit_dir, day=day, limit=limit)
    return entries


class AuditWriter:
    def __init__(self, audit_dir: Path, retention_days: int = AUDIT_RETENTION_DAYS):
        self._dir = audit_dir
        self._retention_days = retention_days
        self._last_prune_day: str | None = None

    def record(self, entry: dict[str, Any]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        now = local_now()
        day = now.strftime("%Y-%m-%d")
        with (self._dir / f"{day}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        if self._last_prune_day != day:
            self._last_prune_day = day
            cutoff = (now - timedelta(days=self._retention_days)).strftime("%Y-%m-%d")
            with contextlib.suppress(OSError):
                for f in self._dir.glob("*.jsonl"):
                    if f.stem < cutoff and len(f.stem) == 10:
                        f.unlink(missing_ok=True)


class AuditMiddleware:
    def __init__(
        self,
        writer: AuditWriter,
        shell_full: bool = False,
        resolve_token_client_fn: Callable[[str], tuple[str, str]] | None = None,
    ):
        self._writer = writer
        self._shell_full = shell_full
        self._resolve_token_client_fn = resolve_token_client_fn

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)
        params = dict(ctx.params or {})
        tool = str(params.get("name") or "?")
        args = params.get("arguments") or {}
        entry: dict[str, Any] = {
            "ts": local_now().isoformat(timespec="milliseconds"),
            "tool": tool,
            "args": summarize_args(tool, args, self._shell_full) if isinstance(args, dict) else {},
        }
        tok = get_access_token()
        if tok is not None:
            real_cid, cname = "", ""
            if self._resolve_token_client_fn is not None and tok.token:
                real_cid, cname = await anyio.to_thread.run_sync(
                    self._resolve_token_client_fn, tok.token
                )
            if not real_cid and tok.client_id and tok.client_id != "owner":
                real_cid = tok.client_id
            if real_cid:
                entry["client_id"] = real_cid[:16]
            entry["actor"] = "agent"
            if cname:
                entry["client"] = cname
        if (
            tool == "shell.exec"
            and not self._shell_full
            and isinstance(args, dict)
            and isinstance(args.get("cmd"), str)
            and args["cmd"].strip()
        ):
            entry["cmd_local"] = redact_command_secrets(args["cmd"])
        elif (
            tool == "job.start"
            and not self._shell_full
            and isinstance(args, dict)
            and args.get("agent") == "shell"
            and isinstance(args.get("prompt"), str)
            and args["prompt"].strip()
        ):
            entry["cmd_local"] = redact_command_secrets(args["prompt"])
        start = time.perf_counter()
        target_tok = _TARGET_NODE_CTX.set(_PINNED_NODE_CTX.get())
        try:
            result = await call_next(ctx)
        except Exception as exc:
            entry["ok"] = False
            entry["error"] = str(exc)[:200]
            raise
        else:
            ok, err, rule = inspect_tool_result(result)
            entry["ok"] = ok
            if err:
                entry["error"] = err
            if rule:
                entry["rule"] = rule
            if sid := _extract_snapshot_id(result):
                entry["snapshot_id"] = sid
            return result
        finally:
            if target_node := _TARGET_NODE_CTX.get():
                entry["node"] = target_node
            _TARGET_NODE_CTX.reset(target_tok)
            entry["duration_ms"] = round((time.perf_counter() - start) * 1000, 1)
            await anyio.to_thread.run_sync(self._writer.record, entry)


# --- GatewayMCPServer (Safety Mode Gate + Egress Scrubber + Mount Routing) ---------


def _bind(fn: Callable[..., Any], *bound_args: Any) -> Callable[..., Any]:
    """Bind leading positional args while preserving signature, hints, and async nature."""
    p = functools.partial(fn, *bound_args)
    hints = get_type_hints(fn)
    sig = inspect.signature(p)

    if inspect.iscoroutinefunction(fn):

        async def bound(*args: Any, **kwargs: Any) -> Any:
            return await p(*args, **kwargs)
    else:

        def bound(*args: Any, **kwargs: Any) -> Any:
            return p(*args, **kwargs)

    bound.__name__ = fn.__name__
    bound.__doc__ = fn.__doc__
    bound.__signature__ = sig  # type: ignore[attr-defined]
    bound.__annotations__ = {k: hints[k] for k in (*sig.parameters, "return") if k in hints}
    return bound


def _scrub_json_value(val: Any) -> tuple[Any, bool]:
    if isinstance(val, str):
        clean = scrub_egress_text(val)
        return clean, clean != val
    if isinstance(val, list):
        changed = False
        out_list: list[Any] = []
        for item in val:
            c_item, c_flag = _scrub_json_value(item)
            changed = changed or c_flag
            out_list.append(c_item)
        return (out_list if changed else val), changed
    if isinstance(val, dict):
        changed = False
        out_dict: dict[str, Any] = {}
        for k, v in val.items():
            c_v, c_flag = _scrub_json_value(v)
            changed = changed or c_flag
            out_dict[k] = c_v
        return (out_dict if changed else val), changed
    return val, False


def _scrub_text_payload(raw: str) -> str:
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        with contextlib.suppress(ValueError):
            parsed = json.loads(raw)
            clean_obj, obj_changed = _scrub_json_value(parsed)
            if not obj_changed:
                return raw
            return json.dumps(clean_obj, ensure_ascii=False)
    return scrub_egress_text(raw)


def _scrub_call_result(
    res: types.CallToolResult | types.InputRequiredResult,
) -> types.CallToolResult | types.InputRequiredResult:
    """Scrub leaked tokens/private keys from every outbound TextContent & structured payload."""
    if not isinstance(res, types.CallToolResult):
        return res
    updates: dict[str, Any] = {}
    if res.content:
        changed = False
        new_blocks: list[Any] = []
        for block in res.content:
            if isinstance(block, types.TextContent) and block.text:
                clean = _scrub_text_payload(block.text)
                if clean != block.text:
                    changed = True
                    new_blocks.append(block.model_copy(update={"text": clean}))
                    continue
            new_blocks.append(block)
        if changed:
            updates["content"] = new_blocks
    if res.structured_content is not None:
        clean_sc, sc_changed = _scrub_json_value(res.structured_content)
        if sc_changed:
            updates["structured_content"] = clean_sc
    return res.model_copy(update=updates) if updates else res


class _OwnerTokenVerifier(TokenVerifier):
    """Bind all Owner-approved DCR tokens to one session principal on single-owner gateway."""

    def __init__(self, inner: TokenVerifier):
        self._inner = inner

    async def verify_token(self, token: str) -> AccessToken | None:
        info = await self._inner.verify_token(token)
        return info.model_copy(update={"client_id": "owner"}) if info is not None else None


def _inject_node_param(tool: types.Tool, permitted_nodes: list[str]) -> types.Tool:
    schema = dict(tool.input_schema) if isinstance(tool.input_schema, dict) else {"type": "object"}
    props = dict(schema.get("properties") or {})
    if "node" not in props:
        props = {
            "node": {
                "type": "string",
                "default": "",
                "description": (
                    f"Target node name ({', '.join(permitted_nodes)}). "
                    "Optional when token is scoped to a single node."
                ),
            },
            **props,
        }
    schema["properties"] = props
    return tool.model_copy(update={"input_schema": schema})


def _attach_virtual_rules_info(
    res: types.CallToolResult | types.InputRequiredResult,
    *,
    rules_meta: list[dict[str, Any]],
) -> types.CallToolResult | types.InputRequiredResult:
    """Attach Hub-served rule metadata to a virtual remoteNode `device.info` payload."""
    if not isinstance(res, types.CallToolResult) or not res.content:
        return res
    first = res.content[0]
    if not isinstance(first, types.TextContent) or not first.text.lstrip().startswith("{"):
        return res
    with contextlib.suppress(ValueError):
        obj = json.loads(first.text)
        if isinstance(obj, dict) and obj.get("ok") is True:
            obj["rules"] = rules_meta
            new_first = first.model_copy(update={"text": json.dumps(obj, ensure_ascii=False)})
            return res.model_copy(update={"content": [new_first, *res.content[1:]]})
    return res


def _enrich_fleet_device_info(
    res: types.CallToolResult | types.InputRequiredResult,
    *,
    target_node: str,
    fleet_summary: list[dict[str, Any]],
) -> types.CallToolResult | types.InputRequiredResult:
    if not isinstance(res, types.CallToolResult) or not res.content:
        return res
    first = res.content[0]
    if not isinstance(first, types.TextContent) or not first.text.lstrip().startswith("{"):
        return res
    with contextlib.suppress(ValueError):
        obj = json.loads(first.text)
        if isinstance(obj, dict) and obj.get("ok") is True:
            obj["node"] = target_node
            obj["fleetNodes"] = fleet_summary
            new_first = first.model_copy(update={"text": json.dumps(obj, ensure_ascii=False)})
            return res.model_copy(update={"content": [new_first, *res.content[1:]]})
    return res


class _GatewayLowlevelServer(LowlevelServer[Any]):
    """Low-level MCP server whose advertised `serverInfo.name` adapts per request context."""

    _base_name: str
    _name_resolver: Callable[[], str] | None = None

    @property
    def name(self) -> str:  # type: ignore[override]
        resolver = self._name_resolver
        if resolver is not None:
            return resolver()
        return self._base_name

    @name.setter
    def name(self, value: str) -> None:
        self._base_name = value

    @property
    def server_info_stamp(self) -> dict[str, Any]:
        return self.server_info.model_dump(by_alias=True, mode="json", exclude_none=True)


class GatewayMCPServer(MCPServer[None]):
    """Official MCPServer extended with safety-mode gate, egress scrubbing, and fleet routing."""

    def __init__(
        self,
        *,
        mounts: MountManager,
        db: GatewayDB | None = None,
        nodes: NodeRegistry | None = None,
        hub_self_name: str = "device-gateway",
        auth_active: bool = False,
        **kwargs: Any,
    ):
        self._mounts = mounts
        self._db = db
        self._nodes = nodes
        self._hub_self_name = hub_self_name
        self._auth_active = auth_active
        self._bus = InMemorySubscriptionBus()
        self._native_names: set[str] = set()
        self._read_only_names: set[str] = set()
        self._error_hints: dict[str, str] = {}
        super().__init__(subscriptions=self._bus, **kwargs)
        base_name = str(self._lowlevel_server.__dict__.pop("name", self._lowlevel_server.name))
        self._base_server_name = base_name
        self._lowlevel_server.__dict__.pop("_server_info_stamp_source", None)
        self._lowlevel_server.__class__ = _GatewayLowlevelServer
        self._lowlevel_server._base_name = base_name  # type: ignore[attr-defined]
        self._lowlevel_server._name_resolver = self.effective_server_name  # type: ignore[attr-defined]
        if self._token_verifier is not None:
            self._token_verifier = _OwnerTokenVerifier(self._token_verifier)

    def register_tool(
        self,
        fn: Callable[..., Any],
        *bound_args: Any,
        name: str,
        title: str,
        description: str,
        annotations: ToolAnnotations,
        error_hint: str = "",
    ) -> None:
        target = _bind(fn, *bound_args) if bound_args else fn
        norm_ann = normalize_tool_annotations(annotations)
        self.add_tool(
            target,
            name=name,
            title=title,
            description=description,
            annotations=norm_ann,
            structured_output=False,
        )
        if reg := self._tool_manager.get_tool(name):
            reg.parameters = sanitize_tool_parameters(reg.parameters)
        self._native_names.add(name)
        if norm_ann.read_only_hint is True:
            self._read_only_names.add(name)
        if error_hint:
            self._error_hints[name] = error_hint

    async def notify_tools_changed(self) -> None:
        await self._bus.publish(ToolsListChanged())

    def _has_fleet(self) -> bool:
        return bool(
            self._db is not None and self._nodes is not None and self._db.has_hub_nodes()
        )

    def effective_server_name(self) -> str:
        """Return context-aware `serverInfo.name` for MCP handshake and metadata stamps."""
        pinned = _PINNED_NODE_CTX.get()
        if pinned:
            return pinned
        if not self._has_fleet():
            return self._base_server_name
        grants = self._token_grants()
        permitted = self._permitted_nodes(grants)
        if len(permitted) == 1:
            return permitted[0]
        return "device-gateway"

    def _token_grants(self) -> dict[str, str] | None:
        if not self._auth_active:
            return None
        tok = get_access_token()
        if tok is None:
            return {}
        parsed = auth.parse_token_node_grants(tok.scopes)
        if parsed is not None:
            return parsed
        return {self._hub_self_name: "normal"}

    def _permitted_nodes(self, grants: dict[str, str] | None) -> list[str]:
        all_names = [self._hub_self_name]
        if self._db is not None:
            for item in self._db.list_hub_nodes():
                n = str(item["name"])
                if n not in all_names:
                    all_names.append(n)
        if grants is None:
            return all_names
        return [n for n in all_names if n in grants]

    def _permitted_fleet_summary(
        self, permitted: list[str], grants: dict[str, str] | None
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        fleet_by_name = {
            n["name"]: n
            for n in (self._nodes.fleet_snapshot() if self._nodes is not None else [])
        }
        hub_safety = self._db.get_safety_mode() if self._db is not None else "normal"
        hub_self_eff = (
            str(self._db.get_hub_self_policy()["effective_mode"])
            if self._db is not None
            else "normal"
        )
        for n in permitted:
            tok_mode = grants[n] if grants is not None else "normal"
            if n == self._hub_self_name:
                out.append(
                    {
                        "name": n,
                        "role": "hub",
                        "online": True,
                        "tokenGrant": tok_mode,
                        "hubMode": hub_self_eff,
                        "effectiveMode": strictest_mode(hub_safety, hub_self_eff, tok_mode),
                    }
                )
            elif remote := fleet_by_name.get(n):
                out.append(
                    {
                        "name": n,
                        "role": "node",
                        "online": bool(remote["online"]),
                        "tokenGrant": tok_mode,
                        "hubMode": remote["effective_mode"],
                        "nodeMaxMode": remote["max_mode"],
                        "effectiveMode": strictest_mode(
                            hub_safety, tok_mode, str(remote["effective_ceiling"])
                        ),
                    }
                )
        return out

    async def local_list_tools(self) -> list[types.Tool]:
        return [*(await super().list_tools()), *self._mounts.list_tools()]

    async def list_tools(self) -> list[types.Tool]:
        pinned = _PINNED_NODE_CTX.get()
        grants = self._token_grants()
        if pinned is not None:
            if grants is not None and pinned not in grants:
                return []
            if pinned == self._hub_self_name:
                return await self.local_list_tools()
            if self._nodes is not None:
                live = self._nodes.get_live_tools(pinned)
                if live is not None:
                    if self._nodes.is_virtual_node(pinned):
                        # Virtual remoteNodes serve rules.* from the Hub itself.
                        seen = {t.name for t in live}
                        extra = [
                            t_item
                            for t_item in await super().list_tools()
                            if t_item.name.startswith("rules.") and t_item.name not in seen
                        ]
                        return [*live, *extra]
                    return live
                if self._db is not None and self._db.get_hub_node(pinned) is not None:
                    return list(await super().list_tools())
            return []

        if not self._has_fleet():
            return await self.local_list_tools()

        permitted = self._permitted_nodes(grants)
        if not permitted:
            return []
        merged: dict[str, types.Tool] = {}
        if self._hub_self_name in permitted:
            for t_item in await self.local_list_tools():
                merged[t_item.name] = t_item
        if self._nodes is not None:
            base_native = list(await super().list_tools())
            for n in permitted:
                if n == self._hub_self_name:
                    continue
                remote_tools = self._nodes.get_live_tools(n) or base_native
                for t_item in remote_tools:
                    merged.setdefault(t_item.name, t_item)
        return [_inject_node_param(t_item, permitted) for t_item in merged.values()]

    def _is_call_read_only(self, name: str, arguments: dict[str, Any]) -> bool:
        if name == "mount.call":
            target_tool = str(arguments.get("tool") or "")
            return bool(target_tool and self._mounts.is_tool_read_only(target_tool))
        if name in self._read_only_names:
            return True
        if self._mounts.owns_tool(name):
            return self._mounts.is_tool_read_only(name)
        return False

    async def local_call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[None, Any] | None = None,
    ) -> types.CallToolResult | types.InputRequiredResult:
        if self._db is not None:
            safety = self._db.get_safety_mode()
            if safety == "paused":
                return json_tool_result(
                    {
                        "ok": False,
                        "error": "gateway is paused by owner",
                        "rule": "safety_mode:paused",
                        "hint": "Resume via `dg mode normal` or the Web Console.",
                    }
                )
            if safety == "read_only" and not self._is_call_read_only(name, arguments):
                return json_tool_result(
                    {
                        "ok": False,
                        "error": f"tool {name!r} blocked: gateway is in global read_only mode",
                        "rule": "safety_mode:read_only",
                        "hint": "Only read-only tools are allowed while safety_mode=read_only.",
                    }
                )

        if self._mounts.owns_tool(name):
            return _scrub_call_result(await self._mounts.call_tool(name, arguments))
        if name not in self._native_names:
            return json_tool_result({"ok": False, "error": f"unknown tool: {name}"}, is_error=True)
        try:
            res = await super().call_tool(name, arguments, context)
            return _scrub_call_result(res)
        except ToolError as exc:
            cause = exc.__cause__
            if cause is not None and not isinstance(cause, ValidationError):
                err = f"{type(cause).__name__}: {cause}"
            else:
                err = str(exc)
            payload: dict[str, Any] = {"ok": False, "error": scrub_egress_text(err)}
            if hint := self._error_hints.get(name):
                payload["hint"] = hint
            return json_tool_result(payload)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[None, Any] | None = None,
    ) -> types.CallToolResult | types.InputRequiredResult:
        pinned = _PINNED_NODE_CTX.get()
        if pinned is None and not self._has_fleet():
            _TARGET_NODE_CTX.set(self._hub_self_name)
            return await self.local_call_tool(name, arguments, context)

        grants = self._token_grants()
        permitted = self._permitted_nodes(grants)
        args_clean = dict(arguments)

        if pinned is not None:
            target = pinned
            args_clean.pop("node", None)
        else:
            req_node = str(args_clean.pop("node", "") or "").strip()
            if req_node:
                target = req_node
            elif len(permitted) == 1:
                target = permitted[0]
            elif not permitted:
                return json_tool_result(
                    {
                        "ok": False,
                        "error": "token has no authorized devices",
                        "rule": "oauth_scope:node_denied",
                    }
                )
            elif name == "device.info":
                target = (
                    self._hub_self_name
                    if self._hub_self_name in permitted
                    else permitted[0]
                )
            else:
                return json_tool_result(
                    {
                        "ok": False,
                        "error": (
                            "multiple nodes are authorized for this token; "
                            "specify `node` explicitly"
                        ),
                        "rule": "hub_node:ambiguous_target",
                        "permitted_nodes": permitted,
                        "hint": f"Pass node={permitted[0]!r} (authorized: {permitted}).",
                    }
                )

        _TARGET_NODE_CTX.set(target)
        if grants is not None and target not in grants:
            return json_tool_result(
                {
                    "ok": False,
                    "error": f"token is not authorized for node {target!r}",
                    "rule": "oauth_scope:node_denied",
                    "hint": (
                        "Re-authorize on /approve and grant access to this device, "
                        f"or connect via /<pathSecret>/nodes/{target}/mcp."
                    ),
                }
            )

        token_mode = grants[target] if grants is not None else "normal"
        hub_global = self._db.get_safety_mode() if self._db is not None else "normal"
        if hub_global == "paused":
            return json_tool_result(
                {
                    "ok": False,
                    "error": "gateway is paused by owner",
                    "rule": "safety_mode:paused",
                    "hint": "Resume via `dg mode normal` or the Web Console.",
                }
            )

        if target == self._hub_self_name:
            hub_self_eff = (
                str(self._db.get_hub_self_policy()["effective_mode"])
                if self._db is not None
                else "normal"
            )
            if hub_self_eff == "locked":
                return json_tool_result(
                    {
                        "ok": False,
                        "error": f"node {target!r} is locked on Hub",
                        "rule": "hub_node:locked",
                        "hint": (
                            f"Temporarily unlock via `dg node unlock {target} --ttl 900` "
                            "or from the Web Console."
                        ),
                    }
                )
            is_ro = self._is_call_read_only(name, args_clean)
            if token_mode == "read_only" and not is_ro:
                return json_tool_result(
                    {
                        "ok": False,
                        "error": (
                            f"tool {name!r} blocked: OAuth token has read_only grant on {target!r}"
                        ),
                        "rule": "oauth_scope:read_only",
                        "hint": "Re-authorize with normal (read-write) access if intended.",
                    }
                )
            if hub_self_eff == "read_only" and not is_ro:
                return json_tool_result(
                    {
                        "ok": False,
                        "error": f"tool {name!r} blocked: node {target!r} is read_only on Hub",
                        "rule": "hub_node:read_only",
                        "hint": (
                            f"Run `dg node unlock {target} --ttl 900` or "
                            f"`dg node mode {target} normal` on Hub."
                        ),
                    }
                )
            res = await self.local_call_tool(name, args_clean, context)
            if pinned is None and name == "device.info":
                res = _enrich_fleet_device_info(
                    res,
                    target_node=target,
                    fleet_summary=self._permitted_fleet_summary(permitted, grants),
                )
            return res

        hub_node = self._db.get_hub_node(target) if self._db is not None else None
        if hub_node is None or self._nodes is None:
            return json_tool_result(
                {
                    "ok": False,
                    "error": f"unknown node {target!r}",
                    "rule": "hub_node:unknown",
                }
            )
        hub_eff = str(hub_node["effective_mode"])
        if hub_eff == "locked":
            return json_tool_result(
                {
                    "ok": False,
                    "error": f"node {target!r} is locked on Hub",
                    "rule": "hub_node:locked",
                    "hint": (
                        f"Temporarily unlock via `dg node unlock {target} --ttl 900` "
                        "or from the Web Console."
                    ),
                }
            )

        if name in ("rules.list", "rules.read") and self._nodes.is_virtual_node(target):
            sources = self._nodes.get_virtual_rule_sources(target) or ([], "")
            raw_paths, upstream_instructions = sources
            if name == "rules.list":
                return json_tool_result(
                    rules.list_rules_for(
                        raw_paths,
                        device=target,
                        instructions=upstream_instructions,
                    )
                )
            return json_tool_result(
                rules.read_rules_for(
                    raw_paths,
                    device=target,
                    instructions=upstream_instructions,
                    file=str(args_clean.get("file") or ""),
                    offset=args_clean.get("offset", 0),
                    limit=args_clean.get("limit", 0),
                    missing_hint=(
                        f"Remote node {target!r} has no readable host rules. On the Hub, set "
                        f"`remoteNodes.{target}.rulesFiles` to Hub-local readable rule files "
                        "and restart, or have the remote MCP server send initialize "
                        "instructions."
                    ),
                )
            )

        is_ro_remote = (
            self._nodes.is_remote_tool_read_only(target, name, args_clean)
            if self._nodes.is_online(target)
            else (name in self._read_only_names)
        )
        if not is_ro_remote:
            if hub_global == "read_only":
                return json_tool_result(
                    {
                        "ok": False,
                        "error": f"tool {name!r} blocked: Hub is in global read_only mode",
                        "rule": "safety_mode:read_only",
                    }
                )
            if token_mode == "read_only":
                return json_tool_result(
                    {
                        "ok": False,
                        "error": (
                            f"tool {name!r} blocked: OAuth token has read_only grant on {target!r}"
                        ),
                        "rule": "oauth_scope:read_only",
                    }
                )
            if hub_eff == "read_only":
                return json_tool_result(
                    {
                        "ok": False,
                        "error": f"tool {name!r} blocked: node {target!r} is read_only on Hub",
                        "rule": "hub_node:read_only",
                        "hint": (
                            f"Run `dg node unlock {target} --ttl 900` or "
                            f"`dg node mode {target} normal` on Hub."
                        ),
                    }
                )

        eff_for_worker = strictest_mode(hub_eff, token_mode, hub_global)
        raw_res = await self._nodes.call_tool(
            target, name, args_clean, hub_effective_mode=eff_for_worker
        )
        res = _scrub_call_result(raw_res)
        if pinned is None and name == "device.info":
            res = _enrich_fleet_device_info(
                res,
                target_node=target,
                fleet_summary=self._permitted_fleet_summary(permitted, grants),
            )
        if name == "device.info" and self._nodes.is_virtual_node(target):
            sources = self._nodes.get_virtual_rule_sources(target) or ([], "")
            meta = rules.list_rules_for(
                sources[0], device=target, instructions=sources[1]
            )["rules"]
            res = _attach_virtual_rules_info(res, rules_meta=meta)
        return res


# --- HTTP Routes & ASGI Application Assembly ---------------------------------------


def _sweep_shots(root: Path) -> None:
    with contextlib.suppress(OSError):
        cutoff = time.time() - SHOT_RETENTION_SECONDS
        for f in root.iterdir():
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)


def _replace_revoke_route(app: Starlette, provider: auth.OAuthProvider) -> None:
    """Replace the SDK /revoke route so public DCR clients without client_secret can revoke."""

    async def revoke(request: Request) -> Response:
        form = await request.form()
        cid, tok_str = form.get("client_id"), form.get("token")
        if not isinstance(cid, str) or not isinstance(tok_str, str) or not tok_str:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        client = await provider.get_client(cid)
        if client is None:
            return JSONResponse({"error": "unauthorized_client"}, status_code=401)
        if client.client_secret:
            sec = form.get("client_secret")
            if not isinstance(sec, str) or not hmac.compare_digest(sec, client.client_secret):
                return JSONResponse({"error": "unauthorized_client"}, status_code=401)
        await provider.revoke_client_token(cid, tok_str)
        return Response(
            status_code=200, headers={"Cache-Control": "no-store", "Pragma": "no-cache"}
        )

    cors = CORSMiddleware(
        request_response(revoke), allow_origins="*", allow_methods=["POST", "OPTIONS"]
    )
    for i, r in enumerate(app.routes):
        if isinstance(r, Route) and r.path == "/revoke":
            app.routes[i] = Route("/revoke", endpoint=cors, methods=["POST", "OPTIONS"])
            break


class _PinnedNodeMCPApp:
    """ASGI endpoint mounting `/<pathSecret>/nodes/{node_name}/mcp` onto the shared MCP server."""

    def __init__(
        self,
        *,
        server: GatewayMCPServer,
        db: GatewayDB,
        hub_self_name: str,
        base_url: str,
        path_secret: str,
        auth_active: bool,
    ):
        self._server = server
        self._db = db
        self._hub_self_name = hub_self_name
        self._base_url = base_url.rstrip("/")
        self._secret = path_secret
        self._auth_active = auth_active

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        node_name = str((scope.get("path_params") or {}).get("node_name") or "").strip()
        known = node_name == self._hub_self_name or (
            bool(node_name)
            and await anyio.to_thread.run_sync(self._db.get_hub_node, node_name) is not None
        )
        if not known:
            resp = JSONResponse(
                {"ok": False, "error": f"unknown node: {node_name}"}, status_code=404
            )
            await resp(scope, receive, send)
            return

        async def _pinned_app(s: Scope, r: Receive, sn: Send) -> None:
            tok = _PINNED_NODE_CTX.set(node_name)
            try:
                await self._server.session_manager.handle_request(s, r, sn)
            finally:
                _PINNED_NODE_CTX.reset(tok)

        if self._auth_active:
            res_url = AnyHttpUrl(f"{self._base_url}/{self._secret}/nodes/{node_name}/mcp")
            meta_url = build_resource_metadata_url(res_url)
            guarded = RequireAuthMiddleware(_pinned_app, [], meta_url)
            await guarded(scope, receive, send)
            return

        await _pinned_app(scope, receive, send)


def build_asgi_app(cfg: Config) -> ASGIApp:
    """Build the Streamable HTTP MCP ASGI application (Hub + Single-Node + Joined Worker)."""
    paths.ensure_dirs()
    if cfg.policy.rewriteRmToTrash and trash_or_vault_available():
        ensure_rm_shim()
    db = GatewayDB(paths.gateway_db())
    snapshots = SnapshotStore(db, retention_days=cfg.policy.snapshotRetentionDays)
    base, mcp_path = cfg.resolved_public_base_url(), f"/{cfg.pathSecret}/mcp"
    hub_self_name = cfg.resolved_node_name()
    if cfg.hub is None:
        db.seed_fleet_rules_from_local_if_empty(hub_self_name)
        fs_guard.sync_hub_local_path_rules(db, hub_self_name)

    provider = (
        auth.OAuthProvider(
            db,
            public_base_url=base,
            path_secret=cfg.pathSecret,
            console_url=cfg.console.url,
        )
        if auth_enabled()
        else None
    )
    auth_settings = (
        AuthSettings(
            issuer_url=AnyHttpUrl(base),
            resource_server_url=AnyHttpUrl(f"{base}{mcp_path}"),
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
            validate_token_resource=False,
        )
        if provider
        else None
    )

    mounts = MountManager(cfg)
    node_registry = NodeRegistry(db)
    remote_nodes = RemoteNodeManager(cfg, node_registry)
    audit_writer = AuditWriter(paths.audit_dir())
    tunnel_monitor = (
        TunnelHealthMonitor(cfg, on_event=audit_writer.record)
        if should_monitor_tunnel(cfg)
        else None
    )
    node_worker: NodeWorker | None = None
    tls_stop = asyncio.Event()
    tls_task: asyncio.Task[None] | None = None

    @asynccontextmanager
    async def lifespan(_srv: MCPServer[None]) -> AsyncIterator[None]:
        nonlocal tls_task
        job_manager.start_worker()
        await mounts.start()
        await remote_nodes.start()
        if node_worker is not None:
            node_worker.start()
        if tunnel_monitor is not None:
            tunnel_monitor.start()
        if cfg.console.tlsPort > 0 and cfg.console.cloudflareTokenFile and cfg.console.url:
            tls_host = (urlparse(cfg.console.url).hostname or "").strip()
            if tls_host:
                tls_stop.clear()
                tls_task = asyncio.create_task(
                    auto_renew_loop(
                        domain=tls_host,
                        cloudflare_token_file=cfg.console.cloudflareTokenFile,
                        cert_path=cfg.resolved_tls_cert_path(),
                        key_path=cfg.resolved_tls_key_path(),
                        email=cfg.console.acmeEmail,
                        stop_event=tls_stop,
                    ),
                    name="dg-tls-renew",
                )
        try:
            yield
        finally:
            tls_stop.set()
            if tls_task is not None:
                tls_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await tls_task
                tls_task = None
            if tunnel_monitor is not None:
                await tunnel_monitor.stop()
            if node_worker is not None:
                await node_worker.stop()
            await workflow_manager.close()
            await remote_nodes.stop()
            await mounts.stop()
            job_manager.close()
            db.close()

    server = GatewayMCPServer(
        mounts=mounts,
        db=db,
        nodes=node_registry,
        hub_self_name=hub_self_name,
        auth_active=(provider is not None),
        name=cfg.resolved_device_name(),
        version=__version__,
        instructions=adapters.build_gateway_instructions(cfg, _INSTRUCTIONS),
        auth=auth_settings,
        auth_server_provider=provider,
        middleware=[
            AuditMiddleware(
                audit_writer,
                shell_full=cfg.logging.shellCommands,
                resolve_token_client_fn=db.resolve_oauth_client_for_token,
            )
        ],
        lifespan=lifespan,
    )
    node_registry.attach(server.notify_tools_changed)

    async def _on_local_mounts_changed() -> None:
        await server.notify_tools_changed()
        if node_worker is not None:
            node_worker.notify_state_changed()

    mounts.attach(_on_local_mounts_changed)

    sys_tools.register(server, cfg, mounts, db)
    fs_tools.register(server, cfg, snapshots=snapshots)
    mounts_mod.register(server, mounts)
    job_manager = jobs.register(server, cfg, db=db)
    adapters.register_skills(server, cfg, job_manager)
    rules.register_rules(server, cfg)
    workflow_manager = workflows.register(
        server, cfg, db, job_manager, mounts=mounts, snapshots=snapshots
    )

    if cfg.hub is not None:
        node_worker = NodeWorker(
            hub_cfg=cfg.hub,
            db=db,
            list_tools_fn=server.local_list_tools,
            call_tool_fn=server.local_call_tool,
            is_read_only_fn=server._is_call_read_only,
            device_info_fn=lambda: sys_tools.collect_device_info(cfg, mounts, db),
            summarize_args_fn=lambda t, a: summarize_args(t, a, cfg.logging.shellCommands),
            record_audit_fn=audit_writer.record,
            shell_logged=cfg.logging.shellCommands,
            cfg=cfg,
            mounts=mounts,
            job_manager=job_manager,
            workflow_manager=workflow_manager,
            snapshots=snapshots,
        )

    started_at = time.monotonic()
    last_sweep = -60.0

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(_req: Request) -> JSONResponse:
        return JSONResponse(
            {"ok": True, "deviceName": cfg.resolved_device_name(), "version": __version__}
        )

    @server.custom_route(f"/{cfg.pathSecret}/status", methods=["GET"])
    async def local_status(request: Request) -> JSONResponse:
        if not auth.is_local_request(request):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        payload = await anyio.to_thread.run_sync(sys_tools.collect_device_info, cfg, mounts, db)
        payload["gatewayUptimeSeconds"] = max(0, int(time.monotonic() - started_at))
        payload["jobs"] = await anyio.to_thread.run_sync(job_manager.summary_counts)
        payload["workflows"] = await anyio.to_thread.run_sync(workflow_manager.summary_counts)
        payload["tunnelHealth"] = (
            tunnel_monitor.snapshot() if tunnel_monitor is not None else disabled_snapshot()
        )
        if node_worker is not None:
            payload["hubLink"] = node_worker.status_dict()
        if await anyio.to_thread.run_sync(db.has_hub_nodes):
            payload["hubNodes"] = await anyio.to_thread.run_sync(node_registry.fleet_snapshot)
        return JSONResponse(payload)

    @server.custom_route(f"/{cfg.pathSecret}/nodes/enroll", methods=["POST"])
    async def enroll_node(request: Request) -> JSONResponse:
        return await node_registry.handle_enroll(request)

    async def _serve_local_shot(name: str) -> Response:
        nonlocal last_sweep
        suffix = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
        if (
            not name
            or len(name) > 128
            or suffix not in _SHOT_MEDIA
            or "/" in name
            or name.startswith(".")
        ):
            return Response("invalid shot name", status_code=400)
        root = paths.shots_dir()
        candidate = (root / name).resolve()
        if not candidate.is_relative_to(root.resolve()) or not candidate.is_file():
            return Response("not found", status_code=404)
        now = time.monotonic()
        if now - last_sweep >= 60.0:
            last_sweep = now
            await anyio.to_thread.run_sync(_sweep_shots, root)
        return FileResponse(
            candidate, media_type=_SHOT_MEDIA[suffix], headers={"Cache-Control": "no-store"}
        )

    @server.custom_route(f"/{cfg.pathSecret}/shots/{{name}}", methods=["GET"])
    async def shot(request: Request) -> Response:
        return await _serve_local_shot(str(request.path_params["name"]))

    @server.custom_route(f"/{cfg.pathSecret}/nodes/{{node_name}}/shots/{{name}}", methods=["GET"])
    async def node_shot(request: Request) -> Response:
        target_node = str(request.path_params.get("node_name") or "").strip()
        filename = str(request.path_params.get("name") or "")
        if target_node == hub_self_name:
            return await _serve_local_shot(filename)
        return await node_registry.fetch_shot(target_node, filename)

    def _list_approvable_fleet_devices() -> list[dict[str, Any]]:
        if not db.has_hub_nodes():
            return []
        hub_eff = strictest_mode(
            db.get_safety_mode(), str(db.get_hub_self_policy()["effective_mode"])
        )
        hub_entry = {
            "name": hub_self_name,
            "role": "hub",
            "online": True,
            "effective_mode": hub_eff,
        }
        remotes = [
            {
                "name": n["name"],
                "role": "node",
                "online": bool(n["online"]),
                "effective_mode": n["effective_mode"],
            }
            for n in node_registry.fleet_snapshot()
        ]
        return [hub_entry, *remotes]

    is_console_session_fn = register_console_routes(
        server=server,
        cfg=cfg,
        db=db,
        provider=provider,
        mounts=mounts,
        job_manager=job_manager,
        workflow_manager=workflow_manager,
        snapshots=snapshots,
        read_audit_fn=read_audit_day,
        project_audit_fn=project_audit_entries,
        record_audit_fn=audit_writer.record,
        list_tools_fn=server.local_list_tools,
        node_registry=node_registry,
        node_worker=node_worker,
        tunnel_monitor=tunnel_monitor,
    )

    if provider is not None:
        auth.register_approval_route(
            server,
            provider,
            cfg.pathSecret,
            list_fleet_devices_fn=_list_approvable_fleet_devices,
            tailnet_only=cfg.console.tailnetOnly,
            console_url=cfg.console.url,
            tls_port=cfg.console.tlsPort,
            is_owner_session_fn=is_console_session_fn,
        )

    app = server.streamable_http_app(
        streamable_http_path=mcp_path,
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.routes.insert(
        0,
        WebSocketRoute(f"/{cfg.pathSecret}/nodes/ws", endpoint=node_registry.handle_websocket),
    )
    pinned_mcp = _PinnedNodeMCPApp(
        server=server,
        db=db,
        hub_self_name=hub_self_name,
        base_url=base,
        path_secret=cfg.pathSecret,
        auth_active=(provider is not None),
    )
    app.routes.insert(
        1,
        Route(f"/{cfg.pathSecret}/nodes/{{node_name}}/mcp", endpoint=pinned_mcp),
    )
    if provider is not None:
        issuer_str = str(AnyHttpUrl(base))

        async def _node_protected_resource(request: Request) -> Response:
            node_name = str(request.path_params.get("node_name") or "").strip()
            known = node_name == hub_self_name or (
                bool(node_name)
                and await anyio.to_thread.run_sync(db.get_hub_node, node_name) is not None
            )
            if not known:
                return JSONResponse({"error": "not_found"}, status_code=404)
            res_str = str(AnyHttpUrl(f"{base}/{cfg.pathSecret}/nodes/{node_name}/mcp"))
            return JSONResponse(
                {
                    "resource": res_str,
                    "resource_name": node_name,
                    "authorization_servers": [issuer_str],
                },
                headers={"Cache-Control": "no-store"},
            )

        prm_cors = CORSMiddleware(
            request_response(_node_protected_resource),
            allow_origins="*",
            allow_methods=["GET", "OPTIONS"],
            allow_headers=["*"],
        )
        app.routes.insert(
            2,
            Route(
                f"/.well-known/oauth-protected-resource/{cfg.pathSecret}/nodes/{{node_name}}/mcp",
                endpoint=prm_cors,
                methods=["GET", "OPTIONS"],
            ),
        )
        _replace_revoke_route(app, provider)
    return app
