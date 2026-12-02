"""Gateway assembly on `mcp.server.MCPServer`: auth, audit, mounts, orchestration, routes."""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from mcp.server import MCPServer
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route, request_response
from starlette.types import ASGIApp

from .. import __version__
from ..auth.provider import OAuthProvider
from ..auth.web import register_approval_route, register_audit_route
from ..core import paths
from ..core.config import Config
from ..core.db import GatewayDB
from ..guard.shell_policy import ensure_rm_shim
from ..mounts.manager import MountManager
from ..orchestration import adapters, jobs, profiles, workflows
from ..tools import device, fs, shell
from .audit import AuditMiddleware, AuditWriter, read_audit_entries
from .mcp import GatewayMCPServer

_SHOT_MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
SHOT_RETENTION_SECONDS = 7 * 24 * 3600
_PROXY_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "forwarded", "x-real-ip")

_INSTRUCTIONS = (
    "DeviceGateway exposes this Mac as one device. device.info reports status; "
    "shell.exec runs policy-gated commands (rm -> trash via PATH shim, destructive commands "
    "denied); fs.read/write/edit/list/search operate inside allowed roots (negative `offset` "
    "in fs.read tails files; credential/state dirs always off-limits). Long-running work is "
    "async: job.start spawns shell/codex/opencode/claude/profile jobs detached and returns "
    "immediately (use job.wait for multi-job fan-in or poll job.status; pass resume_job_id to "
    "continue a session, worktree=true to isolate parallel writes); skill.list/skill.run expose "
    "skills & profiles; workflow.run/status/cancel run resumable AST-sandboxed multi-agent "
    "workflows. Tools named <prefix>.<tool> (e.g. gui.*) are mounted local MCP servers sharing "
    "one persistent backend: for `gui.*` multi-step work, pick ONE short unique `session` "
    "label per task/conversation and pass that exact same `session` on every `gui.*` call that "
    "accepts it (do not rename mid-task or omit `session` once chosen, so `element_token` "
    "snapshots stay valid and isolated across concurrent clients); prefer `gui.run_steps` with "
    "`observe:{}` to batch actions and `since:\"latest\"` on `gui.get_window_state` re-reads. "
    "For screenshot links, write screenshot_out_file=~/.device-gateway/shots/<name>.png and "
    "reference <same-origin>/shots/<name>.png."
)


def auth_enabled() -> bool:
    return os.environ.get("DG_AUTH", "").strip().lower() != "disable"


def _sweep_shots(root: Path) -> None:
    with contextlib.suppress(OSError):
        cutoff = time.time() - SHOT_RETENTION_SECONDS
        for f in root.iterdir():
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)


def _tail_text(path_str: str, max_bytes: int = 2000) -> str:
    try:
        p = Path(path_str)
        size = p.stat().st_size
        with p.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _build_sync_snapshot(
    cfg: Config,
    mounts: MountManager,
    job_manager: jobs.JobManager,
    workflow_manager: workflows.WorkflowManager,
    day: str,
) -> dict[str, object]:
    dev = device.collect(cfg, mounts)
    templates = cfg.resolved_agents()
    adapter_list = [
        {
            "name": name,
            "native": adapters.is_native_agent(cfg, name),
            "binary": adapters.template_binary(tmpl),
            "installed": shutil.which(adapters.template_binary(tmpl)) is not None,
        }
        for name, tmpl in sorted(templates.items())
    ]
    if "shell" not in templates:
        adapter_list.append(
            {
                "name": "shell",
                "native": False,
                "binary": "bash",
                "installed": shutil.which("bash") is not None,
                "builtin": True,
            }
        )
    prof_list = [
        {
            "name": p.name,
            "agent": p.agent,
            "model": p.model,
            "mode": p.mode,
            "description": p.description,
            "effort": p.effort,
            "args": list(p.args),
            "source": Path(p.path).parent.name,
        }
        for p in profiles.scan_profiles(cfg)
    ]
    skills, _ = profiles.scan_skills(cfg)

    wt_dir = paths.worktrees_dir()
    wt_list = (
        [
            {"name": p.name, "branch": f"dg/{p.name}"}
            for p in sorted(wt_dir.iterdir())
            if p.is_dir() and not p.name.startswith(".")
        ]
        if wt_dir.is_dir()
        else []
    )
    wf_dir = paths.workflows_dir()
    saved_wfs = (
        [p.stem for p in sorted(wf_dir.glob("*.py")) if p.is_file()] if wf_dir.is_dir() else []
    )

    recent_jobs = job_manager._db.recent_jobs(30)
    for j in recent_jobs:
        j["log_tail"] = "" if j.get("result") else _tail_text(str(j.get("log_path", "")))

    recent_wfs = workflow_manager._db.recent_workflow_runs(20)
    for w in recent_wfs:
        w["steps"] = workflow_manager._db.get_workflow_steps(str(w["id"]))
        with contextlib.suppress(ValueError):
            w["events"] = json.loads(w.get("events_json") or "[]")
        w.setdefault("events", [])

    audit_dir = paths.audit_dir()
    avail_days = (
        sorted((p.stem for p in audit_dir.glob("*.jsonl") if p.is_file()), reverse=True)
        if audit_dir.is_dir()
        else []
    )
    return {
        "version": __version__,
        "device": dev,
        "device_label": cfg.deviceName,
        "mounts": mounts.statuses(),
        "adapters": adapter_list,
        "profiles": prof_list,
        "skills": skills,
        "efforts": list(adapters.EFFORT_SUGGESTIONS),
        "worktrees": wt_list,
        "saved_workflows": saved_wfs,
        "jobs_max": cfg.jobs.maxConcurrent,
        "jobs": recent_jobs,
        "job_counts": job_manager._db.count_jobs_by_state(),
        "workflows": recent_wfs,
        "workflow_counts": workflow_manager._db.count_workflows_by_state(),
        "audit_entries": read_audit_entries(audit_dir, day, 200),
        "available_days": avail_days,
    }


async def _handle_console_action(
    action: str,
    form: object,
    job_manager: jobs.JobManager,
    workflow_manager: workflows.WorkflowManager,
    lang: str = "zh",
) -> tuple[str, str]:
    zh = lang != "en"
    get_f = form.get  # type: ignore[attr-defined]
    if action == "run_workflow":
        script = str(get_f("script") or "")
        mode = str(get_f("mode") or "read_only")
        cwd = str(get_f("cwd") or "").strip() or None
        try:
            wait = float(str(get_f("wait_seconds") or "2"))
        except ValueError:
            wait = 2.0
        res = await workflow_manager.run(
            script=script, mode=mode, cwd=cwd, wait_seconds=min(max(wait, 0.0), 20.0)
        )
        if res.get("ok"):
            lbl = "已执行工作流" if zh else "Workflow"
            return f"{lbl} {res['workflow_id']} ({res['state']})", ""
        return "", str(res.get("error") or ("工作流启动失败" if zh else "workflow run failed"))

    if action == "resume_workflow":
        wf_id = str(get_f("workflow_id") or "")
        res = await workflow_manager.run(resume_id=wf_id, wait_seconds=3.0)
        if res.get("ok"):
            lbl = "已从断点恢复工作流" if zh else "Resumed workflow"
            return f"{lbl} {wf_id} ({res['state']})", ""
        return "", str(res.get("error") or ("恢复工作流失败" if zh else "workflow resume failed"))

    if action == "cancel_workflow":
        wf_id = str(get_f("workflow_id") or "")
        res = await workflow_manager.cancel(wf_id)
        if res.get("ok"):
            return f"{'已取消工作流' if zh else 'Cancelled workflow'} {wf_id}", ""
        return "", str(res.get("error") or ("取消工作流失败" if zh else "workflow cancel failed"))

    if action == "start_job":
        agent = str(get_f("agent") or "opencode")
        prompt = str(get_f("prompt") or "").strip()
        if not prompt:
            return "", "作业提示词不能为空。" if zh else "Job prompt must not be empty."
        mode = str(get_f("mode") or "").strip() or None
        model = str(get_f("model") or "").strip() or None
        cwd = str(get_f("cwd") or "").strip() or None
        resume_id = str(get_f("resume_job_id") or "").strip() or None
        effort = str(get_f("effort") or "").strip() or None
        use_wt = bool(get_f("worktree"))
        res = await anyio.to_thread.run_sync(
            lambda: job_manager.start(
                agent=agent,
                prompt=prompt,
                cwd=cwd,
                mode=mode,
                model=model,
                worktree=use_wt,
                resume_job_id=resume_id,
                effort=effort,
            )
        )
        if res.get("ok"):
            lbl = "已派发作业" if zh else "Started job"
            return f"{lbl} {res['job_id']} ({res['state']})", ""
        return "", str(res.get("error") or ("启动作业失败" if zh else "job start failed"))

    if action == "cancel_job":
        job_id = str(get_f("job_id") or "")
        res = await anyio.to_thread.run_sync(job_manager.cancel, job_id)
        if res.get("ok"):
            lbl = "已取消作业" if zh else "Cancelled job"
            return f"{lbl} {job_id} ({res['state']})", ""
        return "", str(res.get("error") or ("取消作业失败" if zh else "job cancel failed"))

    return "", f"{'未知操作' if zh else 'Unknown console action'}: {action}"


def _register_http_routes(
    server: GatewayMCPServer,
    cfg: Config,
    mounts: MountManager,
    job_manager: jobs.JobManager,
    workflow_manager: workflows.WorkflowManager,
    provider: OAuthProvider | None,
) -> None:
    last_sweep = -60.0

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(_req: Request) -> JSONResponse:
        return JSONResponse(
            {"ok": True, "deviceName": cfg.resolved_device_name(), "version": __version__}
        )

    @server.custom_route(f"/{cfg.pathSecret}/status", methods=["GET"])
    async def local_status(request: Request) -> JSONResponse:
        host = request.client.host if request.client else ""
        if host not in ("127.0.0.1", "::1", "localhost") or any(
            h in request.headers for h in _PROXY_HEADERS
        ):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        payload = await anyio.to_thread.run_sync(device.collect, cfg, mounts)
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
        register_approval_route(server, provider, cfg.pathSecret)

    async def get_snapshot(day: str) -> dict[str, object]:
        snap = await anyio.to_thread.run_sync(
            _build_sync_snapshot, cfg, mounts, job_manager, workflow_manager, day
        )
        registered = await server.list_tools()
        snap["tools"] = [
            {
                "name": t.name,
                "title": t.title or t.name,
                "native": not mounts.owns_tool(t.name),
                "read_only": bool(t.annotations and t.annotations.read_only_hint),
            }
            for t in registered
        ]
        return snap

    async def on_action(action: str, form: object, lang: str) -> tuple[str, str]:
        return await _handle_console_action(action, form, job_manager, workflow_manager, lang)

    register_audit_route(server, cfg, provider, cfg.pathSecret, get_snapshot, on_action)


def _replace_revoke_route(app: Starlette, provider: OAuthProvider) -> None:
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
    base, mcp_path = cfg.resolved_public_base_url(), f"/{cfg.pathSecret}/mcp"

    provider = (
        OAuthProvider(db, public_base_url=base, path_secret=cfg.pathSecret)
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

    server = GatewayMCPServer(
        mounts=mounts,
        name=cfg.resolved_device_name(),
        version=__version__,
        instructions=_INSTRUCTIONS,
        auth=auth_settings,
        auth_server_provider=provider,
        middleware=[
            AuditMiddleware(AuditWriter(paths.audit_dir()), shell_full=cfg.logging.shellCommands)
        ],
        lifespan=lifespan,
    )
    mounts.attach(server.notify_tools_changed)

    device.register(server, cfg, mounts)
    shell.register(server, cfg)
    fs.register(server, cfg)
    job_manager = jobs.register(server, cfg, db=db)
    profiles.register(server, cfg, job_manager)
    workflow_manager = workflows.register(server, cfg, db, job_manager)

    _register_http_routes(server, cfg, mounts, job_manager, workflow_manager, provider)

    app = server.streamable_http_app(
        streamable_http_path=mcp_path,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    if provider is not None:
        _replace_revoke_route(app, provider)
    return app
