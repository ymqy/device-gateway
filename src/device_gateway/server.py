"""Unified MCP Server, Global Safety Gate, Egress Scrubber, Tail Audit Reader, and ASGI App."""

from __future__ import annotations

import contextlib
import functools
import hmac
import inspect
import json
import os
import shutil
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, get_type_hints

import anyio
import mcp.types as types
from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.context import CallNext, Context, HandlerResult, ServerRequestContext
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.subscriptions import InMemorySubscriptionBus, ToolsListChanged
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, ValidationError
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route, request_response
from starlette.types import ASGIApp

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
from .guard.shell import ensure_rm_shim, redact_command_secrets, scrub_egress_text
from .guard.snapshots import SnapshotStore
from .mounts import MountManager
from .orchestration import adapters, jobs, workflows
from .tools import fs as fs_tools
from .tools import system as sys_tools

_MAX_VALUE_CHARS = 120
AUDIT_RETENTION_DAYS = 30
_AUDIT_CHUNK_BYTES = 65536
_SHOT_MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
SHOT_RETENTION_SECONDS = 7 * 24 * 3600

_INSTRUCTIONS = (
    "DeviceGateway exposes this Mac as your Commander endpoint. device.info reports status and "
    "installed skills; shell.exec runs commands with reversible guardrails (rm -> ~/.Trash, Red "
    "Zone & batch-limit protections, irreversible hard-delete blocked); fs.read/list/search have "
    "full-disk read-only visibility (credentials/keychains always off-limits; fs.read supports "
    "ocr=true on images); fs.write/edit capture automatic SHA-256 pre-write snapshots reversible "
    "via fs.undo. Call `skill.list(name=...)` BEFORE specialized tasks (browser, virtual screens, "
    "iOS, Jev closed loops) to read the full SKILL.md read-only; use `job.start`/`job.wait`/"
    "`workflow.run` for async coding/agent work or Code Mode multi-file batch operations (`fs_*`/"
    "`mount_call` inside `workflow.run`). Tools named <prefix>.<tool> (e.g. gui.js, gui.js_reset) "
    "are pinned shortcuts for mounted MCP servers sharing one persistent backend — use "
    "`mount.tools` and `mount.call` to inspect and call ANY mounted tool beyond the pinned "
    "shortcuts. For GUI control (`gui.js` / `gui.js_reset` via LCU): the gateway auto-resets the "
    "shared `cua_repl` JS state after 5 min idle; call `gui.js_reset` first when starting a fresh "
    "task immediately or encountering stale bindings, then run a single bootstrap expression "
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
        if tool == "shell.exec" and k == "cmd":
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
    def __init__(self, writer: AuditWriter, shell_full: bool = False):
        self._writer = writer
        self._shell_full = shell_full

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


class GatewayMCPServer(MCPServer[None]):
    """Official MCPServer extended with safety-mode gate, egress scrubbing, and mounted tools."""

    def __init__(self, *, mounts: MountManager, db: GatewayDB | None = None, **kwargs: Any):
        self._mounts = mounts
        self._db = db
        self._bus = InMemorySubscriptionBus()
        self._native_names: set[str] = set()
        self._read_only_names: set[str] = set()
        self._error_hints: dict[str, str] = {}
        super().__init__(subscriptions=self._bus, **kwargs)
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

    async def list_tools(self) -> list[types.Tool]:
        return [*(await super().list_tools()), *self._mounts.list_tools()]

    def _is_call_read_only(self, name: str, arguments: dict[str, Any]) -> bool:
        if name == "mount.call":
            target_tool = str(arguments.get("tool") or "")
            return bool(target_tool and self._mounts.is_tool_read_only(target_tool))
        if name in self._read_only_names:
            return True
        if self._mounts.owns_tool(name):
            return self._mounts.is_tool_read_only(name)
        return False

    async def call_tool(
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


def build_asgi_app(cfg: Config) -> ASGIApp:
    """Build the Streamable HTTP MCP ASGI application."""
    paths.ensure_dirs()
    if cfg.policy.rewriteRmToTrash and shutil.which("trash") is not None:
        ensure_rm_shim()
    db = GatewayDB(paths.gateway_db())
    snapshots = SnapshotStore(db, retention_days=cfg.policy.snapshotRetentionDays)
    base, mcp_path = cfg.resolved_public_base_url(), f"/{cfg.pathSecret}/mcp"

    provider = (
        auth.OAuthProvider(db, public_base_url=base, path_secret=cfg.pathSecret)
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

    @asynccontextmanager
    async def lifespan(_srv: MCPServer[None]) -> AsyncIterator[None]:
        job_manager.start_worker()
        await mounts.start()
        try:
            yield
        finally:
            await workflow_manager.close()
            await mounts.stop()
            job_manager.close()
            db.close()

    audit_writer = AuditWriter(paths.audit_dir())
    server = GatewayMCPServer(
        mounts=mounts,
        db=db,
        name=cfg.resolved_device_name(),
        version=__version__,
        instructions=adapters.build_gateway_instructions(cfg, _INSTRUCTIONS),
        auth=auth_settings,
        auth_server_provider=provider,
        middleware=[AuditMiddleware(audit_writer, shell_full=cfg.logging.shellCommands)],
        lifespan=lifespan,
    )
    mounts.attach(server.notify_tools_changed)

    sys_tools.register(server, cfg, mounts, db)
    fs_tools.register(server, cfg, snapshots=snapshots)
    mounts_mod.register(server, mounts)
    job_manager = jobs.register(server, cfg, db=db)
    adapters.register_skills(server, cfg, job_manager)
    workflow_manager = workflows.register(
        server, cfg, db, job_manager, mounts=mounts, snapshots=snapshots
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
        return JSONResponse(payload)

    @server.custom_route(f"/{cfg.pathSecret}/shots/{{name}}", methods=["GET"])
    async def shot(request: Request) -> Response:
        nonlocal last_sweep
        name = request.path_params["name"]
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

    if provider is not None:
        auth.register_approval_route(server, provider, cfg.pathSecret)

    register_console_routes(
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
        list_tools_fn=server.list_tools,
    )

    app = server.streamable_http_app(
        streamable_http_path=mcp_path,
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    if provider is not None:
        _replace_revoke_route(app, provider)
    return app
