"""HTTP routes, snapshot assembly, and action dispatch for `/<pathSecret>/audit`."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .. import __version__, auth
from ..core import config as paths
from ..core.config import Config
from ..core.db import HUB_LEASE_MODES, HUB_NODE_MODES, SAFETY_MODES, GatewayDB
from ..guard import paths as fs_guard
from ..guard.snapshots import SnapshotStore
from ..mounts import MountManager
from ..nodes import NodeRegistry, NodeWorker
from ..orchestration import adapters, jobs, workflows
from ..tools import system as sys_tools
from .renderer import get_static_asset, render_audit_dashboard

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _safe_day(raw: str | None) -> str:
    if raw and _DAY_RE.match(raw):
        return raw
    return datetime.now().astimezone().strftime("%Y-%m-%d")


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


def _epoch_local_day(ts: object) -> str:
    if not ts:
        return ""
    with contextlib.suppress(TypeError, ValueError, OSError):
        return datetime.fromtimestamp(float(ts)).astimezone().strftime("%Y-%m-%d")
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


def build_console_snapshot(
    *,
    cfg: Config,
    db: GatewayDB,
    mounts: MountManager,
    job_manager: jobs.JobManager,
    workflow_manager: workflows.WorkflowManager,
    read_audit_fn: Callable[[Path, str, int], tuple[list[dict[str, Any]], int]],
    project_audit_fn: Callable[..., list[dict[str, Any]]],
    day: str,
    is_local: bool = True,
    auth_on: bool = True,
    snapshots: SnapshotStore | None = None,
    audit_limit: int = 500,
    node_registry: NodeRegistry | None = None,
    node_worker: NodeWorker | None = None,
) -> dict[str, Any]:
    _ = (job_manager, workflow_manager, snapshots)
    dev = sys_tools.collect_device_info(cfg, mounts, db)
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
        for p in adapters.scan_profiles(cfg)
    ]
    skills, _ = adapters.scan_skills(cfg)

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
    raw_entries, audit_total = read_audit_fn(audit_dir, day, audit_limit)
    audit_entries = project_audit_fn(raw_entries, is_local=is_local)

    today_str = datetime.now().astimezone().strftime("%Y-%m-%d")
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

    recent_jobs = db.recent_jobs(30)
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

    recent_wfs = db.recent_workflow_runs(20)
    if day != today_str:
        recent_wfs = [
            w
            for w in recent_wfs
            if str(w["id"]) in ref_wf_ids
            or _epoch_local_day(w.get("created_at")) == day
            or _epoch_local_day(w.get("finished_at")) == day
        ]
    for w in recent_wfs:
        w["steps"] = db.get_workflow_steps(str(w["id"]))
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
        "auth_enabled": auth_on,
        "oauth": db.oauth_summary(),
        "roots": list(cfg.roots),
        "deny_rules_count": len(cfg.policy.deny),
        "rm_to_trash": cfg.policy.rewriteRmToTrash,
        "shell_commands_logged": cfg.logging.shellCommands,
        "viewer_local": is_local,
    }

    restored_snaps = [
        str(s["id"]) for s in db.recent_snapshots(300) if s.get("restored_at") is not None
    ]
    path_rules: list[dict[str, Any]] = []
    for r in db.list_path_rules():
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
        "safety_mode": db.get_safety_mode(),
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
        "job_counts": db.count_jobs_by_state(),
        "workflows": recent_wfs,
        "workflow_counts": db.count_workflows_by_state(),
        "audit_entries": audit_entries,
        "audit_total": audit_total,
        "restored_snapshots": restored_snaps,
        "path_rules": path_rules,
        "suggested_paths": _suggested_paths(),
        "shell_commands_logged": cfg.logging.shellCommands,
        "viewer_local": is_local,
        "available_days": avail_days,
        "hub_self_name": cfg.resolved_node_name(),
        "fleet_nodes": node_registry.fleet_snapshot() if node_registry is not None else [],
        "hub_link": node_worker.status_dict() if node_worker is not None else None,
    }


def _compute_state_sig(
    *,
    db: GatewayDB,
    mounts: MountManager,
    audit_total: int,
    latest_ts: str,
    node_registry: NodeRegistry | None = None,
    node_worker: NodeWorker | None = None,
) -> str:
    j_top = db.recent_jobs(3)
    w_top = db.recent_workflow_runs(3)
    fleet = (
        [
            (
                n["name"],
                n["online"],
                n["effective_mode"],
                n["max_mode"],
                n["node_safety_mode"],
                n["tool_count"],
            )
            for n in node_registry.fleet_snapshot()
        ]
        if node_registry is not None
        else []
    )
    link_connected = bool(node_worker.connected) if node_worker is not None else None
    blob = json.dumps(
        {
            "mode": db.get_safety_mode(),
            "mounts": mounts.statuses(),
            "jc": db.count_jobs_by_state(),
            "wc": db.count_workflows_by_state(),
            "jt": [(r["id"], r["state"], r.get("finished_at")) for r in j_top],
            "wt": [(r["id"], r["state"], r.get("finished_at")) for r in w_top],
            "at": audit_total,
            "lts": latest_ts,
            "pr": len(db.list_path_rules()),
            "fleet": fleet,
            "link": link_connected,
        },
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


async def handle_console_action(
    *,
    action: str,
    form: Any,
    db: GatewayDB,
    job_manager: jobs.JobManager,
    workflow_manager: workflows.WorkflowManager,
    snapshots: SnapshotStore | None = None,
    record_audit_fn: Callable[[dict[str, Any]], None] | None = None,
    node_registry: NodeRegistry | None = None,
    lang: str = "zh",
) -> tuple[str, str]:
    zh = lang != "en"
    get_f = form.get
    def now_iso() -> str:
        return datetime.now().astimezone().isoformat(timespec="milliseconds")

    if action == "set_safety_mode":
        raw_mode = str(get_f("mode") or "").strip().lower()
        if raw_mode not in SAFETY_MODES:
            return "", ("安全档位无效。" if zh else f"Invalid safety mode: {raw_mode}")
        updated = await anyio.to_thread.run_sync(db.set_safety_mode, raw_mode)
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "tool": "console.safety_mode_set",
                    "args": {"mode": updated},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        lbl = "已切换网关安全档位" if zh else "Safety mode updated"
        return f"{lbl}: {updated}", ""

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
            if record_audit_fn is not None:
                await anyio.to_thread.run_sync(
                    record_audit_fn,
                    {
                        "ts": now_iso(),
                        "tool": "console.path_rule_set",
                        "args": {"path": raw_path, "access": access, "note": note},
                        "ok": False,
                        "error": err or "invalid path rule",
                        "duration_ms": 0.0,
                    },
                )
            return "", err or ("目录规则无效。" if zh else "Invalid path rule.")
        await anyio.to_thread.run_sync(
            lambda: db.upsert_path_rule(rule.path, rule.access.value, rule.note)
        )
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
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
        deleted = await anyio.to_thread.run_sync(db.delete_path_rule, raw_path)
        if not deleted:
            norm = str(fs_guard.resolve_target_path(raw_path, base=Path.home(), follow_leaf=True))
            if norm != raw_path:
                deleted = await anyio.to_thread.run_sync(db.delete_path_rule, norm)
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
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

    if action == "set_node_mode":
        node_name = str(get_f("node_name") or "").strip()
        hub_mode = str(get_f("hub_mode") or "").strip().lower()
        if not node_name or hub_mode not in HUB_NODE_MODES:
            return "", "节点名或档位无效。" if zh else "Invalid node name or mode."
        updated = await anyio.to_thread.run_sync(db.set_hub_node_mode, node_name, hub_mode)
        if updated is None:
            return "", f"{'未知节点' if zh else 'Unknown node'}: {node_name}"
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "tool": "console.node_mode_set",
                    "args": {"node": node_name, "hub_mode": hub_mode},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        lbl = "已切换节点 Hub 档位" if zh else "Updated node Hub mode"
        return f"{lbl}: {node_name} -> {hub_mode}", ""

    if action == "unlock_node_lease":
        node_name = str(get_f("node_name") or "").strip()
        lease_mode = str(get_f("lease_mode") or "normal").strip().lower()
        try:
            ttl = max(60, min(86400, int(str(get_f("ttl_seconds") or "900"))))
        except ValueError:
            ttl = 900
        if not node_name or lease_mode not in HUB_LEASE_MODES:
            return "", "节点名或解锁档位无效。" if zh else "Invalid node name or lease mode."
        updated = await anyio.to_thread.run_sync(
            lambda: db.set_hub_node_lease(node_name, lease_mode=lease_mode, ttl_seconds=ttl)
        )
        if updated is None:
            return "", f"{'未知节点' if zh else 'Unknown node'}: {node_name}"
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "tool": "console.node_lease_unlock",
                    "args": {"node": node_name, "lease_mode": lease_mode, "ttl_seconds": ttl},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        mins = max(1, round(ttl / 60))
        msg = (
            f"已临时解锁节点 {node_name} ({lease_mode}，{mins} 分钟后自动恢复默认档位)"
            if zh
            else f"Temporarily unlocked {node_name} ({lease_mode} for {mins}m)"
        )
        return msg, ""

    if action == "clear_node_lease":
        node_name = str(get_f("node_name") or "").strip()
        cleared = await anyio.to_thread.run_sync(db.clear_hub_node_lease, node_name)
        if not cleared:
            return "", f"{'未知节点' if zh else 'Unknown node'}: {node_name}"
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "tool": "console.node_lease_clear",
                    "args": {"node": node_name},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        msg = f"已立即收回节点 {node_name} 临时解锁租约" if zh else f"Revoked lease on {node_name}"
        return msg, ""

    if action == "delete_node":
        node_name = str(get_f("node_name") or "").strip()
        deleted = await anyio.to_thread.run_sync(db.delete_hub_node, node_name)
        if node_registry is not None and node_name:
            await node_registry.disconnect_node(node_name)
        if not deleted:
            return "", f"{'未知节点' if zh else 'Unknown node'}: {node_name}"
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "tool": "console.node_delete",
                    "args": {"node": node_name},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        return f"{'已移除节点' if zh else 'Removed node'}: {node_name}", ""

    return "", f"{'未知操作' if zh else 'Unknown console action'}: {action}"


def register_console_routes(
    *,
    server: Any,
    cfg: Config,
    db: GatewayDB,
    provider: auth.OAuthProvider | None,
    mounts: MountManager,
    job_manager: jobs.JobManager,
    workflow_manager: workflows.WorkflowManager,
    snapshots: SnapshotStore | None,
    read_audit_fn: Callable[[Path, str, int], tuple[list[dict[str, Any]], int]],
    project_audit_fn: Callable[..., list[dict[str, Any]]],
    record_audit_fn: Callable[[dict[str, Any]], None] | None = None,
    list_tools_fn: Callable[[], Awaitable[list[Any]]],
    node_registry: NodeRegistry | None = None,
    node_worker: NodeWorker | None = None,
) -> None:
    """Register `/<pathSecret>/audit` HTML, static assets, diff, check-path, and delta state API."""
    fallback_key = secrets.token_bytes(32)
    path_secret = cfg.pathSecret
    audit_path = f"/{path_secret}/audit"
    static_base = f"{audit_path}/static"
    base_url = cfg.resolved_public_base_url()

    def login_page(lang: str, error: str | None = None) -> str:
        zh = lang != "en"
        title = "DeviceGateway 控制台" if zh else "DeviceGateway Console"
        intro = (
            "请输入 Owner 密码或 <code>dg pair</code> 配对码，"
            "查看 L1–L4 编排栈、工作流、作业与审计日志。"
            if zh
            else "Enter the Owner password or a <code>dg pair</code> code to inspect the console."
        )
        badge = "主人控制台" if zh else "Owner Console"
        return auth.render_login_card(
            title,
            intro,
            button="解锁进入" if zh else "Unlock",
            error=error,
            badge=badge,
            lang=lang,
        )

    def _is_authenticated(request: Request) -> bool:
        if provider is None:
            return True
        key, sig = auth.derive_signing_key(provider, path_secret, fallback_key)
        return auth.verify_cookie(key, sig, request.cookies.get(auth.COOKIE_NAME))

    def _attach_session_cookie(resp: Response, request: Request) -> None:
        key, sig = auth.derive_signing_key(provider, path_secret, fallback_key)
        tok = auth.sign_cookie(key, sig, int(time.time()) + auth.COOKIE_TTL)
        resp.set_cookie(
            auth.COOKIE_NAME,
            tok,
            max_age=auth.COOKIE_TTL,
            httponly=True,
            samesite="strict",
            path=audit_path,
            secure=request.url.scheme == "https",
        )

    @server.custom_route(f"{static_base}/{{asset}}", methods=["GET"])
    async def console_static(request: Request) -> Response:
        asset_name = str(request.path_params.get("asset") or "")
        found = get_static_asset(asset_name)
        if found is None:
            return Response("not found", status_code=404)
        body, content_type, etag = found
        quoted_etag = f'"{etag}"'
        if request.headers.get("if-none-match") == quoted_etag:
            return Response(status_code=304, headers={"ETag": quoted_etag})
        cache = (
            "public, max-age=31536000, immutable"
            if request.query_params.get("v") == etag
            else "public, max-age=300"
        )
        return Response(
            body,
            media_type=content_type,
            headers={"ETag": quoted_etag, "Cache-Control": cache},
        )

    @server.custom_route(audit_path, methods=["GET", "POST"])
    async def audit_view(request: Request) -> Response:
        lang = auth.resolve_lang(request)
        zh = lang != "en"

        if (
            request.method == "GET"
            and (unlock := request.query_params.get("unlock", "").strip())
            and provider is not None
            and auth.is_local_request(request)
        ):
            consumed = await anyio.to_thread.run_sync(db.consume_pairing_code, unlock)
            if consumed:
                resp = RedirectResponse(audit_path, status_code=303)
                _attach_session_cookie(resp, request)
                return resp

        if request.method == "POST":
            if auth.is_cross_origin(request, base_url):
                err = "已拒绝跨站请求。" if zh else "Cross-origin request rejected."
                return HTMLResponse(login_page(lang, err), status_code=403)
            form = await request.form()
            action = str(form.get("action") or "")
            day = _safe_day(str(form.get("day") or request.query_params.get("day") or ""))
            q: dict[str, str] = {"day": day}
            if "lang" in request.query_params:
                q["lang"] = lang

            if action == "logout":
                loc = f"{audit_path}?lang={lang}" if "lang" in request.query_params else audit_path
                resp = RedirectResponse(loc, status_code=303)
                resp.delete_cookie(auth.COOKIE_NAME, path=audit_path)
                return resp

            if not action:
                if provider is None:
                    return RedirectResponse(f"{audit_path}?{urlencode(q)}", status_code=303)
                password = str(form.get("password") or "")
                ok, status, err = await auth.verify_post_owner(request, provider, password, lang)
                if not ok:
                    return HTMLResponse(login_page(lang, err), status_code=status)
                resp = RedirectResponse(f"{audit_path}?{urlencode(q)}", status_code=303)
                _attach_session_cookie(resp, request)
                return resp

            if not _is_authenticated(request):
                err = "会话已过期，请重新解锁。" if zh else "Session expired. Unlock again."
                return HTMLResponse(login_page(lang, err), status_code=401)
            flash_ok, flash_err = await handle_console_action(
                action=action,
                form=form,
                db=db,
                job_manager=job_manager,
                workflow_manager=workflow_manager,
                snapshots=snapshots,
                record_audit_fn=record_audit_fn,
                node_registry=node_registry,
                lang=lang,
            )
            if view := str(form.get("view") or "").strip():
                q["view"] = view
            if flash_ok:
                q["msg"] = flash_ok
            if flash_err:
                q["err"] = flash_err
            return RedirectResponse(f"{audit_path}?{urlencode(q)}", status_code=303)

        if not _is_authenticated(request):
            resp = HTMLResponse(login_page(lang))
            return auth.maybe_set_lang_cookie(resp, request, lang)

        day = _safe_day(request.query_params.get("day"))
        raw_limit = request.query_params.get("limit")
        try:
            audit_limit = max(50, min(5000, int(raw_limit))) if raw_limit else 500
        except ValueError:
            audit_limit = 500

        is_local = auth.is_local_request(request)
        snapshot = await anyio.to_thread.run_sync(
            lambda: build_console_snapshot(
                cfg=cfg,
                db=db,
                mounts=mounts,
                job_manager=job_manager,
                workflow_manager=workflow_manager,
                read_audit_fn=read_audit_fn,
                project_audit_fn=project_audit_fn,
                day=day,
                is_local=is_local,
                auth_on=(provider is not None),
                snapshots=snapshots,
                audit_limit=audit_limit,
                node_registry=node_registry,
                node_worker=node_worker,
            )
        )
        registered = await list_tools_fn()
        snapshot["tools"] = [
            {
                "name": t.name,
                "title": t.title or t.name,
                "native": not mounts.owns_tool(t.name),
                "read_only": bool(t.annotations and t.annotations.read_only_hint),
            }
            for t in registered
        ]
        entries = snapshot["audit_entries"]
        latest_ts = str(entries[0].get("ts") or "") if entries else ""
        sig = await anyio.to_thread.run_sync(
            lambda: _compute_state_sig(
                db=db,
                mounts=mounts,
                audit_total=int(snapshot["audit_total"]),
                latest_ts=latest_ts,
                node_registry=node_registry,
                node_worker=node_worker,
            )
        )
        html = render_audit_dashboard(
            snapshot,
            day=day,
            show_logout=provider is not None,
            flash_ok=request.query_params.get("msg", ""),
            flash_err=request.query_params.get("err", ""),
            lang=lang,
            static_base=static_base,
            state_sig=sig,
        )
        resp = HTMLResponse(html, headers={"Cache-Control": "no-store"})
        return auth.maybe_set_lang_cookie(resp, request, lang)

    @server.custom_route(f"{audit_path}/api/state", methods=["GET"])
    async def audit_state_api(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        day = _safe_day(request.query_params.get("day"))

        def _collect() -> dict[str, Any]:
            recent, total = read_audit_fn(paths.audit_dir(), day, 1)
            latest_ts = str(recent[0].get("ts") or "") if recent else ""
            sig = _compute_state_sig(
                db=db,
                mounts=mounts,
                audit_total=total,
                latest_ts=latest_ts,
                node_registry=node_registry,
                node_worker=node_worker,
            )
            return {
                "ok": True,
                "sig": sig,
                "safetyMode": db.get_safety_mode(),
                "auditTotal": total,
                "jobs": job_manager.summary_counts(),
                "workflows": workflow_manager.summary_counts(),
            }

        data = await anyio.to_thread.run_sync(_collect)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @server.custom_route(f"{audit_path}/diff", methods=["GET"])
    async def audit_snapshot_diff(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        if snapshots is None:
            return JSONResponse({"ok": False, "error": "unavailable"}, status_code=501)
        sid = str(request.query_params.get("snapshot_id") or "").strip()
        res = await anyio.to_thread.run_sync(lambda: snapshots.diff(snapshot_id=sid))
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    @server.custom_route(f"{audit_path}/check-path", methods=["GET"])
    async def audit_check_path(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        raw = str(request.query_params.get("path") or "")
        res = await anyio.to_thread.run_sync(fs_guard.evaluate_path_access, cfg, raw)
        return JSONResponse(res, headers={"Cache-Control": "no-store"})
