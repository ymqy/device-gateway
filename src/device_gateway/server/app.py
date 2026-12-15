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
from datetime import datetime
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
from ..auth.web import is_local_request, register_approval_route, register_audit_route
from ..core import paths
from ..core.config import Config
from ..core.db import GatewayDB
from ..guard import fs_guard
from ..guard.shell_policy import ensure_rm_shim
from ..guard.snapshots import SnapshotStore
from ..mounts.manager import MountManager
from ..orchestration import adapters, jobs, profiles, workflows
from ..tools import device, fs, shell
from ..tools import mounts as mounts_tool
from .audit import AuditMiddleware, AuditWriter, local_now, project_audit_entries, read_audit_day
from .mcp import GatewayMCPServer

_SHOT_MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
SHOT_RETENTION_SECONDS = 7 * 24 * 3600

_INSTRUCTIONS = (
    "DeviceGateway exposes this Mac as your Commander endpoint. device.info reports status and "
    "installed skills; shell.exec runs commands with reversible guardrails (rm -> ~/.Trash, Red "
    "Zone & batch-limit protections, irreversible hard-delete blocked); fs.read/list/search have "
    "full-disk read-only visibility (credentials/keychains always off-limits); fs.write/edit "
    "capture automatic SHA-256 pre-write snapshots reversible via fs.undo. Call "
    "`skill.list(name=...)` BEFORE specialized tasks (browser, virtual screens, iOS, Jev closed "
    "loops) to read the full SKILL.md read-only; use `job.start`/`job.wait`/`workflow.run` for "
    "async coding/agent work (write jobs auto-pin Git refs/dg-snapshots/<job_id>). Tools named "
    "<prefix>.<tool> (e.g. gui.js, gui.js_reset) are pinned shortcuts for mounted MCP servers "
    "sharing one persistent backend — use `mount.tools` and `mount.call` to inspect and call ANY "
    "mounted tool beyond the pinned shortcuts. For GUI control (`gui.js` / `gui.js_reset` via "
    "LCU): the gateway auto-resets the shared `cua_repl` JS state after 5 min idle; call "
    "`gui.js_reset` first when starting a fresh task immediately or encountering stale bindings, "
    "then run a single bootstrap expression (`await cua.getState()` or `let app = await "
    'cua.getApp("...")`) to load the API documentation. If LCU reports that an app requires '
    "approval (`lcu apps allow <App>`), inform the user (requires Touch ID on the Mac) instead "
    "of retrying in a loop. For screenshot links viewable in chat, save images under "
    "~/.device-gateway/shots/<name>.png and reference <same-origin>/shots/<name>.png."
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


def _suggested_paths() -> list[str]:
    home = Path.home()
    seen: set[str] = set()
    out: list[str] = []

    def _add(p: Path) -> None:
        if not p.is_dir():
            return
        real = str(Path(os.path.realpath(p)))
        if real in seen:
            return
        zone, _ = fs_guard.classify_path(Path(real))
        if zone == fs_guard.Zone.SECRET:
            return
        seen.add(real)
        out.append(real)

    for name in ("dev", "Desktop", "Downloads", "Documents", "Projects", "work"):
        _add(home / name)
    dev_dir = home / "dev"
    if dev_dir.is_dir():
        with contextlib.suppress(OSError):
            for child in sorted(dev_dir.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    _add(child)
                    if len(out) >= 30:
                        break
    return out


def _epoch_local_day(ts: object) -> str:
    if not ts:
        return ""
    with contextlib.suppress(TypeError, ValueError, OSError):
        return datetime.fromtimestamp(float(ts)).astimezone().strftime("%Y-%m-%d")
    return ""


def _build_sync_snapshot(
    cfg: Config,
    mounts: MountManager,
    job_manager: jobs.JobManager,
    workflow_manager: workflows.WorkflowManager,
    day: str,
    is_local: bool = True,
    snapshots: SnapshotStore | None = None,
    audit_limit: int = 500,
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

    audit_dir = paths.audit_dir()
    raw_entries, audit_total = read_audit_day(audit_dir, day, limit=audit_limit)
    audit_entries = project_audit_entries(raw_entries, is_local=is_local)

    today_str = local_now().strftime("%Y-%m-%d")
    ref_job_ids = {
        str((e.get("args") or {}).get("job_id") or "")
        for e in audit_entries
        if isinstance(e.get("args"), dict)
    } - {""}
    ref_wf_ids = {
        str((e.get("args") or {}).get("workflow_id") or "")
        for e in audit_entries
        if isinstance(e.get("args"), dict)
    } - {""}

    recent_jobs = job_manager._db.recent_jobs(30)
    if day != today_str:
        job_by_id = {str(j["id"]): j for j in recent_jobs}
        keep_jobs: set[str] = set()
        for j in recent_jobs:
            jid = str(j["id"])
            if (
                jid in ref_job_ids
                or _epoch_local_day(j.get("created_at")) == day
                or _epoch_local_day(j.get("finished_at")) == day
            ):
                cur = jid
                while cur and cur in job_by_id and cur not in keep_jobs:
                    keep_jobs.add(cur)
                    cur = str(job_by_id[cur].get("parent_job_id") or "")
        recent_jobs = [j for j in recent_jobs if str(j["id"]) in keep_jobs]
    for j in recent_jobs:
        j["log_tail"] = "" if j.get("result") else _tail_text(str(j.get("log_path", "")))

    recent_wfs = workflow_manager._db.recent_workflow_runs(20)
    if day != today_str:
        recent_wfs = [
            w
            for w in recent_wfs
            if str(w["id"]) in ref_wf_ids
            or _epoch_local_day(w.get("created_at")) == day
            or _epoch_local_day(w.get("finished_at")) == day
        ]
    for w in recent_wfs:
        w["steps"] = workflow_manager._db.get_workflow_steps(str(w["id"]))
        with contextlib.suppress(ValueError):
            w["events"] = json.loads(w.get("events_json") or "[]")
        w.setdefault("events", [])
    avail_days = (
        sorted((p.stem for p in audit_dir.glob("*.jsonl") if p.is_file()), reverse=True)
        if audit_dir.is_dir()
        else []
    )
    mount_statuses = mounts.statuses()
    mount_details = []
    for m in mount_statuses:
        detail = dict(m)
        detail["transport"] = "MCP stdio"
        if mcfg := cfg.mounts.get(str(m["name"])):
            detail["command"] = f"{mcfg.command} {' '.join(mcfg.args)}".strip()
            detail["enabled"] = mcfg.enabled
        mount_details.append(detail)

    protocol_info = {
        "transport": "MCP Streamable HTTP",
        "mcp_path_display": "/<pathSecret>/mcp",
        "public_base_url": cfg.resolved_public_base_url(),
        "local_listen": f"{cfg.host}:{cfg.port}",
        "auth_enabled": auth_enabled(),
        "oauth": job_manager._db.oauth_summary(),
        "roots": list(cfg.roots),
        "deny_rules_count": len(cfg.policy.deny),
        "rm_to_trash": cfg.policy.rewriteRmToTrash,
        "shell_commands_logged": cfg.logging.shellCommands,
        "viewer_local": is_local,
    }

    restored_snaps = (
        [
            str(s["id"])
            for s in snapshots._db.recent_snapshots(300)
            if s.get("restored_at") is not None
        ]
        if snapshots is not None
        else []
    )
    path_rules: list[dict[str, object]] = []
    for r in job_manager._db.list_path_rules():
        rp = Path(str(r["path"]))
        zone, _ = fs_guard.classify_path(rp)
        path_rules.append(
            {
                "path": r["path"],
                "access": r["access"],
                "note": r.get("note") or "",
                "updated_at": r.get("updated_at"),
                "exists": os.path.lexists(rp),
                "is_dir": rp.is_dir(),
                "zone": zone.value,
            }
        )
    return {
        "version": __version__,
        "device": dev,
        "device_label": cfg.deviceName,
        "mounts": mount_statuses,
        "mount_details": mount_details,
        "protocol": protocol_info,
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
        "audit_entries": audit_entries,
        "audit_total": audit_total,
        "restored_snapshots": restored_snaps,
        "path_rules": path_rules,
        "suggested_paths": _suggested_paths(),
        "shell_commands_logged": cfg.logging.shellCommands,
        "viewer_local": is_local,
        "available_days": avail_days,
    }


async def _handle_console_action(
    action: str,
    form: object,
    job_manager: jobs.JobManager,
    workflow_manager: workflows.WorkflowManager,
    lang: str = "zh",
    snapshots: SnapshotStore | None = None,
    audit_writer: AuditWriter | None = None,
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

    if action == "undo_snapshot":
        sid = str(get_f("snapshot_id") or "").strip()
        if snapshots is None or not sid:
            return "", "缺少快照编号。" if zh else "Missing snapshot_id."
        res = await anyio.to_thread.run_sync(lambda: snapshots.restore(snapshot_id=sid))
        if res.get("ok"):
            lbl = "已还原快照" if zh else "Restored snapshot"
            return f"{lbl} {sid} -> {res.get('path')}", ""
        return "", str(res.get("error") or ("还原失败" if zh else "snapshot restore failed"))

    if action == "upsert_path_rule":
        raw_path = str(get_f("path") or "").strip()
        access = str(get_f("access") or "").strip()
        note = str(get_f("note") or "").strip()
        rule, err = fs_guard.validate_path_rule(raw_path, access, note)
        if rule is None:
            if audit_writer is not None:
                await anyio.to_thread.run_sync(
                    audit_writer.record,
                    {
                        "ts": local_now().isoformat(timespec="milliseconds"),
                        "tool": "console.path_rule_set",
                        "args": {"path": raw_path, "access": access, "note": note},
                        "ok": False,
                        "error": err or "invalid path rule",
                        "duration_ms": 0.0,
                    },
                )
            return "", err or ("目录规则无效。" if zh else "Invalid path rule.")
        await anyio.to_thread.run_sync(
            lambda: job_manager._db.upsert_path_rule(rule.path, rule.access.value, rule.note)
        )
        if audit_writer is not None:
            await anyio.to_thread.run_sync(
                audit_writer.record,
                {
                    "ts": local_now().isoformat(timespec="milliseconds"),
                    "tool": "console.path_rule_set",
                    "args": {"path": rule.path, "access": rule.access.value, "note": rule.note},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        lbl = "已保存目录权限" if zh else "Saved directory rule"
        return f"{lbl}: {rule.path} ({rule.access.value})", ""

    if action == "delete_path_rule":
        raw_path = str(get_f("path") or "").strip()
        if not raw_path:
            return "", "缺少目录路径。" if zh else "Missing path."
        deleted = await anyio.to_thread.run_sync(job_manager._db.delete_path_rule, raw_path)
        if not deleted:
            norm = str(fs_guard.resolve_target_path(raw_path, base=Path.home(), follow_leaf=True))
            if norm != raw_path:
                deleted = await anyio.to_thread.run_sync(job_manager._db.delete_path_rule, norm)
        if audit_writer is not None:
            await anyio.to_thread.run_sync(
                audit_writer.record,
                {
                    "ts": local_now().isoformat(timespec="milliseconds"),
                    "tool": "console.path_rule_delete",
                    "args": {"path": raw_path},
                    "ok": deleted,
                    "duration_ms": 0.0,
                    **({} if deleted else {"error": "rule not found"}),
                },
            )
        if deleted:
            lbl = "已删除目录规则" if zh else "Deleted directory rule"
            return f"{lbl}: {raw_path}", ""
        return "", f"{'未找到规则' if zh else 'Rule not found'}: {raw_path}"

    return "", f"{'未知操作' if zh else 'Unknown console action'}: {action}"


def _register_http_routes(
    server: GatewayMCPServer,
    cfg: Config,
    mounts: MountManager,
    job_manager: jobs.JobManager,
    workflow_manager: workflows.WorkflowManager,
    provider: OAuthProvider | None,
    snapshots: SnapshotStore | None = None,
    audit_writer: AuditWriter | None = None,
) -> None:
    started_at = time.monotonic()
    last_sweep = -60.0

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(_req: Request) -> JSONResponse:
        return JSONResponse(
            {"ok": True, "deviceName": cfg.resolved_device_name(), "version": __version__}
        )

    @server.custom_route(f"/{cfg.pathSecret}/status", methods=["GET"])
    async def local_status(request: Request) -> JSONResponse:
        if not is_local_request(request):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        payload = await anyio.to_thread.run_sync(device.collect, cfg, mounts)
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
        register_approval_route(server, provider, cfg.pathSecret)

    async def get_snapshot(
        day: str, is_local: bool = True, audit_limit: int = 500
    ) -> dict[str, object]:
        snap = await anyio.to_thread.run_sync(
            _build_sync_snapshot,
            cfg,
            mounts,
            job_manager,
            workflow_manager,
            day,
            is_local,
            snapshots,
            audit_limit,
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
        return await _handle_console_action(
            action,
            form,
            job_manager,
            workflow_manager,
            lang,
            snapshots=snapshots,
            audit_writer=audit_writer,
        )

    async def check_path(raw_path: str) -> dict[str, object]:
        return await anyio.to_thread.run_sync(fs_guard.evaluate_path_access, cfg, raw_path)

    register_audit_route(
        server,
        cfg,
        provider,
        cfg.pathSecret,
        get_snapshot,
        on_action,
        check_path=check_path,
    )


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
    snapshots = SnapshotStore(db, retention_days=cfg.policy.snapshotRetentionDays)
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

    audit_writer = AuditWriter(paths.audit_dir())
    server = GatewayMCPServer(
        mounts=mounts,
        name=cfg.resolved_device_name(),
        version=__version__,
        instructions=profiles.build_gateway_instructions(cfg, _INSTRUCTIONS),
        auth=auth_settings,
        auth_server_provider=provider,
        middleware=[AuditMiddleware(audit_writer, shell_full=cfg.logging.shellCommands)],
        lifespan=lifespan,
    )
    mounts.attach(server.notify_tools_changed)

    device.register(server, cfg, mounts)
    shell.register(server, cfg)
    fs.register(server, cfg, snapshots=snapshots)
    mounts_tool.register(server, mounts)
    job_manager = jobs.register(server, cfg, db=db)
    profiles.register(server, cfg, job_manager)
    workflow_manager = workflows.register(server, cfg, db, job_manager)

    _register_http_routes(
        server,
        cfg,
        mounts,
        job_manager,
        workflow_manager,
        provider,
        snapshots,
        audit_writer=audit_writer,
    )

    app = server.streamable_http_app(
        streamable_http_path=mcp_path,
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    if provider is not None:
        _replace_revoke_route(app, provider)
    return app
