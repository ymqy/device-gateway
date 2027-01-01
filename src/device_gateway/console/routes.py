"""HTTP routes, snapshot assembly, and action dispatch for `/<pathSecret>/audit`."""

from __future__ import annotations

import asyncio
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
from ..core.utils import atomic_write
from ..guard import paths as fs_guard
from ..guard.snapshots import SnapshotStore
from ..mounts import MountManager
from ..nodes import NodeRegistry, NodeWorker
from ..orchestration import adapters, jobs, workflows
from ..orchestration import rules as host_rules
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
    return [
        "~/dev",
        "~/srv",
        "~/Desktop",
        "~/Downloads",
        "~/Documents",
        "~/Pictures",
        "~/.agents",
        "/tmp",
    ]


def _build_host_rules_snapshot(
    cfg: Config,
    *,
    hub_self_name: str,
    fleet_snap: list[dict[str, Any]],
    node_registry: NodeRegistry | None,
    node_worker: NodeWorker | None,
) -> list[dict[str, Any]]:
    """Collect node-scoped host rules for the console rules editor.

    Hub-local rule files (this Gateway's own `rulesFiles` and virtual remoteNodes'
    `rulesFiles`) are editable here. Worker nodes' rules live on their own machines and
    are shown read-only from their reported metadata.
    """
    groups: list[dict[str, Any]] = []
    if node_worker is not None:
        self_role = "worker"
    elif fleet_snap:
        self_role = "hub"
    else:
        self_role = "local"
    self_read = host_rules.read_rules_for(
        cfg.resolved_rules_files(),
        device=hub_self_name,
    )
    groups.append(
        {
            "node": hub_self_name,
            "role": self_role,
            "editable": True,
            "enabled": True,
            "online": True,
            "sources": list(self_read.get("rules") or []),
        }
    )
    for name, rcfg in cfg.remoteNodes.items():
        instructions = ""
        if node_registry is not None:
            sources = node_registry.get_virtual_rule_sources(name)
            if sources is not None:
                instructions = sources[1]
        read = host_rules.read_rules_for(
            list(rcfg.rulesFiles),
            device=name,
            instructions=instructions,
        )
        groups.append(
            {
                "node": name,
                "role": "remote",
                "editable": True,
                "enabled": bool(rcfg.enabled),
                "online": bool(node_registry is not None and node_registry.is_online(name)),
                "deviceModel": rcfg.deviceModel,
                "osName": rcfg.osName,
                "sources": list(read.get("rules") or []),
            }
        )
    for fn in fleet_snap:
        name = str(fn.get("name") or "")
        if not name or name in cfg.remoteNodes:
            continue
        groups.append(
            {
                "node": name,
                "role": "worker",
                "editable": False,
                "enabled": True,
                "online": bool(fn.get("online")),
                "sources": list(fn.get("rules") or []),
            }
        )
    return groups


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
    tunnel_health: dict[str, Any] | None = None,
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

    hub_self_name = cfg.resolved_node_name()
    fleet_snap = node_registry.fleet_snapshot() if node_registry is not None else []
    has_fleet = bool(fleet_snap)

    local_jobs_pool = [{**dict(j), "node": hub_self_name} for j in db.recent_jobs(300)]
    remote_jobs_pool: list[dict[str, Any]] = []
    for fn in fleet_snap:
        fn_name = str(fn["name"])
        for rj in fn.get("recent_jobs") or []:
            if isinstance(rj, dict):
                remote_jobs_pool.append({**dict(rj), "node": str(rj.get("node") or fn_name)})
    dedup_jobs: dict[str, dict[str, Any]] = {}
    for item in local_jobs_pool:
        dedup_jobs[str(item["id"])] = item
    for item in remote_jobs_pool:
        jid = str(item["id"])
        existing = dedup_jobs.get(jid)
        if existing is None:
            dedup_jobs[jid] = item
        else:
            hub_log = str(existing.get("log_path") or "")
            if not hub_log or not Path(hub_log).is_file():
                dedup_jobs[jid] = item
    all_jobs_pool = sorted(
        dedup_jobs.values(),
        key=lambda item: float(item.get("created_at") or 0.0),
        reverse=True,
    )
    recent_jobs = [dict(j) for j in all_jobs_pool[:30]]
    job_by_id = {str(j["id"]): j for j in all_jobs_pool}
    keep_jobs: set[str] = set()
    for j in all_jobs_pool:
        jid = str(j["id"])
        is_active_today = day == today_str and str(j.get("state") or "") in (
            "running",
            "queued",
        )
        if (
            jid in ref_job_ids
            or is_active_today
            or _epoch_local_day(j.get("created_at")) == day
            or _epoch_local_day(j.get("finished_at")) == day
        ):
            cur = jid
            while cur and cur in job_by_id and cur not in keep_jobs:
                keep_jobs.add(cur)
                cur = str(job_by_id[cur].get("parent_job_id") or "")
    day_jobs = [dict(j) for j in all_jobs_pool if str(j["id"]) in keep_jobs]
    for j in recent_jobs:
        if "log_tail" not in j:
            j["log_tail"] = "" if j.get("result") else _tail_text(str(j.get("log_path", "")))
    for j in day_jobs:
        if "log_tail" not in j:
            j["log_tail"] = "" if j.get("result") else _tail_text(str(j.get("log_path", "")))

    local_wfs_pool = [{**dict(w), "node": hub_self_name} for w in db.recent_workflow_runs(60)]
    for w in local_wfs_pool:
        w["steps"] = db.get_workflow_steps(str(w["id"]))
        with contextlib.suppress(ValueError):
            w["events"] = json.loads(w.get("events_json") or "[]")
        w.setdefault("events", [])
    remote_wfs_pool: list[dict[str, Any]] = []
    for fn in fleet_snap:
        fn_name = str(fn["name"])
        for rw in fn.get("recent_workflows") or []:
            if isinstance(rw, dict):
                w_copy = dict(rw)
                w_copy["node"] = str(w_copy.get("node") or fn_name)
                w_copy.setdefault("steps", [])
                w_copy.setdefault("events", [])
                remote_wfs_pool.append(w_copy)
    dedup_wfs: dict[str, dict[str, Any]] = {}
    for w_item in local_wfs_pool:
        dedup_wfs[str(w_item["id"])] = w_item
    for w_item in remote_wfs_pool:
        wid = str(w_item["id"])
        if wid not in dedup_wfs:
            dedup_wfs[wid] = w_item
    all_wfs_pool = sorted(
        dedup_wfs.values(),
        key=lambda item: float(item.get("created_at") or 0.0),
        reverse=True,
    )
    recent_wfs = [dict(w) for w in all_wfs_pool[:20]]
    day_workflows = [
        dict(w)
        for w in all_wfs_pool
        if str(w["id"]) in ref_wf_ids
        or (day == today_str and str(w.get("state") or "") == "running")
        or _epoch_local_day(w.get("created_at")) == day
        or _epoch_local_day(w.get("finished_at")) == day
    ]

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
            if mcfg.is_remote:
                detail["transport"] = "MCP Streamable HTTP"
                detail["command"] = mcfg.url.strip()
            else:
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

    restored_snaps_raw = [
        str(s["id"]) for s in db.recent_snapshots(300) if s.get("restored_at") is not None
    ]
    for fn in fleet_snap:
        for rsid in fn.get("restored_snapshots") or []:
            if isinstance(rsid, str) and rsid:
                restored_snaps_raw.append(rsid)
    restored_snaps = list(dict.fromkeys(restored_snaps_raw))
    online_by_node: dict[str, bool] = {
        hub_self_name: True,
        **{str(n["name"]): bool(n.get("online")) for n in fleet_snap},
    }
    all_workers_online = all(bool(n.get("online")) for n in fleet_snap)
    is_worker_local = node_worker is not None

    path_rules: list[dict[str, Any]] = []
    if is_worker_local:
        for r in db.list_path_rules():
            rp = Path(str(r["path"]))
            zone, _ = fs_guard.classify_path(rp)
            path_rules.append(
                {
                    "scope": hub_self_name,
                    "path": r["path"],
                    "resolved_local": str(rp),
                    "access": r["access"],
                    "note": r.get("note") or "",
                    "updated_at": r.get("updated_at"),
                    "exists": os.path.lexists(rp),
                    "is_dir": rp.is_dir(),
                    "zone": zone.value,
                    "node_online": True,
                }
            )
    else:
        raw_fleet_rules = db.list_fleet_path_rules()
        if not raw_fleet_rules:
            raw_fleet_rules = [{"scope": hub_self_name, **r} for r in db.list_path_rules()]
        for r in raw_fleet_rules:
            scope_val = str(r.get("scope") or "*")
            raw_p = str(r["path"])
            if scope_val == hub_self_name or (scope_val == "*" and not has_fleet):
                rp = fs_guard.expand_portable_path_local(raw_p)
                zone, _ = fs_guard.classify_path(rp)
                exists_local = os.path.lexists(rp)
                is_dir_local = rp.is_dir()
                resolved_local = str(rp)
            else:
                zone, _ = fs_guard._classify_portable_path(raw_p)
                exists_local = True
                is_dir_local = True
                resolved_local = ""
            node_online = (
                all_workers_online
                if scope_val == "*"
                else bool(online_by_node.get(scope_val, False))
            )
            path_rules.append(
                {
                    "scope": scope_val,
                    "path": raw_p,
                    "resolved_local": resolved_local,
                    "access": r["access"],
                    "note": r.get("note") or "",
                    "updated_at": r.get("updated_at"),
                    "exists": exists_local,
                    "is_dir": is_dir_local,
                    "zone": zone.value,
                    "node_online": node_online,
                }
            )
    local_job_ids = {str(j["id"]) for j in local_jobs_pool}
    job_counts = dict(db.count_jobs_by_state())
    for rj in remote_jobs_pool:
        if str(rj.get("id") or "") in local_job_ids:
            continue
        st = str(rj.get("state") or "")
        if st:
            job_counts[st] = job_counts.get(st, 0) + 1
    local_wf_ids = {str(w["id"]) for w in local_wfs_pool}
    wf_counts = dict(db.count_workflows_by_state())
    for rw in remote_wfs_pool:
        if str(rw.get("id") or "") in local_wf_ids:
            continue
        st = str(rw.get("state") or "")
        if st:
            wf_counts[st] = wf_counts.get(st, 0) + 1

    scoped_roots_by_node: dict[str, list[str]] = {}
    if cfg.roots:
        scoped_roots_by_node[hub_self_name] = list(cfg.roots)
    for n in fleet_snap:
        n_roots = [str(r) for r in (n.get("roots") or []) if str(r).strip()]
        if n_roots:
            scoped_roots_by_node[str(n["name"])] = n_roots
    host_rules_groups = _build_host_rules_snapshot(
        cfg,
        hub_self_name=hub_self_name,
        fleet_snap=fleet_snap,
        node_registry=node_registry,
        node_worker=node_worker,
    )
    return {
        "version": __version__,
        "safety_mode": db.get_safety_mode(),
        "hub_self_policy": db.get_hub_self_policy(),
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
        "day_jobs": day_jobs,
        "job_counts": job_counts,
        "workflows": recent_wfs,
        "day_workflows": day_workflows,
        "workflow_counts": wf_counts,
        "audit_entries": audit_entries,
        "audit_total": audit_total,
        "restored_snapshots": restored_snaps,
        "path_rules": path_rules,
        "baseline_rules": fs_guard.describe_default_baseline_rules(),
        "scoped_roots_by_node": scoped_roots_by_node,
        "suggested_paths": _suggested_paths(),
        "shell_commands_logged": cfg.logging.shellCommands,
        "viewer_local": is_local,
        "available_days": avail_days,
        "hub_self_name": hub_self_name,
        "tunnel_health": tunnel_health,
        "host_rules": host_rules_groups,
        "fleet_nodes": [
            {
                **n,
                "mcp_url": (
                    f"{cfg.resolved_public_base_url()}/{cfg.pathSecret}/nodes/{n['name']}/mcp"
                ),
            }
            for n in fleet_snap
        ],
        "hub_link": node_worker.status_dict() if node_worker is not None else None,
        "oauth_grants": db.list_oauth_grants(),
        "self_service": {
            "public_base_url": cfg.resolved_public_base_url(),
            "console_url": cfg.resolved_console_url(),
            "tailnet_only": cfg.console.tailnetOnly,
            "root_mcp_url": f"{cfg.resolved_public_base_url()}/{cfg.pathSecret}/mcp",
            "hub_self_name": cfg.resolved_node_name(),
            "hub_self_mcp_url": (
                f"{cfg.resolved_public_base_url()}/{cfg.pathSecret}"
                f"/nodes/{cfg.resolved_node_name()}/mcp"
            ),
        },
    }


def _compute_state_sig(
    *,
    db: GatewayDB,
    mounts: MountManager,
    audit_total: int,
    latest_ts: str,
    node_registry: NodeRegistry | None = None,
    node_worker: NodeWorker | None = None,
    tunnel_health: dict[str, Any] | None = None,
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
                [
                    (
                        m.get("name"),
                        m.get("status"),
                        m.get("sessionState"),
                        m.get("sessionRevision"),
                        m.get("lastActivityAt"),
                    )
                    for m in (n.get("mount_details") or [])
                ],
                [(j["id"], j.get("state")) for j in (n.get("recent_jobs") or [])[:3]],
                [(w["id"], w.get("state")) for w in (n.get("recent_workflows") or [])[:2]],
            )
            for n in node_registry.fleet_snapshot()
        ]
        if node_registry is not None
        else []
    )
    fleet_rules = db.list_fleet_path_rules()
    pr_sig = (
        len(fleet_rules),
        round(max((float(r.get("updated_at") or 0.0) for r in fleet_rules), default=0.0), 3),
        len(db.list_path_rules()),
    )
    link_connected = bool(node_worker.connected) if node_worker is not None else None
    tunnel_sig = (
        {
            "state": tunnel_health.get("state"),
            "ok": tunnel_health.get("ok"),
            "restarts": tunnel_health.get("restarts"),
            "lastRestartAt": tunnel_health.get("lastRestartAt"),
            "lastError": tunnel_health.get("lastError"),
        }
        if isinstance(tunnel_health, dict)
        else None
    )
    blob = json.dumps(
        {
            "mode": db.get_safety_mode(),
            "hub_self": db.get_hub_self_policy()["effective_mode"],
            "mounts": [
                {k: v for k, v in m.items() if k != "releaseInSeconds"} for m in mounts.statuses()
            ],
            "jc": db.count_jobs_by_state(),
            "wc": db.count_workflows_by_state(),
            "jt": [(r["id"], r["state"], r.get("finished_at")) for r in j_top],
            "wt": [(r["id"], r["state"], r.get("finished_at")) for r in w_top],
            "at": audit_total,
            "lts": latest_ts,
            "pr": pr_sig,
            "oa": db.oauth_summary(),
            "fleet": fleet,
            "link": link_connected,
            "tunnel": tunnel_sig,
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
    hub_self_name: str = "",
    lang: str = "zh",
    mounts: MountManager | None = None,
    notify_tools_changed: Callable[[], Awaitable[None]] | None = None,
    cfg: Config | None = None,
) -> tuple[str, str]:
    zh = lang != "en"
    get_f = form.get

    def now_iso() -> str:
        return datetime.now().astimezone().isoformat(timespec="milliseconds")

    if action == "release_gui":
        target = str(get_f("node_name") or "").strip()
        revision = str(get_f("session_revision") or "").strip()
        if not revision:
            return "", "GUI session state missing; refresh and retry"
        if target and target != hub_self_name:
            if node_registry is None:
                return "", "Node unavailable"
            res = await node_registry.control_remote_task(
                target, "release_gui", revision, timeout=125.0
            )
        elif mounts is not None:
            res = await mounts.release("gui", expected_revision=revision)
        else:
            return "", "GUI mount unavailable"
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "actor": "console",
                    "client": "控制台",
                    "tool": "gui.js_reset",
                    "args": {"node": target},
                    "ok": bool(res.get("ok")),
                    "duration_ms": 0.0,
                },
            )
        if res.get("ok"):
            return ("已释放 GUI 会话" if zh else "GUI session released"), ""
        return "", str(res.get("error") or "GUI release failed")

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
                    "actor": "console",
                    "client": "控制台",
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

    def _find_remote_task_node(kind: str, tid: str) -> str:
        if node_registry is None or not tid:
            return ""
        field_name = "recent_jobs" if kind == "job" else "recent_workflows"
        for fn in node_registry.fleet_snapshot():
            if not fn.get("online"):
                continue
            for item in fn.get(field_name) or []:
                if isinstance(item, dict) and str(item.get("id") or "") == tid:
                    return str(fn["name"])
        return ""

    if action == "resume_workflow":
        wf_id = str(get_f("workflow_id") or "")
        target_node = str(get_f("node") or "").strip()
        if target_node and target_node != hub_self_name and node_registry is not None:
            res = await node_registry.control_remote_task(target_node, "resume_workflow", wf_id)
        else:
            res = await workflow_manager.run(resume_id=wf_id, wait_seconds=3.0)
            if not res.get("ok") and node_registry is not None:
                remote_node = _find_remote_task_node("workflow", wf_id)
                if remote_node:
                    res = await node_registry.control_remote_task(
                        remote_node, "resume_workflow", wf_id
                    )
        if res.get("ok"):
            lbl = "已从断点恢复工作流" if zh else "Resumed workflow"
            return f"{lbl} {wf_id} ({res.get('state', 'running')})", ""
        return "", str(res.get("error") or ("恢复工作流失败" if zh else "workflow resume failed"))

    if action == "cancel_workflow":
        wf_id = str(get_f("workflow_id") or "")
        target_node = str(get_f("node") or "").strip()
        if target_node and target_node != hub_self_name and node_registry is not None:
            res = await node_registry.control_remote_task(target_node, "cancel_workflow", wf_id)
        else:
            res = await workflow_manager.cancel(wf_id)
            if not res.get("ok") and node_registry is not None:
                remote_node = _find_remote_task_node("workflow", wf_id)
                if remote_node:
                    res = await node_registry.control_remote_task(
                        remote_node, "cancel_workflow", wf_id
                    )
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
        target_node = str(get_f("node") or "").strip()
        if target_node and target_node != hub_self_name and node_registry is not None:
            res = await node_registry.control_remote_task(target_node, "cancel_job", job_id)
        else:
            res = await anyio.to_thread.run_sync(job_manager.cancel, job_id)
            if not res.get("ok") and node_registry is not None:
                remote_node = _find_remote_task_node("job", job_id)
                if remote_node:
                    res = await node_registry.control_remote_task(remote_node, "cancel_job", job_id)
        if res.get("ok"):
            lbl = "已取消作业" if zh else "Cancelled job"
            return f"{lbl} {job_id} ({res.get('state', 'cancelled')})", ""
        return "", str(res.get("error") or ("取消作业失败" if zh else "job cancel failed"))

    if action == "undo_snapshot":
        sid = str(get_f("snapshot_id") or "").strip()
        if snapshots is None or not sid:
            return "", "缺少快照编号。" if zh else "Missing snapshot_id."
        res = await anyio.to_thread.run_sync(lambda: snapshots.restore(snapshot_id=sid))
        if (
            not res.get("ok")
            and "not found" in str(res.get("error") or "").lower()
            and node_registry is not None
        ):
            remote = await node_registry.restore_snapshot_across_fleet(sid)
            if remote is not None:
                res = remote
        if res.get("ok"):
            node_sfx = f" [{res['node']}]" if res.get("node") else ""
            lbl = "已还原快照" if zh else "Restored snapshot"
            return f"{lbl} {sid}{node_sfx} -> {res.get('path')}", ""
        return "", str(res.get("error") or ("还原失败" if zh else "snapshot restore failed"))

    if action == "upsert_path_rule":
        raw_path = str(get_f("path") or "").strip()
        access = str(get_f("access") or "").strip()
        note = str(get_f("note") or "").strip()
        raw_scope = str(get_f("scope") or "").strip()
        has_fleet = await anyio.to_thread.run_sync(db.has_hub_nodes)
        effective_scope = raw_scope or ("*" if has_fleet else (hub_self_name or "local"))
        spec, err = fs_guard.validate_fleet_path_rule(
            effective_scope, raw_path, access, note, hub_self_name=hub_self_name
        )
        if spec is None:
            if record_audit_fn is not None:
                await anyio.to_thread.run_sync(
                    record_audit_fn,
                    {
                        "ts": now_iso(),
                        "actor": "console",
                        "client": "控制台",
                        "tool": "console.path_rule_set",
                        "args": {
                            "scope": effective_scope,
                            "path": raw_path,
                            "access": access,
                            "note": note,
                        },
                        "ok": False,
                        "error": err or "invalid path rule",
                        "duration_ms": 0.0,
                    },
                )
            return "", err or ("目录规则无效。" if zh else "Invalid path rule.")

        def _save_and_compile() -> None:
            db.upsert_fleet_path_rule(spec["scope"], spec["path"], spec["access"], spec["note"])
            if hub_self_name:
                fs_guard.sync_hub_local_path_rules(db, hub_self_name)
            else:
                db.upsert_path_rule(spec["path"], spec["access"], spec["note"])

        await anyio.to_thread.run_sync(_save_and_compile)
        pushed = 0
        if node_registry is not None:
            if spec["scope"] == "*":
                pushed = await node_registry.push_path_rules(target_node=None)
            elif spec["scope"] != hub_self_name:
                pushed = await node_registry.push_path_rules(target_node=spec["scope"])
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "actor": "console",
                    "client": "控制台",
                    "tool": "console.path_rule_set",
                    "args": {
                        "scope": spec["scope"],
                        "path": spec["path"],
                        "access": spec["access"],
                        "note": spec["note"],
                        "pushed_nodes": pushed,
                    },
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        scope_disp = ("全部设备" if zh else "all") if spec["scope"] == "*" else spec["scope"]
        sync_suffix = (
            f" · 已推送 {pushed} 台在线节点"
            if (zh and pushed > 0)
            else (f" · pushed to {pushed} node(s)" if pushed > 0 else "")
        )
        lbl = "已保存目录权限" if zh else "Saved directory rule"
        return f"{lbl} [{scope_disp}]: {spec['path']} ({spec['access']}){sync_suffix}", ""

    if action == "delete_path_rule":
        raw_path = str(get_f("path") or "").strip()
        raw_scope = str(get_f("scope") or "").strip()
        if not raw_path:
            return "", "缺少目录路径。" if zh else "Missing path."

        def _delete_and_compile() -> int:
            removed = db.delete_fleet_path_rule(raw_path, scope=raw_scope or None)
            if removed == 0:
                norm_local = str(
                    fs_guard.resolve_target_path(raw_path, base=Path.home(), follow_leaf=True)
                )
                if norm_local != raw_path:
                    removed = db.delete_fleet_path_rule(norm_local, scope=raw_scope or None)
                if removed == 0:
                    portable = fs_guard._to_portable_home_path(Path(norm_local))
                    if portable and portable != raw_path:
                        removed = db.delete_fleet_path_rule(portable, scope=raw_scope or None)
            if hub_self_name:
                fs_guard.sync_hub_local_path_rules(db, hub_self_name)
            if removed == 0:
                if db.delete_path_rule(raw_path):
                    removed = 1
                else:
                    norm_local = str(
                        fs_guard.resolve_target_path(raw_path, base=Path.home(), follow_leaf=True)
                    )
                    if norm_local != raw_path and db.delete_path_rule(norm_local):
                        removed = 1
            return removed

        removed = await anyio.to_thread.run_sync(_delete_and_compile)
        if removed > 0 and node_registry is not None:
            if not raw_scope or raw_scope == "*":
                await node_registry.push_path_rules(target_node=None)
            elif raw_scope != hub_self_name:
                await node_registry.push_path_rules(target_node=raw_scope)
        deleted = removed > 0
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "actor": "console",
                    "client": "控制台",
                    "tool": "console.path_rule_delete",
                    "args": {"scope": raw_scope or "*", "path": raw_path},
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
        if hub_self_name and node_name == hub_self_name:
            updated = await anyio.to_thread.run_sync(db.set_hub_self_mode, hub_mode)
        else:
            updated = await anyio.to_thread.run_sync(db.set_hub_node_mode, node_name, hub_mode)
        if updated is None:
            return "", f"{'未知节点' if zh else 'Unknown node'}: {node_name}"
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "actor": "console",
                    "client": "控制台",
                    "tool": "console.node_mode_set",
                    "args": {"node": node_name, "hub_mode": hub_mode},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        lbl = "已切换设备权限档位" if zh else "Updated device mode"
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
        if hub_self_name and node_name == hub_self_name:
            updated = await anyio.to_thread.run_sync(
                lambda: db.set_hub_self_lease(lease_mode=lease_mode, ttl_seconds=ttl)
            )
        else:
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
                    "actor": "console",
                    "client": "控制台",
                    "tool": "console.node_lease_unlock",
                    "args": {"node": node_name, "lease_mode": lease_mode, "ttl_seconds": ttl},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        mins = max(1, round(ttl / 60))
        msg = (
            f"已临时解锁设备 {node_name} ({lease_mode}，{mins} 分钟后自动恢复默认档位)"
            if zh
            else f"Temporarily unlocked {node_name} ({lease_mode} for {mins}m)"
        )
        return msg, ""

    if action == "clear_node_lease":
        node_name = str(get_f("node_name") or "").strip()
        if hub_self_name and node_name == hub_self_name:
            cleared = await anyio.to_thread.run_sync(db.clear_hub_self_lease)
        else:
            cleared = await anyio.to_thread.run_sync(db.clear_hub_node_lease, node_name)
        if not cleared:
            return "", f"{'未知节点' if zh else 'Unknown node'}: {node_name}"
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "actor": "console",
                    "client": "控制台",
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
                    "actor": "console",
                    "client": "控制台",
                    "tool": "console.node_delete",
                    "args": {"node": node_name},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        return f"{'已移除节点' if zh else 'Removed node'}: {node_name}", ""

    if action == "rename_oauth_client":
        cid = str(get_f("client_id") or "").strip()
        label = str(get_f("custom_label") or "").strip()
        if not cid:
            return "", "缺少客户端 ID。" if zh else "Missing client_id."
        resolved = await anyio.to_thread.run_sync(db.set_oauth_client_label, cid, label)
        if not resolved:
            return "", "未找到该客户端记录。" if zh else "Client not found."
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "actor": "console",
                    "client": "控制台",
                    "tool": "console.oauth_client_rename",
                    "args": {"client_id": cid[:16], "label": resolved},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        msg = f"已更新客户端名称为 {resolved}" if zh else f"Updated client alias to {resolved}"
        return msg, ""

    if action == "update_oauth_client_grants":
        cid = str(get_f("client_id") or "").strip()
        cname = str(get_f("client_name") or cid[:12]).strip()
        if not cid:
            return "", "缺少客户端 ID。" if zh else "Missing client_id."
        known_nodes: set[str] = set()
        if hub_self_name:
            known_nodes.add(hub_self_name)
        if node_registry is not None:
            for fn in node_registry.fleet_snapshot():
                if fn_name := str(fn.get("name") or "").strip():
                    known_nodes.add(fn_name)
        new_grants: dict[str, str] = {}
        prefix = "grant_node_"
        raw_items = form.multi_items() if hasattr(form, "multi_items") else form.items()
        for k, v in raw_items:
            key_str = str(k)
            if not key_str.startswith(prefix):
                continue
            node_name = key_str[len(prefix) :].strip()
            mode = str(v or "").strip().lower()
            if not node_name or (known_nodes and node_name not in known_nodes):
                continue
            if mode in ("normal", "read_only"):
                new_grants[node_name] = mode
        updated = await anyio.to_thread.run_sync(
            db.update_oauth_client_node_grants, cid, new_grants
        )
        if updated <= 0:
            return "", (
                "未找到该客户端的活跃令牌。" if zh else "No active tokens found for this client."
            )
        if notify_tools_changed is not None:
            with contextlib.suppress(Exception):
                await notify_tools_changed()
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "actor": "console",
                    "client": "控制台",
                    "tool": "console.oauth_client_grants_update",
                    "args": {
                        "client_id": cid[:16],
                        "client_name": cname,
                        "grants": new_grants,
                        "updated_tokens": updated,
                    },
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        if new_grants:
            summary = ", ".join(
                f"{n}({'只读' if m == 'read_only' else '读写'})" if zh else f"{n}:{m}"
                for n, m in sorted(new_grants.items())
            )
        else:
            summary = "无授权设备" if zh else "none"
        msg = (
            f"已更新客户端 {cname} 的设备权限：{summary}（{updated} 条令牌生效）"
            if zh
            else f"Updated device grants for {cname}: {summary} ({updated} token(s))"
        )
        return msg, ""

    if action == "revoke_oauth_client":
        cid = str(get_f("client_id") or "").strip()
        cname = str(get_f("client_name") or cid[:12]).strip()
        if not cid:
            return "", "缺少客户端 ID。" if zh else "Missing client_id."
        removed = await anyio.to_thread.run_sync(db.revoke_oauth_client, cid)
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "actor": "console",
                    "client": "控制台",
                    "tool": "console.oauth_client_revoke",
                    "args": {"client_id": cid[:16], "client_name": cname, "revoked": removed},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        msg = (
            f"已吊销客户端 {cname} 的授权令牌 ({removed} 条记录)"
            if zh
            else f"Revoked client {cname} ({removed} token records)"
        )
        return msg, ""

    if action == "revoke_all_oauth":
        removed = await anyio.to_thread.run_sync(db.revoke_all_oauth_tokens)
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "actor": "console",
                    "client": "控制台",
                    "tool": "console.oauth_revoke_all",
                    "args": {"revoked": removed},
                    "ok": True,
                    "duration_ms": 0.0,
                },
            )
        msg = (
            f"已吊销全部已签发的客户端令牌 ({removed} 条记录)"
            if zh
            else f"Revoked all OAuth tokens ({removed} records)"
        )
        return msg, ""

    if action == "save_host_rule":
        target_node = str(get_f("rule_node") or "").strip()
        selector = str(get_f("rule_file") or "").strip()
        content = str(get_f("content") or "")
        if cfg is None:
            return "", ("节点规则编辑不可用。" if zh else "Host rule editing is unavailable.")

        allowed_raw: list[str] = []
        if target_node == hub_self_name:
            allowed_raw = [*cfg.resolved_rules_files(), *(str(p) for p in cfg.rulesFiles)]
        elif (node_cfg := cfg.remoteNodes.get(target_node)) is not None:
            allowed_raw = [str(p) for p in node_cfg.rulesFiles if str(p).strip()]
        else:
            return "", (
                "该节点的规则由节点本机维护，请在对应机器的本机控制台或仓库中编辑。"
                if zh
                else "Rules for this worker node are managed on that machine itself."
            )
        matched: Path | None = None
        for raw in allowed_raw:
            expanded = os.path.expanduser(raw)
            if selector in (raw, expanded, Path(expanded).name):
                matched = Path(expanded)
                break
        if matched is None:
            return "", (
                "规则文件不在该节点的 rulesFiles 配置中，已拒绝写入。"
                if zh
                else "Rule file is not configured in rulesFiles for this node; refusing to write."
            )

        def _write_rule() -> tuple[bool, str, int, str]:
            try:
                path = matched
                if path.is_symlink():
                    path = path.resolve()
                raw_bytes = content.encode("utf-8")
                digest = hashlib.sha256(raw_bytes).hexdigest()
                mode: int | None = None
                with contextlib.suppress(OSError):
                    mode = path.stat().st_mode & 0o777
                atomic_write(path, content, mode=mode)
                return True, "", len(raw_bytes), digest
            except OSError as exc:
                return False, f"{type(exc).__name__}: {exc}", 0, ""

        saved, save_err, saved_bytes, saved_sha = await anyio.to_thread.run_sync(_write_rule)
        if record_audit_fn is not None:
            await anyio.to_thread.run_sync(
                record_audit_fn,
                {
                    "ts": now_iso(),
                    "actor": "console",
                    "client": "控制台",
                    "tool": "console.host_rule_save",
                    "args": {
                        "node": target_node,
                        "file": selector,
                        "bytes": saved_bytes,
                        "sha256": saved_sha,
                    },
                    "ok": saved,
                    **({"error": save_err} if save_err else {}),
                    "duration_ms": 0.0,
                },
            )
        if saved:
            msg = (
                f"已保存节点规则：{target_node} · {Path(selector).name}（{saved_bytes} 字节）"
                if zh
                else f"Saved host rule: {target_node} · {Path(selector).name} ({saved_bytes} bytes)"
            )
            return msg, ""
        return "", (
            f"保存节点规则失败：{save_err}" if zh else f"Failed to save host rule: {save_err}"
        )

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
    tunnel_monitor: Any | None = None,
) -> Callable[[Request], bool]:
    """Register `/` (Tailnet/local root Console) and `/<pathSecret>/audit` routes."""

    def _tunnel_health() -> dict[str, Any] | None:
        return tunnel_monitor.snapshot() if tunnel_monitor is not None else None

    fallback_key = secrets.token_bytes(32)
    path_secret = cfg.pathSecret
    audit_path = f"/{path_secret}/audit"
    base_url = cfg.resolved_public_base_url()
    console_url = cfg.console.url.rstrip("/")
    extra_origins = (console_url,) if console_url else ()
    no_index_hdrs = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}

    def _plane_allowed(request: Request) -> bool:
        return auth.is_control_plane_request(
            request,
            tailnet_only=cfg.console.tailnetOnly,
            console_url=console_url,
            tls_port=cfg.console.tlsPort,
        )

    def login_page(lang: str, error: str | None = None) -> str:
        zh = lang != "en"
        title = "DeviceGateway 总控台" if zh else "DeviceGateway Console"
        net_note = (
            "（仅限 Tailscale 内网访问）"
            if (zh and cfg.console.tailnetOnly)
            else (" (Tailscale-only)" if cfg.console.tailnetOnly else "")
        )
        intro = (
            f"请输入 Owner 密码或 <code>dg pair</code> 配对码{net_note}，"
            "管理多机节点、AI 连接器、权限策略与审计时间线。"
            if zh
            else (
                f"Enter the Owner password or a <code>dg pair</code> code{net_note} "
                "to manage fleet nodes, MCP connectors, and audit logs."
            )
        )
        badge = (
            ("Tailnet 总控台" if zh else "Tailnet Console")
            if cfg.console.tailnetOnly
            else ("主人控制台" if zh else "Owner Console")
        )
        return auth.render_login_card(
            title,
            intro,
            button="解锁进入" if zh else "Unlock",
            error=error,
            badge=badge,
            lang=lang,
        )

    def _is_authenticated(request: Request) -> bool:
        if not _plane_allowed(request):
            return False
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
            samesite="lax",
            path="/",
            secure=request.url.scheme == "https",
        )
        # Clear any legacy path-scoped cookie so logout/rotation stays clean.
        if request.url.path.startswith(audit_path):
            resp.delete_cookie(auth.COOKIE_NAME, path=audit_path)

    async def _serve_static(request: Request) -> Response:
        if not _plane_allowed(request):
            return Response("not found", status_code=404)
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
            headers={
                "ETag": quoted_etag,
                "Cache-Control": cache,
                "X-Robots-Tag": "noindex, nofollow",
            },
        )

    async def _serve_console_view(request: Request, *, mount_prefix: str) -> Response:
        if not _plane_allowed(request):
            return Response("not found", status_code=404)
        lang = auth.resolve_lang(request)
        zh = lang != "en"
        entry_path = mount_prefix or "/"
        local_static_base = f"{mount_prefix}/static" if mount_prefix else "/static"

        if (
            request.method == "GET"
            and (unlock := request.query_params.get("unlock", "").strip())
            and provider is not None
            and (
                auth.is_local_request(request)
                or (cfg.console.tailnetOnly and _plane_allowed(request))
            )
        ):
            consumed = await anyio.to_thread.run_sync(db.consume_pairing_code, unlock)
            if consumed:
                resp = RedirectResponse(entry_path, status_code=303)
                _attach_session_cookie(resp, request)
                return resp

        if request.method == "POST":
            if auth.is_cross_origin(request, base_url, extra_origins=extra_origins):
                err = "已拒绝跨站请求。" if zh else "Cross-origin request rejected."
                return HTMLResponse(login_page(lang, err), status_code=403, headers=no_index_hdrs)
            form = await request.form()
            action = str(form.get("action") or "")
            today_str = datetime.now().astimezone().strftime("%Y-%m-%d")
            url_day_raw = str(request.query_params.get("day") or "").strip()
            form_day_raw = str(form.get("day") or "").strip()
            q: dict[str, str] = {}
            if "lang" in request.query_params:
                q["lang"] = lang

            def _redir_target(params: dict[str, str]) -> str:
                return f"{entry_path}?{urlencode(params)}" if params else entry_path

            if action == "logout":
                resp = RedirectResponse(_redir_target(q), status_code=303)
                resp.delete_cookie(auth.COOKIE_NAME, path="/")
                resp.delete_cookie(auth.COOKIE_NAME, path=audit_path)
                return resp

            if not action:
                if _DAY_RE.match(url_day_raw) and url_day_raw != today_str:
                    q["day"] = url_day_raw
                if provider is None:
                    return RedirectResponse(_redir_target(q), status_code=303)
                password = str(form.get("password") or "")
                ok, status, err = await auth.verify_post_owner(request, provider, password, lang)
                if not ok:
                    return HTMLResponse(
                        login_page(lang, err), status_code=status, headers=no_index_hdrs
                    )
                resp = RedirectResponse(_redir_target(q), status_code=303)
                _attach_session_cookie(resp, request)
                return resp

            if not _is_authenticated(request):
                err = "会话已过期，请重新解锁。" if zh else "Session expired. Unlock again."
                return HTMLResponse(login_page(lang, err), status_code=401, headers=no_index_hdrs)
            flash_ok, flash_err = await handle_console_action(
                action=action,
                form=form,
                db=db,
                job_manager=job_manager,
                workflow_manager=workflow_manager,
                snapshots=snapshots,
                record_audit_fn=record_audit_fn,
                node_registry=node_registry,
                hub_self_name=cfg.resolved_node_name(),
                lang=lang,
                mounts=mounts,
                notify_tools_changed=getattr(server, "notify_tools_changed", None),
                cfg=cfg,
            )
            view = str(form.get("view") or "").strip()
            if view:
                q["view"] = view
            cand_day = form_day_raw or url_day_raw
            if (
                _DAY_RE.match(cand_day)
                and cand_day != today_str
                and (view in ("sessions", "audit") or action == "undo_snapshot")
            ):
                q["day"] = cand_day
            if flash_ok:
                q["msg"] = flash_ok
            if flash_err:
                q["err"] = flash_err
            return RedirectResponse(_redir_target(q), status_code=303)

        if not _is_authenticated(request):
            resp = HTMLResponse(login_page(lang), headers=no_index_hdrs)
            return auth.maybe_set_lang_cookie(resp, request, lang)

        day = _safe_day(request.query_params.get("day"))
        raw_limit = request.query_params.get("limit")
        try:
            audit_limit = max(50, min(5000, int(raw_limit))) if raw_limit else 500
        except ValueError:
            audit_limit = 500

        is_local = auth.is_local_request(request) or (
            cfg.console.tailnetOnly and _plane_allowed(request)
        )
        tunnel_health = _tunnel_health()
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
                tunnel_health=tunnel_health,
            )
        )
        registered = await list_tools_fn()
        hub_self_name = str(snapshot.get("hub_self_name") or cfg.resolved_node_name())
        hub_tools = [
            {
                "name": t.name,
                "title": t.title or t.name,
                "native": not mounts.owns_tool(t.name),
                "read_only": bool(t.annotations and t.annotations.read_only_hint),
                "nodes": [hub_self_name],
            }
            for t in registered
        ]
        snapshot["hub_tools_count"] = len(hub_tools)
        fleet_nodes = list(snapshot.get("fleet_nodes") or [])
        if fleet_nodes:
            base_native_tools = [
                {
                    "name": t["name"],
                    "title": t["title"],
                    "native": True,
                    "read_only": t["read_only"],
                }
                for t in hub_tools
                if t["native"]
            ]
            cap_profiles: list[dict[str, Any]] = [
                {
                    "name": hub_self_name,
                    "role": "hub",
                    "online": True,
                    "tools": [
                        {
                            "name": t["name"],
                            "title": t["title"],
                            "native": t["native"],
                            "read_only": t["read_only"],
                            "nodes": [hub_self_name],
                        }
                        for t in hub_tools
                    ],
                    "mount_details": list(snapshot.get("mount_details") or []),
                    "installed_adapters": [
                        str(a["name"])
                        for a in (snapshot.get("adapters") or [])
                        if a.get("installed")
                    ],
                    "skills_count": len(snapshot.get("skills") or []),
                    "profiles_count": len(snapshot.get("profiles") or []),
                    "jobs_max": int(snapshot.get("jobs_max") or 2),
                    "roots": list(cfg.roots),
                }
            ]
            for fn in fleet_nodes:
                fn_name = str(fn["name"])
                fn_mounts = [
                    dict(m) for m in (fn.get("mount_details") or []) if isinstance(m, dict)
                ]
                fn_mprefixes = tuple(
                    f"{m['name']}."
                    for m in fn_mounts
                    if isinstance(m.get("name"), str) and m["name"]
                )
                raw_ts = fn.get("tools_summary") or []
                if raw_ts:
                    fn_tools = [
                        {
                            "name": str(item["name"]),
                            "title": str(item.get("title") or item["name"]),
                            "native": not str(item["name"]).startswith(fn_mprefixes),
                            "read_only": bool(item.get("read_only")),
                            "nodes": [fn_name],
                        }
                        for item in raw_ts
                        if isinstance(item, dict) and item.get("name")
                    ]
                else:
                    fn_tools = [{**bt, "nodes": [fn_name]} for bt in base_native_tools]
                cap_profiles.append(
                    {
                        "name": fn_name,
                        "role": "node",
                        "online": bool(fn.get("online")),
                        "tools": fn_tools,
                        "mount_details": fn_mounts,
                        "installed_adapters": list(fn.get("installed_adapters") or []),
                        "skills_count": len(fn.get("skills") or []),
                        "profiles_count": int(fn.get("profiles_count") or 0),
                        "jobs_max": int(fn.get("jobs_max") or 2),
                        "roots": list(fn.get("roots") or []),
                    }
                )
            merged_tools: dict[str, dict[str, Any]] = {}
            for prof in cap_profiles:
                pname = str(prof["name"])
                for t_item in prof["tools"]:
                    tname = str(t_item["name"])
                    if tname not in merged_tools:
                        merged_tools[tname] = {
                            "name": tname,
                            "title": t_item["title"],
                            "native": bool(t_item["native"]),
                            "read_only": bool(t_item["read_only"]),
                            "nodes": [pname],
                        }
                    else:
                        if pname not in merged_tools[tname]["nodes"]:
                            merged_tools[tname]["nodes"].append(pname)
                        if not t_item["native"]:
                            merged_tools[tname]["native"] = False
            snapshot["capability_profiles"] = cap_profiles
            snapshot["tools"] = list(merged_tools.values())
        else:
            snapshot["tools"] = hub_tools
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
                tunnel_health=tunnel_health,
            )
        )
        html = render_audit_dashboard(
            snapshot,
            day=day,
            show_logout=provider is not None,
            flash_ok=request.query_params.get("msg", ""),
            flash_err=request.query_params.get("err", ""),
            lang=lang,
            static_base=local_static_base,
            state_sig=sig,
        )
        resp = HTMLResponse(html, headers=no_index_hdrs)
        return auth.maybe_set_lang_cookie(resp, request, lang)

    async def _serve_state_api(request: Request) -> Response:
        if not _plane_allowed(request):
            return Response("not found", status_code=404)
        if not _is_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        day = _safe_day(request.query_params.get("day"))

        def _collect() -> dict[str, Any]:
            recent, total = read_audit_fn(paths.audit_dir(), day, 1)
            latest_ts = str(recent[0].get("ts") or "") if recent else ""
            tunnel_health = _tunnel_health()
            sig = _compute_state_sig(
                db=db,
                mounts=mounts,
                audit_total=total,
                latest_ts=latest_ts,
                node_registry=node_registry,
                node_worker=node_worker,
                tunnel_health=tunnel_health,
            )
            online_nodes = node_registry.live_names() if node_registry is not None else []
            return {
                "ok": True,
                "sig": sig,
                "safetyMode": db.get_safety_mode(),
                "auditTotal": total,
                "jobs": job_manager.summary_counts(),
                "workflows": workflow_manager.summary_counts(),
                "onlineNodes": online_nodes,
                "tunnelHealth": tunnel_health,
            }

        data = await anyio.to_thread.run_sync(_collect)
        return JSONResponse(data, headers=no_index_hdrs)

    async def _serve_diff_api(request: Request) -> Response:
        if not _plane_allowed(request):
            return Response("not found", status_code=404)
        if not _is_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        if snapshots is None:
            return JSONResponse({"ok": False, "error": "unavailable"}, status_code=501)
        sid = str(request.query_params.get("snapshot_id") or "").strip()
        res = await anyio.to_thread.run_sync(lambda: snapshots.diff(snapshot_id=sid))
        if (
            not res.get("ok")
            and "not found" in str(res.get("error") or "").lower()
            and node_registry is not None
        ):
            remote = await node_registry.diff_snapshot_across_fleet(sid)
            if remote is not None:
                res = remote
        return JSONResponse(res, headers=no_index_hdrs)

    async def _serve_check_path_api(request: Request) -> Response:
        if not _plane_allowed(request):
            return Response("not found", status_code=404)
        if not _is_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        raw = str(request.query_params.get("path") or "")
        target_node = str(request.query_params.get("node") or "").strip()
        hub_self_name = cfg.resolved_node_name()

        async def _eval_single(node_name: str) -> tuple[dict[str, Any], int]:
            if not node_name or node_name == hub_self_name:
                res = await anyio.to_thread.run_sync(fs_guard.evaluate_path_access, cfg, raw)
                if res.get("ok"):
                    res = {
                        **res,
                        "node": hub_self_name,
                        "online": True,
                        "offline_estimate": False,
                    }
                return res, 200
            if node_registry is not None and node_registry.is_online(node_name):
                live_res = await node_registry.check_remote_path(node_name, raw)
                if live_res is not None:
                    return live_res, 200
            exists = await anyio.to_thread.run_sync(db.get_hub_node, node_name)
            if exists is None:
                return {"ok": False, "error": f"unknown node: {node_name}"}, 404
            specs = await anyio.to_thread.run_sync(db.effective_fleet_rules_for_node, node_name)
            est = fs_guard.evaluate_offline_node_path(raw, specs, node_name=node_name)
            return est, 200

        if target_node == "*":
            fleet_names = (
                [str(n["name"]) for n in node_registry.fleet_snapshot()]
                if node_registry is not None
                else []
            )
            all_targets = [hub_self_name, *fleet_names]
            pairs = await asyncio.gather(*(_eval_single(nm) for nm in all_targets))
            results = [item for item, _ in pairs]
            if not raw.strip():
                first_err = next((r for r in results if not r.get("ok")), None)
                if first_err is not None:
                    return JSONResponse(first_err, headers=no_index_hdrs)
            return JSONResponse(
                {"ok": True, "multi": True, "path": raw, "results": results},
                headers=no_index_hdrs,
            )

        res, status = await _eval_single(target_node)
        return JSONResponse(res, status_code=status, headers=no_index_hdrs)

    async def _serve_self_service_api(request: Request) -> Response:
        if not _plane_allowed(request):
            return Response("not found", status_code=404)
        if auth.is_cross_origin(request, base_url, extra_origins=extra_origins):
            return JSONResponse({"ok": False, "error": "cross-origin rejected"}, status_code=403)
        if not _is_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "expected JSON object"}, status_code=400)

        act = str(body.get("action") or "").strip()
        now_str = datetime.now().astimezone().isoformat(timespec="milliseconds")

        if act == "issue_node_enroll":
            node_name = str(body.get("node_name") or "").strip()
            hub_mode = str(body.get("hub_mode") or "read_only").strip().lower()
            max_mode = str(body.get("max_mode") or "normal").strip().lower()
            if max_mode not in ("normal", "read_only"):
                max_mode = "normal"
            try:
                ttl_sec = max(60, min(86400, int(body.get("ttl_seconds") or 600)))
            except (TypeError, ValueError):
                ttl_sec = 600
            try:
                issued = await anyio.to_thread.run_sync(
                    lambda: db.issue_node_enrollment(
                        node_name, hub_mode=hub_mode, ttl_seconds=ttl_sec
                    )
                )
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

            if record_audit_fn is not None:
                await anyio.to_thread.run_sync(
                    record_audit_fn,
                    {
                        "ts": now_str,
                        "tool": "console.node_token_issue",
                        "args": {
                            "node": issued["node_name"],
                            "hub_mode": hub_mode,
                            "max_mode": max_mode,
                            "ttl_seconds": issued["ttl_seconds"],
                        },
                        "ok": True,
                        "duration_ms": 0.0,
                    },
                )
            code = str(issued["code"])
            nname = str(issued["node_name"])
            hub_target = f"{base_url}/{path_secret}"
            join_cmd = (
                f"dg join {hub_target} --name {nname} --token {code} --max-mode {max_mode} && dg up"
            )
            mise_cmd = f'mise use -g "pipx:ymqy/device-gateway@latest" && {join_cmd}'
            uv_cmd = (
                "uv tool install --upgrade git+https://github.com/ymqy/device-gateway && "
                + join_cmd
            )
            return JSONResponse(
                {
                    "ok": True,
                    "node_name": nname,
                    "hub_mode": hub_mode,
                    "max_mode": max_mode,
                    "code": code,
                    "ttl_seconds": issued["ttl_seconds"],
                    "expires_at": issued["expires_at"],
                    "isolated_mcp_url": f"{base_url}/{path_secret}/nodes/{nname}/mcp",
                    "mise_install_cmd": mise_cmd,
                    "uv_install_cmd": uv_cmd,
                    "join_only_cmd": join_cmd,
                },
                headers=no_index_hdrs,
            )

        if act == "issue_pair_code":
            try:
                ttl_sec = max(30, min(600, int(body.get("ttl_seconds") or 90)))
            except (TypeError, ValueError):
                ttl_sec = 90
            issued = await anyio.to_thread.run_sync(
                lambda: db.issue_pairing_code(ttl_seconds=ttl_sec)
            )
            if record_audit_fn is not None:
                await anyio.to_thread.run_sync(
                    record_audit_fn,
                    {
                        "ts": now_str,
                        "tool": "console.pair_code_issue",
                        "args": {"ttl_seconds": issued["ttl_seconds"]},
                        "ok": True,
                        "duration_ms": 0.0,
                    },
                )
            return JSONResponse({"ok": True, **issued}, headers=no_index_hdrs)

        if act == "change_owner_password":
            cur_pw = str(body.get("current_password") or "")
            new_pw = str(body.get("new_password") or "").strip()
            if len(new_pw) < 10:
                return JSONResponse(
                    {"ok": False, "error": "New password must be at least 10 characters."},
                    status_code=400,
                )
            if provider is not None:
                lang = auth.resolve_lang(request)
                ok_pw, st_code, err_msg = await auth.verify_post_owner(
                    request, provider, cur_pw, lang
                )
                if not ok_pw:
                    return JSONResponse({"ok": False, "error": err_msg}, status_code=st_code)
            await anyio.to_thread.run_sync(auth.write_auth_file, paths.auth_file(), new_pw)
            if record_audit_fn is not None:
                await anyio.to_thread.run_sync(
                    record_audit_fn,
                    {
                        "ts": now_str,
                        "tool": "console.owner_password_rotate",
                        "args": {},
                        "ok": True,
                        "duration_ms": 0.0,
                    },
                )
            resp = JSONResponse({"ok": True}, headers=no_index_hdrs)
            _attach_session_cookie(resp, request)
            return resp

        return JSONResponse({"ok": False, "error": f"unknown action: {act}"}, status_code=400)

    def _mount_prefix_routes(prefix: str) -> None:
        root_path = prefix or "/"

        @server.custom_route(f"{prefix}/static/{{asset}}", methods=["GET"])
        async def _st(request: Request) -> Response:
            return await _serve_static(request)

        @server.custom_route(root_path, methods=["GET", "POST"])
        async def _vw(request: Request) -> Response:
            return await _serve_console_view(request, mount_prefix=prefix)

        @server.custom_route(f"{prefix}/api/state", methods=["GET"])
        async def _api_st(request: Request) -> Response:
            return await _serve_state_api(request)

        @server.custom_route(f"{prefix}/api/self-service", methods=["POST"])
        async def _api_ss(request: Request) -> Response:
            return await _serve_self_service_api(request)

        @server.custom_route(f"{prefix}/diff", methods=["GET"])
        async def _api_df(request: Request) -> Response:
            return await _serve_diff_api(request)

        @server.custom_route(f"{prefix}/check-path", methods=["GET"])
        async def _api_cp(request: Request) -> Response:
            return await _serve_check_path_api(request)

    _mount_prefix_routes("")
    _mount_prefix_routes(audit_path)
    return _is_authenticated
