"""Multi-machine Fleet Mesh: Hub WebSocket NodeRegistry, Enrollment, and Outbound NodeWorker."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import secrets
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import anyio
import mcp.types as types
import websockets
import websockets.asyncio.client
from mcp import ClientSession
from mcp.shared.exceptions import MCPError
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.websockets import WebSocket, WebSocketDisconnect

from . import __version__
from .auth import RateLimiter, client_key
from .core import (
    config as paths,
)
from .core import (
    json_tool_result,
    normalize_tool_annotations,
    sanitize_tool_parameters,
)
from .core.config import Config, HubLinkConfig, RemoteNodeConfig
from .core.db import GatewayDB
from .guard import paths as fs_guard
from .guard.shell import redact_command_secrets, scrub_egress_text
from .mounts import open_remote_mcp_streams
from .orchestration import adapters as orch_adapters

log = logging.getLogger(__name__)

_SHOT_MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
_MAX_SHOT_BYTES = 15 * 1024 * 1024
_MODE_RANK = {"normal": 0, "read_only": 1, "paused": 2, "locked": 2}


def _tail_log_text(path_str: str, max_bytes: int = 2000) -> str:
    try:
        p = Path(path_str)
        size = p.stat().st_size
        with p.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def strictest_mode(*modes: str) -> str:
    """Return the most restrictive mode across multiple policy layers."""
    best = "normal"
    best_rank = 0
    for m in modes:
        clean = m.strip().lower()
        rank = _MODE_RANK.get(clean, 2)
        if rank > best_rank:
            best_rank = rank
            best = "paused" if clean == "paused" else ("locked" if clean == "locked" else clean)
    return best


@dataclass
class LiveNodeSession:
    name: str
    ws: WebSocket | None = None
    call_handler: Callable[[str, dict[str, Any], str], Awaitable[types.CallToolResult]] | None = (
        None
    )
    connected_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    version: str = ""
    max_mode: str = "normal"
    safety_mode: str = "normal"
    device_info: dict[str, Any] = field(default_factory=dict)
    tools: list[types.Tool] = field(default_factory=list)
    rule_files: list[str] = field(default_factory=list)
    instructions: str = ""
    read_only_tools: set[str] = field(default_factory=set)
    mount_details: list[dict[str, Any]] = field(default_factory=list)
    installed_adapters: list[str] = field(default_factory=list)
    profiles_count: int = 0
    jobs_max: int = 2
    recent_jobs: list[dict[str, Any]] = field(default_factory=list)
    recent_workflows: list[dict[str, Any]] = field(default_factory=list)
    restored_snapshots: list[str] = field(default_factory=list)
    pending: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class NodeRegistry:
    """Hub-side registry tracking enrolled worker nodes and active outbound WebSocket tunnels."""

    def __init__(
        self,
        db: GatewayDB,
        *,
        on_tools_changed: Callable[[], Awaitable[None]] | None = None,
        limiter: RateLimiter | None = None,
    ):
        self._db = db
        self._on_tools_changed = on_tools_changed
        self._limiter = limiter or RateLimiter(max_failures=8, window_seconds=60.0)
        self._live: dict[str, LiveNodeSession] = {}
        self._lock = asyncio.Lock()

    def attach(self, on_tools_changed: Callable[[], Awaitable[None]]) -> None:
        self._on_tools_changed = on_tools_changed

    async def _notify_changed(self) -> None:
        if self._on_tools_changed is not None:
            with contextlib.suppress(Exception):
                await self._on_tools_changed()

    def is_online(self, name: str) -> bool:
        return name in self._live

    def is_virtual_node(self, name: str) -> bool:
        """True for externally mounted remoteNodes (no Device Gateway worker on that host)."""
        sess = self._live.get(name)
        return sess is not None and sess.call_handler is not None

    def get_virtual_rule_sources(self, name: str) -> tuple[list[str], str] | None:
        """Return Hub-configured rule files and upstream MCP instructions for a remoteNode."""
        sess = self._live.get(name)
        if sess is None or sess.call_handler is None:
            return None
        return list(sess.rule_files), sess.instructions

    def live_names(self) -> list[str]:
        return sorted(self._live)

    def get_live_tools(self, name: str) -> list[types.Tool] | None:
        sess = self._live.get(name)
        return list(sess.tools) if sess is not None else None

    def is_remote_tool_read_only(
        self, node_name: str, tool_name: str, args: dict[str, Any]
    ) -> bool:
        sess = self._live.get(node_name)
        if sess is None:
            return False
        if sess.call_handler is not None and tool_name in ("device.info", "mount.tools"):
            return True
        if tool_name == "mount.call":
            inner = str(args.get("tool") or "")
            return bool(inner and inner in sess.read_only_tools)
        return tool_name in sess.read_only_tools

    def fleet_snapshot(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Merge persistent `hub_nodes` DB rows with live WebSocket connection telemetry."""
        rows = self._db.list_hub_nodes(now=now)
        out: list[dict[str, Any]] = []
        for row in rows:
            name = row["name"]
            live = self._live.get(name)
            meta = dict(row.get("meta") or {})
            item = dict(row)
            item["online"] = live is not None
            item["version"] = (live.version if live else "") or str(meta.get("version") or "")
            item["max_mode"] = (live.max_mode if live else "") or str(
                meta.get("max_mode") or "normal"
            )
            item["node_safety_mode"] = (
                (live.safety_mode if live else "") or str(meta.get("safety_mode") or "normal")
            )
            item["tool_count"] = len(live.tools) if live else int(meta.get("tool_count") or 0)
            item["os"] = (
                (live.device_info.get("os") if live else None) or meta.get("os") or {}
            )
            item["device_model"] = str(
                (live.device_info.get("device_model") if live else None)
                or meta.get("device_model")
                or ""
            )
            item["software"] = str(
                (live.device_info.get("software") if live else None)
                or meta.get("software")
                or ""
            )
            live_uptime = (
                live.device_info.get("uptimeSeconds")
                if (live is not None and isinstance(live.device_info, dict))
                else None
            )
            item["uptime_seconds"] = (
                int(live_uptime)
                if isinstance(live_uptime, (int, float))
                else (
                    int(meta["uptime_seconds"])
                    if isinstance(meta.get("uptime_seconds"), (int, float))
                    else None
                )
            )
            live_disk = (
                live.device_info.get("disk")
                if (live is not None and isinstance(live.device_info, dict))
                else None
            )
            item["disk"] = (
                dict(live_disk)
                if isinstance(live_disk, dict)
                else (dict(meta["disk"]) if isinstance(meta.get("disk"), dict) else {})
            )
            live_skills = (
                live.device_info.get("skills")
                if (live is not None and isinstance(live.device_info, dict))
                else None
            )
            item["skills"] = list(
                live_skills if isinstance(live_skills, list) else (meta.get("skills") or [])
            )
            live_rules = (
                live.device_info.get("rules")
                if (live is not None and isinstance(live.device_info, dict))
                else None
            )
            item["rules"] = list(
                live_rules if isinstance(live_rules, list) else (meta.get("rules") or [])
            )
            live_roots = (
                live.device_info.get("roots")
                if (live is not None and isinstance(live.device_info, dict))
                else None
            )
            item["roots"] = list(
                live_roots if isinstance(live_roots, list) else (meta.get("roots") or [])
            )
            if live is not None:
                live_mounts = (
                    list(live.mount_details)
                    if live.mount_details
                    else [
                        dict(m)
                        for m in (live.device_info.get("mounts") or [])
                        if isinstance(m, dict)
                    ]
                )
                item["mount_details"] = live_mounts
                item["installed_adapters"] = list(live.installed_adapters)
                item["profiles_count"] = int(live.profiles_count)
                item["jobs_max"] = int(live.jobs_max)
                item["tools_summary"] = [
                    {
                        "name": t.name,
                        "title": t.title or t.name,
                        "read_only": t.name in live.read_only_tools,
                    }
                    for t in live.tools
                ]
                item["recent_jobs"] = [dict(j) for j in live.recent_jobs]
                item["recent_workflows"] = [dict(w) for w in live.recent_workflows]
                item["restored_snapshots"] = list(live.restored_snapshots)
                item["last_seen_at"] = live.last_seen_at
                item["effective_ceiling"] = strictest_mode(
                    row["effective_mode"], live.max_mode, live.safety_mode
                )
            else:
                item["mount_details"] = list(meta.get("mount_details") or [])
                item["installed_adapters"] = list(meta.get("installed_adapters") or [])
                item["profiles_count"] = int(meta.get("profiles_count") or 0)
                item["jobs_max"] = int(meta.get("jobs_max") or 2)
                item["tools_summary"] = list(meta.get("tools_summary") or [])
                item["recent_jobs"] = []
                item["recent_workflows"] = []
                item["restored_snapshots"] = []
                item["effective_ceiling"] = strictest_mode(
                    row["effective_mode"], item["max_mode"], item["node_safety_mode"]
                )
            out.append(item)
        return out

    async def handle_enroll(self, request: Request) -> JSONResponse:
        key = client_key(request)
        if not self._limiter.allow(key):
            return JSONResponse(
                {"ok": False, "error": "Too many failed enrollment attempts; wait 60s."},
                status_code=429,
            )
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Expected JSON object."}, status_code=400)

        raw_code = str(body.get("code") or "").strip()
        node_name = str(body.get("node_name") or "").strip()
        meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
        if not raw_code or not node_name:
            return JSONResponse(
                {"ok": False, "error": "Both 'code' and 'node_name' are required."},
                status_code=400,
            )

        enrolled = await anyio.to_thread.run_sync(
            lambda: self._db.consume_node_enrollment(
                raw_code, expected_name=node_name, meta=meta
            )
        )
        if enrolled is None:
            self._limiter.failure(key)
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Invalid, expired, or node-mismatched enrollment token.",
                },
                status_code=401,
            )
        return JSONResponse({"ok": True, **enrolled})

    async def handle_websocket(self, ws: WebSocket) -> None:
        node_name = ws.headers.get("x-dg-node", "").strip()
        auth_hdr = ws.headers.get("authorization", "").strip()
        raw_tok = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
        valid = bool(
            node_name
            and raw_tok
            and await anyio.to_thread.run_sync(
                self._db.verify_hub_node_token, node_name, raw_tok
            )
        )
        if not valid:
            await ws.close(code=1008)
            return

        await ws.accept()
        sess = LiveNodeSession(
            name=node_name,
            ws=ws,
            version=ws.headers.get("x-dg-version", "").strip(),
        )
        replaced: LiveNodeSession | None = None
        async with self._lock:
            replaced = self._live.get(node_name)
            self._live[node_name] = sess
        if replaced is not None:
            self._fail_pending(replaced, "node session superseded by reconnect")
            if replaced.ws is not None:
                with contextlib.suppress(Exception):
                    await replaced.ws.close(code=1012)

        await anyio.to_thread.run_sync(self._db.touch_hub_node, node_name)
        try:
            while True:
                raw_msg = await ws.receive_text()
                sess.last_seen_at = time.time()
                try:
                    frame = json.loads(raw_msg)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                ftype = str(frame.get("type") or "")
                if ftype in ("hello", "state"):
                    await self._apply_node_state(sess, frame)
                elif ftype in (
                    "result",
                    "shot_result",
                    "check_path_result",
                    "snapshot_diff_result",
                    "snapshot_restore_result",
                    "control_task_result",
                ):
                    req_id = str(frame.get("id") or "")
                    fut = sess.pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(frame)
                elif ftype == "ping":
                    async with sess.send_lock:
                        await ws.send_text(json.dumps({"type": "pong", "ts": time.time()}))
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            removed = False
            async with self._lock:
                if self._live.get(node_name) is sess:
                    del self._live[node_name]
                    removed = True
            self._fail_pending(sess, f"node {node_name!r} disconnected")
            if removed:
                await anyio.to_thread.run_sync(self._db.touch_hub_node, node_name)
                await self._notify_changed()

    @staticmethod
    def _fail_pending(sess: LiveNodeSession, reason: str) -> None:
        while sess.pending:
            _, fut = sess.pending.popitem()
            if not fut.done():
                fut.set_result({"type": "error", "error": reason})

    async def _apply_node_state(self, sess: LiveNodeSession, frame: dict[str, Any]) -> None:
        sess.version = str(frame.get("version") or sess.version)
        if str(frame.get("max_mode") or "") in ("normal", "read_only", "paused"):
            sess.max_mode = str(frame["max_mode"])
        if str(frame.get("safety_mode") or "") in ("normal", "read_only", "paused"):
            sess.safety_mode = str(frame["safety_mode"])
        if isinstance(frame.get("device_info"), dict):
            sess.device_info = dict(frame["device_info"])

        parsed_tools: list[types.Tool] = []
        for raw_t in frame.get("tools") or []:
            if isinstance(raw_t, dict):
                with contextlib.suppress(Exception):
                    parsed_tools.append(types.Tool.model_validate(raw_t))
        old_names = [t.name for t in sess.tools]
        sess.tools = parsed_tools

        ro_set: set[str] = set()
        if isinstance(frame.get("read_only_tools"), list):
            ro_set.update(str(x) for x in frame["read_only_tools"] if isinstance(x, str))
        for t in parsed_tools:
            if t.annotations and t.annotations.read_only_hint is True:
                ro_set.add(t.name)
        sess.read_only_tools = ro_set

        if isinstance(frame.get("mount_details"), list):
            sess.mount_details = [dict(m) for m in frame["mount_details"] if isinstance(m, dict)]
        elif isinstance(sess.device_info.get("mounts"), list):
            sess.mount_details = [
                dict(m) for m in sess.device_info["mounts"] if isinstance(m, dict)
            ]
        if isinstance(frame.get("installed_adapters"), list):
            sess.installed_adapters = [
                str(a) for a in frame["installed_adapters"] if isinstance(a, str) and a
            ]
        if isinstance(frame.get("profiles_count"), int):
            sess.profiles_count = frame["profiles_count"]
        if isinstance(frame.get("jobs_max"), int):
            sess.jobs_max = frame["jobs_max"]
        if isinstance(frame.get("recent_jobs"), list):
            sess.recent_jobs = [dict(j) for j in frame["recent_jobs"] if isinstance(j, dict)]
        if isinstance(frame.get("recent_workflows"), list):
            sess.recent_workflows = [
                dict(w) for w in frame["recent_workflows"] if isinstance(w, dict)
            ]
        if isinstance(frame.get("restored_snapshots"), list):
            sess.restored_snapshots = [
                str(s) for s in frame["restored_snapshots"] if isinstance(s, str) and s
            ]

        dev_info = sess.device_info if isinstance(sess.device_info, dict) else {}
        meta = {
            "version": sess.version,
            "max_mode": sess.max_mode,
            "safety_mode": sess.safety_mode,
            "tool_count": len(sess.tools),
            "os": dev_info.get("os") if isinstance(dev_info.get("os"), dict) else {},
            "uptime_seconds": dev_info.get("uptimeSeconds"),
            "disk": dev_info.get("disk") if isinstance(dev_info.get("disk"), dict) else {},
            "skills": list(dev_info.get("skills") or []),
            "rules": list(dev_info.get("rules") or []),
            "roots": list(dev_info.get("roots") or []),
            "mount_details": sess.mount_details,
            "installed_adapters": sess.installed_adapters,
            "profiles_count": sess.profiles_count,
            "jobs_max": sess.jobs_max,
            "tools_summary": [
                {
                    "name": t.name,
                    "title": t.title or t.name,
                    "read_only": t.name in ro_set,
                }
                for t in sess.tools
            ],
        }
        await anyio.to_thread.run_sync(
            lambda: self._db.touch_hub_node(sess.name, meta=meta)
        )
        if frame.get("type") == "hello":
            await self.push_path_rules(target_node=sess.name)
        if [t.name for t in parsed_tools] != old_names or frame.get("type") == "hello":
            await self._notify_changed()

    async def push_path_rules(self, target_node: str | None = None) -> int:
        """Push effective Hub `fleet_path_rules` to one online worker or all online workers."""
        if target_node and target_node != "*":
            targets = [target_node] if target_node in self._live else []
        else:
            targets = list(self._live)
        pushed = 0
        for name in targets:
            sess = self._live.get(name)
            if sess is None or sess.ws is None:
                continue
            rules = await anyio.to_thread.run_sync(
                self._db.effective_fleet_rules_for_node, name
            )
            frame = {"type": "sync_path_rules", "rules": rules}
            try:
                async with sess.send_lock:
                    await sess.ws.send_text(json.dumps(frame, ensure_ascii=False))
                pushed += 1
            except Exception:
                continue
        return pushed

    async def _rpc_node(
        self, node_name: str, payload: dict[str, Any], *, timeout: float = 15.0
    ) -> dict[str, Any] | None:
        sess = self._live.get(node_name)
        if sess is None or sess.ws is None:
            return None
        req_id = secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        sess.pending[req_id] = fut
        try:
            async with sess.send_lock:
                await sess.ws.send_text(
                    json.dumps({**payload, "id": req_id}, ensure_ascii=False)
                )
            return await asyncio.wait_for(fut, timeout=timeout)
        except Exception:
            sess.pending.pop(req_id, None)
            return None

    async def check_remote_path(
        self, node_name: str, raw_path: str, *, timeout: float = 10.0
    ) -> dict[str, Any] | None:
        """Evaluate effective path access live on an online worker over WebSocket."""
        reply = await self._rpc_node(
            node_name, {"type": "check_path", "path": raw_path}, timeout=timeout
        )
        res = reply.get("result") if isinstance(reply, dict) else None
        if isinstance(res, dict):
            return {
                **res,
                "node": node_name,
                "online": True,
                "offline_estimate": False,
            }
        return None

    async def diff_snapshot_across_fleet(
        self, snapshot_id: str, *, timeout: float = 15.0
    ) -> dict[str, Any] | None:
        """Locate and diff a snapshot across online worker nodes."""
        for name in self.live_names():
            reply = await self._rpc_node(
                name,
                {"type": "snapshot_diff", "snapshot_id": snapshot_id},
                timeout=timeout,
            )
            res = reply.get("result") if isinstance(reply, dict) else None
            if isinstance(res, dict) and res.get("ok"):
                return {**res, "node": name}
        return None

    async def restore_snapshot_across_fleet(
        self, snapshot_id: str, *, timeout: float = 15.0
    ) -> dict[str, Any] | None:
        """Locate and restore a snapshot across online worker nodes."""
        for name in self.live_names():
            reply = await self._rpc_node(
                name,
                {"type": "snapshot_restore", "snapshot_id": snapshot_id},
                timeout=timeout,
            )
            res = reply.get("result") if isinstance(reply, dict) else None
            if not isinstance(res, dict):
                continue
            err_l = str(res.get("error") or "").lower()
            if res.get("ok") or "not found" not in err_l:
                return {**res, "node": name}
        return None

    async def control_remote_task(
        self,
        node_name: str,
        task_action: str,
        target_id: str,
        *,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        """Cancel or resume a background job or workflow running on an online worker."""
        reply = await self._rpc_node(
            node_name,
            {"type": "control_task", "action": task_action, "target_id": target_id},
            timeout=timeout,
        )
        res = reply.get("result") if isinstance(reply, dict) else None
        if isinstance(res, dict):
            return res
        return {"ok": False, "error": f"node {node_name!r} is offline or did not respond"}

    async def register_virtual_node(
        self,
        name: str,
        *,
        version: str,
        tools: list[types.Tool],
        read_only_tools: set[str],
        device_info: dict[str, Any],
        call_handler: Callable[[str, dict[str, Any], str], Awaitable[types.CallToolResult]],
        rule_files: list[str] | None = None,
        instructions: str = "",
    ) -> None:
        meta = {
            "version": version,
            "max_mode": "normal",
            "safety_mode": "normal",
            "tool_count": len(tools),
            "os": device_info.get("os") if isinstance(device_info.get("os"), dict) else {},
            "device_model": str(device_info.get("device_model") or ""),
            "software": str(device_info.get("software") or ""),
            "uptime_seconds": None,
            "disk": {},
            "skills": [],
            "roots": [],
            "mount_details": [],
            "installed_adapters": [],
            "profiles_count": 0,
            "jobs_max": 1,
            "tools_summary": [
                {
                    "name": t.name,
                    "title": t.title or t.name,
                    "read_only": t.name in read_only_tools,
                }
                for t in tools
            ],
        }
        existing = await anyio.to_thread.run_sync(self._db.get_hub_node, name)
        if existing is None:
            await anyio.to_thread.run_sync(
                lambda: self._db.upsert_hub_node(
                    name,
                    token_sha256="virtual:" + secrets.token_hex(16),
                    hub_mode="normal",
                    meta=meta,
                )
            )
        else:
            await anyio.to_thread.run_sync(lambda: self._db.touch_hub_node(name, meta=meta))
        sess = LiveNodeSession(
            name=name,
            ws=None,
            call_handler=call_handler,
            version=version,
            max_mode="normal",
            safety_mode="normal",
            device_info=device_info,
            tools=list(tools),
            rule_files=list(rule_files or []),
            instructions=str(instructions or ""),
            read_only_tools=set(read_only_tools),
            jobs_max=1,
        )
        async with self._lock:
            self._live[name] = sess
        await self._notify_changed()

    async def unregister_virtual_node(self, name: str) -> None:
        removed = False
        async with self._lock:
            sess = self._live.get(name)
            if sess is not None and sess.ws is None:
                del self._live[name]
                removed = True
        if removed:
            await anyio.to_thread.run_sync(self._db.touch_hub_node, name)
            await self._notify_changed()

    async def disconnect_node(self, name: str) -> None:
        async with self._lock:
            sess = self._live.pop(name, None)
        if sess is not None:
            self._fail_pending(sess, f"node {name!r} removed by owner")
            if sess.ws is not None:
                with contextlib.suppress(Exception):
                    await sess.ws.close(code=1008)
            await self._notify_changed()

    async def call_tool(
        self,
        node_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        hub_effective_mode: str,
        timeout: float = 120.0,
    ) -> types.CallToolResult:
        sess = self._live.get(node_name)
        if sess is None:
            exists = await anyio.to_thread.run_sync(self._db.get_hub_node, node_name)
            if exists is None:
                return json_tool_result(
                    {
                        "ok": False,
                        "error": f"unknown node {node_name!r}",
                        "rule": "hub_node:unknown",
                    }
                )
            return json_tool_result(
                {
                    "ok": False,
                    "error": f"node {node_name!r} is currently offline",
                    "rule": "hub_node:offline",
                    "hint": f"Ensure `dg up` is running on {node_name!r}.",
                }
            )

        if sess.call_handler is not None:
            advertised_names = {t.name for t in sess.tools}
            if tool_name == "device.info" and "device.info" not in advertised_names:
                return json_tool_result(
                    {
                        "ok": True,
                        "deviceName": node_name,
                        "virtualNode": True,
                        "online": True,
                        "software": str(sess.device_info.get("software") or ""),
                        "deviceModel": str(sess.device_info.get("device_model") or ""),
                        "os": dict(sess.device_info.get("os") or {}),
                        "tools": [t.name for t in sess.tools],
                        "hint": (
                            "Call `mount.tools(node=...)` + "
                            "`mount.call(node=..., tool=..., arguments=...)`, "
                            "or invoke these tools directly after refreshing your MCP tool list."
                        ),
                    }
                )
            if tool_name == "mount.tools" and "mount.tools" not in advertised_names:
                req_tool = str(arguments.get("tool") or "").strip()
                if req_tool:
                    matched = next((t for t in sess.tools if t.name == req_tool), None)
                    if matched is None:
                        return json_tool_result(
                            {
                                "ok": False,
                                "error": f"unknown tool {req_tool!r} on node {node_name!r}",
                                "available": [t.name for t in sess.tools],
                            }
                        )
                    return json_tool_result(
                        {
                            "ok": True,
                            "node": node_name,
                            "tool": {
                                "name": matched.name,
                                "title": matched.title or matched.name,
                                "description": matched.description or "",
                                "inputSchema": matched.input_schema,
                                "readOnly": matched.name in sess.read_only_tools,
                            },
                        }
                    )
                return json_tool_result(
                    {
                        "ok": True,
                        "node": node_name,
                        "tools": [
                            {
                                "name": t.name,
                                "title": t.title or t.name,
                                "description": (t.description or "")[:240],
                                "readOnly": t.name in sess.read_only_tools,
                            }
                            for t in sess.tools
                        ],
                        "hint": (
                            "Call `mount.tools(node=..., tool='<name>')` for full schema, "
                            "then invoke via `mount.call(node=..., tool='<name>', arguments={...})`"
                        ),
                    }
                )
            if tool_name == "mount.call" and "mount.call" not in advertised_names:
                inner_tool = str(arguments.get("tool") or "").strip()
                inner_args = arguments.get("arguments")
                if not inner_tool:
                    return json_tool_result(
                        {"ok": False, "error": "missing required parameter `tool`"}
                    )
                if inner_args is None:
                    inner_args = {}
                if not isinstance(inner_args, dict):
                    return json_tool_result(
                        {"ok": False, "error": "`arguments` must be a JSON object"}
                    )
                tool_name = inner_tool
                arguments = inner_args
            try:
                return await asyncio.wait_for(
                    sess.call_handler(tool_name, arguments, hub_effective_mode),
                    timeout=timeout,
                )
            except TimeoutError:
                return json_tool_result(
                    {
                        "ok": False,
                        "error": (
                            f"remote call to {node_name!r}:{tool_name} "
                            f"timed out after {timeout:g}s"
                        ),
                        "rule": "hub_node:timeout",
                    }
                )
            except Exception as exc:
                return json_tool_result(
                    {
                        "ok": False,
                        "error": f"failed to reach node {node_name!r}: {type(exc).__name__}",
                        "rule": "hub_node:transport_error",
                    }
                )

        if sess.ws is None:
            return json_tool_result(
                {"ok": False, "error": f"node {node_name!r} has no active transport"}
            )

        req_id = secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        sess.pending[req_id] = fut
        payload = {
            "type": "call",
            "id": req_id,
            "tool": tool_name,
            "arguments": arguments,
            "hub_effective_mode": hub_effective_mode,
        }
        try:
            async with sess.send_lock:
                await sess.ws.send_text(json.dumps(payload, ensure_ascii=False))
            reply = await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            sess.pending.pop(req_id, None)
            return json_tool_result(
                {
                    "ok": False,
                    "error": (
                        f"remote call to {node_name!r}:{tool_name} "
                        f"timed out after {timeout:g}s"
                    ),
                    "rule": "hub_node:timeout",
                }
            )
        except Exception as exc:
            sess.pending.pop(req_id, None)
            return json_tool_result(
                {
                    "ok": False,
                    "error": f"failed to reach node {node_name!r}: {type(exc).__name__}",
                    "rule": "hub_node:transport_error",
                }
            )

        if reply.get("type") == "error":
            return json_tool_result(
                {
                    "ok": False,
                    "error": scrub_egress_text(str(reply.get("error") or "node disconnected")),
                    "rule": "hub_node:disconnected",
                }
            )
        raw_res = reply.get("result")
        if isinstance(raw_res, dict):
            with contextlib.suppress(Exception):
                return types.CallToolResult.model_validate(raw_res)
        return json_tool_result(
            {"ok": False, "error": f"malformed response from node {node_name!r}"}
        )

    async def fetch_shot(self, node_name: str, filename: str, *, timeout: float = 15.0) -> Response:
        suffix = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
        if (
            not filename
            or len(filename) > 128
            or suffix not in _SHOT_MEDIA
            or "/" in filename
            or filename.startswith(".")
        ):
            return Response("invalid shot name", status_code=400)
        sess = self._live.get(node_name)
        if sess is None or sess.ws is None:
            return Response("node offline", status_code=503)
        req_id = secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        sess.pending[req_id] = fut
        try:
            async with sess.send_lock:
                await sess.ws.send_text(
                    json.dumps({"type": "shot", "id": req_id, "name": filename})
                )
            reply = await asyncio.wait_for(fut, timeout=timeout)
        except Exception:
            sess.pending.pop(req_id, None)
            return Response("shot relay timeout", status_code=504)
        if not reply.get("ok") or not isinstance(reply.get("data_b64"), str):
            code = int(reply.get("status") or 404)
            return Response(str(reply.get("error") or "not found"), status_code=code)
        try:
            raw_bytes = base64.b64decode(reply["data_b64"])
        except ValueError:
            return Response("corrupt shot payload", status_code=502)
        return Response(
            raw_bytes,
            media_type=_SHOT_MEDIA[suffix],
            headers={"Cache-Control": "no-store"},
        )


class NodeWorker:
    """Worker-side outbound WebSocket client maintaining reverse link & Layer 2 local ceiling."""

    def __init__(
        self,
        *,
        hub_cfg: HubLinkConfig,
        db: GatewayDB,
        list_tools_fn: Callable[[], Awaitable[list[types.Tool]]],
        call_tool_fn: Callable[
            [str, dict[str, Any]], Awaitable[types.CallToolResult | types.InputRequiredResult]
        ],
        is_read_only_fn: Callable[[str, dict[str, Any]], bool],
        device_info_fn: Callable[[], dict[str, Any]],
        summarize_args_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
        record_audit_fn: Callable[[dict[str, Any]], None],
        shell_logged: bool = False,
        cfg: Config | None = None,
        mounts: Any = None,
        job_manager: Any = None,
        workflow_manager: Any = None,
        snapshots: Any = None,
    ):
        self._hub = hub_cfg
        self._db = db
        self._cfg = cfg
        self._mounts = mounts
        self._job_manager = job_manager
        self._workflow_manager = workflow_manager
        self._snapshots = snapshots
        self._list_tools_fn = list_tools_fn
        self._call_tool_fn = call_tool_fn
        self._is_read_only_fn = is_read_only_fn
        self._device_info_fn = device_info_fn
        self._summarize_args_fn = summarize_args_fn
        self._record_audit_fn = record_audit_fn
        self._shell_logged = shell_logged
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._state_dirty = asyncio.Event()
        self._connected = False
        self._last_error = ""

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> str:
        return self._last_error

    def status_dict(self) -> dict[str, Any]:
        return {
            "hubUrl": self._hub.url,
            "nodeName": self._hub.nodeName,
            "maxMode": self._hub.maxMode,
            "connected": self._connected,
            **({"lastError": self._last_error} if self._last_error else {}),
        }

    def notify_state_changed(self) -> None:
        self._state_dirty.set()

    def start(self) -> None:
        if self._task is None:
            self._stop_event.clear()
            self._task = asyncio.create_task(
                self._run_loop(), name=f"dg-worker-{self._hub.nodeName}"
            )

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._connected = False

    def _collect_worker_telemetry(self) -> dict[str, Any]:
        cfg = self._cfg
        mount_details: list[dict[str, Any]] = []
        if self._mounts is not None:
            for m in self._mounts.statuses():
                detail = dict(m)
                detail["transport"] = "MCP stdio"
                if cfg is not None and (mcfg := cfg.mounts.get(str(m["name"]))):
                    if mcfg.is_remote:
                        detail["transport"] = "MCP Streamable HTTP"
                        detail["command"] = mcfg.url.strip()
                    else:
                        detail["command"] = f"{mcfg.command} {' '.join(mcfg.args)}".strip()
                    detail["enabled"] = mcfg.enabled
                mount_details.append(detail)
        installed_adapters: list[str] = []
        profiles_count = 0
        jobs_max = 2
        if cfg is not None:
            templates = cfg.resolved_agents()
            for name, tmpl in sorted(templates.items()):
                if shutil.which(orch_adapters.template_binary(tmpl)) is not None:
                    installed_adapters.append(name)
            if "shell" not in templates and shutil.which("bash") is not None:
                installed_adapters.append("shell")
            profiles_count = len(orch_adapters.scan_profiles(cfg))
            jobs_max = cfg.jobs.maxConcurrent

        recent_jobs: list[dict[str, Any]] = []
        for raw_j in self._db.recent_jobs(30):
            item = dict(raw_j)
            item["node"] = self._hub.nodeName
            if isinstance(item.get("prompt"), str) and len(item["prompt"]) > 4000:
                item["prompt"] = item["prompt"][:4000] + "…"
            if isinstance(item.get("result"), str) and len(item["result"]) > 4000:
                item["result"] = item["result"][:4000] + "…"
            item["log_tail"] = (
                "" if item.get("result") else _tail_log_text(str(item.get("log_path", "")))
            )
            recent_jobs.append(item)

        recent_wfs: list[dict[str, Any]] = []
        for raw_w in self._db.recent_workflow_runs(15):
            w = dict(raw_w)
            w["node"] = self._hub.nodeName
            w["steps"] = self._db.get_workflow_steps(str(w["id"]))
            with contextlib.suppress(ValueError):
                w["events"] = json.loads(w.get("events_json") or "[]")
            w.setdefault("events", [])
            recent_wfs.append(w)

        restored_snaps = [
            str(s["id"])
            for s in self._db.recent_snapshots(200)
            if s.get("restored_at") is not None
        ]
        return {
            "mount_details": mount_details,
            "installed_adapters": installed_adapters,
            "profiles_count": profiles_count,
            "jobs_max": jobs_max,
            "recent_jobs": recent_jobs,
            "recent_workflows": recent_wfs,
            "restored_snapshots": restored_snaps,
        }

    async def _build_state_frame(self, kind: str) -> dict[str, Any]:
        tools = await self._list_tools_fn()
        dev_info = await anyio.to_thread.run_sync(self._device_info_fn)
        safety = await anyio.to_thread.run_sync(self._db.get_safety_mode)
        telem = await anyio.to_thread.run_sync(self._collect_worker_telemetry)
        ro_names = [
            t.name
            for t in tools
            if (t.annotations and t.annotations.read_only_hint is True)
            or self._is_read_only_fn(t.name, {})
        ]
        return {
            "type": kind,
            "node": self._hub.nodeName,
            "version": __version__,
            "max_mode": self._hub.maxMode,
            "safety_mode": safety,
            "device_info": dev_info,
            "tools": [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools],
            "read_only_tools": sorted(set(ro_names)),
            **telem,
        }

    async def _run_loop(self) -> None:
        backoff = 1.0
        ws_url = self._hub.ws_url()
        headers = {
            "Authorization": f"Bearer {self._hub.nodeToken}",
            "X-DG-Node": self._hub.nodeName,
            "X-DG-Version": __version__,
        }
        while not self._stop_event.is_set():
            try:
                async with websockets.asyncio.client.connect(
                    ws_url,
                    additional_headers=headers,
                    max_size=32 * 1024 * 1024,
                    ping_interval=20.0,
                    ping_timeout=20.0,
                ) as ws:
                    send_lock = asyncio.Lock()
                    hello = await self._build_state_frame("hello")
                    async with send_lock:
                        await ws.send(json.dumps(hello, ensure_ascii=False))
                    self._connected = True
                    self._last_error = ""
                    backoff = 1.0
                    self._state_dirty.clear()
                    await self._serve_connection(ws, send_lock)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connected = False
                self._last_error = f"{type(exc).__name__}: {scrub_egress_text(str(exc))[:160]}"
            finally:
                self._connected = False

            if self._stop_event.is_set():
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
            backoff = min(30.0, backoff * 1.8)

    async def _serve_connection(self, ws: Any, send_lock: asyncio.Lock) -> None:
        in_flight: set[asyncio.Task[None]] = set()

        async def _state_watcher() -> None:
            def _probe_sig() -> tuple[Any, ...]:
                return (
                    self._db.get_safety_mode(),
                    tuple(
                        (m.get("name"), m.get("status"), m.get("sessionState"),
                         m.get("sessionRevision"), m.get("lastActivityAt"))
                        for m in (self._mounts.statuses() if self._mounts else [])
                    ),
                    tuple(
                        (r["id"], r["state"], r.get("finished_at"))
                        for r in self._db.recent_jobs(5)
                    ),
                    tuple(
                        (r["id"], r["state"], r.get("finished_at"))
                        for r in self._db.recent_workflow_runs(5)
                    ),
                )

            last_sig = await anyio.to_thread.run_sync(_probe_sig)
            while not self._stop_event.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._state_dirty.wait(), timeout=5.0)
                cur_sig = await anyio.to_thread.run_sync(_probe_sig)
                if self._state_dirty.is_set() or cur_sig != last_sig:
                    self._state_dirty.clear()
                    last_sig = cur_sig
                    frame = await self._build_state_frame("state")
                    async with send_lock:
                        await ws.send(json.dumps(frame, ensure_ascii=False))

        watcher = asyncio.create_task(_state_watcher())
        try:
            async for raw in ws:
                if not isinstance(raw, str):
                    continue
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                ftype = str(frame.get("type") or "")
                if ftype == "sync_path_rules":
                    await self._apply_synced_path_rules(frame)
                elif ftype == "call":
                    t = asyncio.create_task(self._dispatch_call(ws, send_lock, frame))
                    in_flight.add(t)
                    t.add_done_callback(in_flight.discard)
                elif ftype == "shot":
                    t = asyncio.create_task(self._dispatch_shot(ws, send_lock, frame))
                    in_flight.add(t)
                    t.add_done_callback(in_flight.discard)
                elif ftype == "check_path":
                    t = asyncio.create_task(self._dispatch_check_path(ws, send_lock, frame))
                    in_flight.add(t)
                    t.add_done_callback(in_flight.discard)
                elif ftype == "snapshot_diff":
                    t = asyncio.create_task(self._dispatch_snapshot_diff(ws, send_lock, frame))
                    in_flight.add(t)
                    t.add_done_callback(in_flight.discard)
                elif ftype == "snapshot_restore":
                    t = asyncio.create_task(self._dispatch_snapshot_restore(ws, send_lock, frame))
                    in_flight.add(t)
                    t.add_done_callback(in_flight.discard)
                elif ftype == "control_task":
                    t = asyncio.create_task(self._dispatch_control_task(ws, send_lock, frame))
                    in_flight.add(t)
                    t.add_done_callback(in_flight.discard)
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watcher
            for t in list(in_flight):
                t.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)

    async def _dispatch_shot(
        self, ws: Any, send_lock: asyncio.Lock, frame: dict[str, Any]
    ) -> None:
        req_id = str(frame.get("id") or "")
        name = str(frame.get("name") or "")
        suffix = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""

        def _read_local_shot() -> dict[str, Any]:
            if (
                not name
                or len(name) > 128
                or suffix not in _SHOT_MEDIA
                or "/" in name
                or name.startswith(".")
            ):
                return {"ok": False, "status": 400, "error": "invalid shot name"}
            root = paths.shots_dir()
            candidate = (root / name).resolve()
            if not candidate.is_relative_to(root.resolve()) or not candidate.is_file():
                return {"ok": False, "status": 404, "error": "not found"}
            size = candidate.stat().st_size
            if size > _MAX_SHOT_BYTES:
                return {"ok": False, "status": 413, "error": "shot too large"}
            data = candidate.read_bytes()
            return {"ok": True, "data_b64": base64.b64encode(data).decode("ascii")}

        res = await anyio.to_thread.run_sync(_read_local_shot)
        async with send_lock:
            await ws.send(json.dumps({"type": "shot_result", "id": req_id, **res}))

    async def _apply_synced_path_rules(self, frame: dict[str, Any]) -> None:
        raw_rules = frame.get("rules")
        if not isinstance(raw_rules, list):
            return
        specs = [r for r in raw_rules if isinstance(r, dict)]
        await anyio.to_thread.run_sync(fs_guard.apply_synced_path_rules, self._db, specs)

    async def _dispatch_check_path(
        self, ws: Any, send_lock: asyncio.Lock, frame: dict[str, Any]
    ) -> None:
        req_id = str(frame.get("id") or "")
        raw_path = str(frame.get("path") or "")
        cfg = self._cfg if self._cfg is not None else Config()
        res = await anyio.to_thread.run_sync(fs_guard.evaluate_path_access, cfg, raw_path)
        async with send_lock:
            await ws.send(
                json.dumps(
                    {"type": "check_path_result", "id": req_id, "result": res},
                    ensure_ascii=False,
                )
            )

    async def _dispatch_snapshot_diff(
        self, ws: Any, send_lock: asyncio.Lock, frame: dict[str, Any]
    ) -> None:
        req_id = str(frame.get("id") or "")
        sid = str(frame.get("snapshot_id") or "").strip()
        if self._snapshots is None:
            res: dict[str, Any] = {"ok": False, "error": "snapshots unavailable"}
        else:
            res = await anyio.to_thread.run_sync(lambda: self._snapshots.diff(snapshot_id=sid))
        async with send_lock:
            await ws.send(
                json.dumps(
                    {"type": "snapshot_diff_result", "id": req_id, "result": res},
                    ensure_ascii=False,
                )
            )

    async def _dispatch_snapshot_restore(
        self, ws: Any, send_lock: asyncio.Lock, frame: dict[str, Any]
    ) -> None:
        req_id = str(frame.get("id") or "")
        sid = str(frame.get("snapshot_id") or "").strip()
        if self._snapshots is None:
            res: dict[str, Any] = {"ok": False, "error": "snapshots unavailable"}
        else:
            res = await anyio.to_thread.run_sync(lambda: self._snapshots.restore(snapshot_id=sid))
            if res.get("ok"):
                self._state_dirty.set()
        async with send_lock:
            await ws.send(
                json.dumps(
                    {"type": "snapshot_restore_result", "id": req_id, "result": res},
                    ensure_ascii=False,
                )
            )

    async def _dispatch_control_task(
        self, ws: Any, send_lock: asyncio.Lock, frame: dict[str, Any]
    ) -> None:
        req_id = str(frame.get("id") or "")
        act = str(frame.get("action") or "").strip()
        tid = str(frame.get("target_id") or "").strip()
        res: dict[str, Any]
        if act == "cancel_job" and self._job_manager is not None:
            res = await anyio.to_thread.run_sync(self._job_manager.cancel, tid)
        elif act == "cancel_workflow" and self._workflow_manager is not None:
            res = await self._workflow_manager.cancel(tid)
        elif act == "release_gui" and tid and self._mounts is not None:
            res = await self._mounts.release("gui", expected_revision=tid)
        elif act == "resume_workflow" and self._workflow_manager is not None:
            res = await self._workflow_manager.run(resume_id=tid, wait_seconds=3.0)
        else:
            res = {"ok": False, "error": f"unsupported task control action: {act}"}
        if res.get("ok"):
            self._state_dirty.set()
        async with send_lock:
            await ws.send(
                json.dumps(
                    {"type": "control_task_result", "id": req_id, "result": res},
                    ensure_ascii=False,
                )
            )

    async def _dispatch_call(
        self, ws: Any, send_lock: asyncio.Lock, frame: dict[str, Any]
    ) -> None:
        req_id = str(frame.get("id") or "")
        tool = str(frame.get("tool") or "")
        args = frame.get("arguments") if isinstance(frame.get("arguments"), dict) else {}
        hub_eff = str(frame.get("hub_effective_mode") or "read_only")

        start = time.perf_counter()
        entry: dict[str, Any] = {
            "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "tool": tool,
            "via": "hub",
            "args": self._summarize_args_fn(tool, args),
        }
        if (
            tool == "shell.exec"
            and not self._shell_logged
            and isinstance(args.get("cmd"), str)
            and args["cmd"].strip()
        ):
            entry["cmd_local"] = redact_command_secrets(args["cmd"])

        res = await self._execute_with_local_sovereignty(tool, args, hub_eff=hub_eff)
        dur_ms = round((time.perf_counter() - start) * 1000, 1)
        entry["duration_ms"] = dur_ms

        ok_flag = not bool(getattr(res, "is_error", False))
        err_msg: str | None = None
        rule_msg: str | None = None
        if isinstance(res, types.CallToolResult):
            for blk in res.content or ():
                if isinstance(blk, types.TextContent) and blk.text.lstrip().startswith("{"):
                    with contextlib.suppress(ValueError):
                        parsed = json.loads(blk.text)
                        if isinstance(parsed, dict) and parsed.get("ok") is False:
                            ok_flag = False
                            if parsed.get("error"):
                                err_msg = str(parsed["error"])[:200]
                            if isinstance(parsed.get("rule"), str):
                                rule_msg = parsed["rule"]
                            break
        entry["ok"] = ok_flag
        if err_msg:
            entry["error"] = err_msg
        if rule_msg:
            entry["rule"] = rule_msg
        await anyio.to_thread.run_sync(self._record_audit_fn, entry)

        serialized = (
            res.model_dump(mode="json", by_alias=True, exclude_none=True)
            if isinstance(res, types.CallToolResult)
            else json_tool_result({"ok": False, "error": "unsupported tool result"}).model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
        )
        async with send_lock:
            await ws.send(
                json.dumps(
                    {"type": "result", "id": req_id, "result": serialized},
                    ensure_ascii=False,
                )
            )
        if tool.startswith(("job.", "workflow.", "skill.", "skills.", "fs.", "gui.")) or (
            tool == "shell.exec"
        ):
            self._state_dirty.set()

    async def _execute_with_local_sovereignty(
        self, tool: str, args: dict[str, Any], *, hub_eff: str
    ) -> types.CallToolResult | types.InputRequiredResult:
        """Enforce Layer 2 Node-Local Sovereignty before touching local tools."""
        node = self._hub.nodeName
        local_safety = await anyio.to_thread.run_sync(self._db.get_safety_mode)

        if self._hub.maxMode == "paused" or local_safety == "paused":
            return json_tool_result(
                {
                    "ok": False,
                    "error": f"node {node!r} is locally paused by its owner",
                    "rule": "node_local:paused",
                    "hint": f"Run `dg mode normal` locally on {node!r} to resume.",
                }
            )
        if hub_eff == "locked":
            return json_tool_result(
                {
                    "ok": False,
                    "error": f"node {node!r} is locked on Hub",
                    "rule": "hub_node:locked",
                }
            )

        is_ro = self._is_read_only_fn(tool, args)
        if not is_ro:
            if self._hub.maxMode == "read_only":
                return json_tool_result(
                    {
                        "ok": False,
                        "error": (
                            f"tool {tool!r} denied by {node!r} local ceiling (maxMode=read_only)"
                        ),
                        "rule": "node_local:max_mode_read_only",
                        "hint": (
                            f"{node!r} joined Hub with `--max-mode read_only`; "
                            "Hub cannot escalate a worker's local ceiling."
                        ),
                    }
                )
            if local_safety == "read_only":
                return json_tool_result(
                    {
                        "ok": False,
                        "error": f"tool {tool!r} blocked: {node!r} is locally in read_only mode",
                        "rule": "node_local:read_only",
                        "hint": f"Run `dg mode normal` locally on {node!r} to allow writes.",
                    }
                )
            if hub_eff == "read_only":
                return json_tool_result(
                    {
                        "ok": False,
                        "error": f"tool {tool!r} blocked: {node!r} is in read_only mode on Hub",
                        "rule": "hub_node:read_only",
                    }
                )

        return await self._call_tool_fn(tool, args)


_REMOTE_BACKOFF_START = 1.0
_REMOTE_BACKOFF_MAX = 30.0
_REMOTE_STARTUP_WARMUP = 5.0
_REMOTE_WATCH_INTERVAL = 30.0
_REMOTE_PING_TIMEOUT = 10.0
_ERR_METHOD_NOT_FOUND = -32601


@dataclass
class _RemoteNodeState:
    name: str
    cfg: RemoteNodeConfig
    session: ClientSession | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    dead: asyncio.Event = field(default_factory=asyncio.Event)
    initial_done: asyncio.Event = field(default_factory=asyncio.Event)
    read_only_tools: set[str] = field(default_factory=set)
    last_error: str = ""


class RemoteNodeManager:
    """Supervises remote MCP servers configured in `remoteNodes` as first-class Fleet nodes."""

    def __init__(self, cfg: Config, registry: NodeRegistry):
        self._nodes = {
            name: _RemoteNodeState(name=name, cfg=rcfg)
            for name, rcfg in cfg.remoteNodes.items()
        }
        self._registry = registry
        self._tasks: list[asyncio.Task[Any]] = []
        self._stopping = False

    async def start(self) -> None:
        enabled = [st for st in self._nodes.values() if st.cfg.enabled]
        for st in enabled:
            self._tasks.append(
                asyncio.create_task(self._supervise(st), name=f"dg-remote-node-{st.name}")
            )
        if enabled:
            waiters = [asyncio.create_task(st.initial_done.wait()) for st in enabled]
            _, pending = await asyncio.wait(waiters, timeout=_REMOTE_STARTUP_WARMUP)
            for t in pending:
                t.cancel()

    async def stop(self) -> None:
        self._stopping = True
        for st in self._nodes.values():
            st.dead.set()
            st.initial_done.set()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()
        for st in self._nodes.values():
            with contextlib.suppress(Exception):
                await self._registry.unregister_virtual_node(st.name)

    @staticmethod
    def _effective_annotations(
        rcfg: RemoteNodeConfig, tool_name: str, source: ToolAnnotations | None
    ) -> ToolAnnotations | None:
        if tool_name in rcfg.readOnlyTools:
            return ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            )
        if tool_name in rcfg.destructiveTools:
            return ToolAnnotations(
                read_only_hint=False,
                destructive_hint=True,
                open_world_hint=False,
            )
        return normalize_tool_annotations(source) if source is not None else None

    def _make_call_handler(
        self, st: _RemoteNodeState
    ) -> Callable[[str, dict[str, Any], str], Awaitable[types.CallToolResult]]:
        async def _call(
            tool_name: str, arguments: dict[str, Any], hub_effective_mode: str
        ) -> types.CallToolResult:
            if hub_effective_mode in ("paused", "locked"):
                return json_tool_result(
                    {
                        "ok": False,
                        "error": f"node {st.name!r} is {hub_effective_mode} on Hub",
                        "rule": f"hub_node:{hub_effective_mode}",
                    }
                )
            if hub_effective_mode == "read_only" and tool_name not in st.read_only_tools:
                return json_tool_result(
                    {
                        "ok": False,
                        "error": (
                            f"tool {tool_name!r} blocked: {st.name!r} is in read_only mode on Hub"
                        ),
                        "rule": "hub_node:read_only",
                    }
                )
            async with st.lock:
                session = st.session
                if session is None or st.dead.is_set():
                    return json_tool_result(
                        {
                            "ok": False,
                            "error": f"remote node {st.name!r} is currently offline",
                            "rule": "hub_node:offline",
                        },
                        is_error=True,
                    )
                try:
                    return await session.call_tool(tool_name, arguments)
                except MCPError as exc:
                    return json_tool_result(
                        {"ok": False, "error": scrub_egress_text(str(exc))},
                        is_error=True,
                    )
                except Exception as exc:
                    st.dead.set()
                    return json_tool_result(
                        {
                            "ok": False,
                            "error": (
                                f"remote node {st.name!r} transport error: {type(exc).__name__}"
                            ),
                            "rule": "hub_node:transport_error",
                        },
                        is_error=True,
                    )

        return _call

    async def _watch(self, st: _RemoteNodeState, session: ClientSession) -> None:
        ping_supported = True
        while not self._stopping and not st.dead.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(st.dead.wait(), timeout=_REMOTE_WATCH_INTERVAL)
            if self._stopping or st.dead.is_set() or st.lock.locked():
                continue
            if not ping_supported:
                continue
            try:
                async with st.lock:
                    try:
                        await asyncio.wait_for(session.send_ping(), timeout=_REMOTE_PING_TIMEOUT)
                    except MCPError as exc:
                        if exc.error.code != _ERR_METHOD_NOT_FOUND:
                            raise
                        ping_supported = False
            except asyncio.CancelledError:
                raise
            except Exception:
                return

    async def _supervise(self, st: _RemoteNodeState) -> None:
        backoff = _REMOTE_BACKOFF_START
        while not self._stopping:
            try:
                async with (
                    open_remote_mcp_streams(
                        st.cfg.url,
                        headers=dict(st.cfg.headers) or None,
                        resolve_ip=st.cfg.resolveIp.strip(),
                        oauth=st.cfg.oauth,
                    ) as (r, w),
                    ClientSession(r, w) as session,
                ):
                    init_res = await session.initialize()
                    remote_instructions = str(getattr(init_res, "instructions", None) or "").strip()
                    si = getattr(init_res, "server_info", None) or getattr(
                        init_res, "serverInfo", None
                    )
                    si_name = getattr(si, "name", "") if si is not None else ""
                    si_ver = getattr(si, "version", "") if si is not None else ""
                    version = f"{si_name} {si_ver}".strip() or "remote-mcp"

                    list_res = await session.list_tools()
                    allowed = set(st.cfg.tools) or None
                    note = st.cfg.descriptionNote.strip()
                    parsed_tools: list[types.Tool] = []
                    ro_set: set[str] = set()
                    for t in list_res.tools:
                        if allowed is not None and t.name not in allowed:
                            continue
                        base_desc = (t.description or "").strip()
                        desc = f"{base_desc}\n\n[gateway note] {note}" if note else base_desc
                        schema = sanitize_tool_parameters(
                            dict(t.input_schema or {"type": "object"})
                        )
                        ann = self._effective_annotations(st.cfg, t.name, t.annotations)
                        wrapped = types.Tool(
                            name=t.name,
                            title=t.title,
                            description=desc,
                            input_schema=schema,
                            output_schema=(
                                dict(t.output_schema) if t.output_schema is not None else None
                            ),
                            annotations=ann,
                            icons=getattr(t, "icons", None),
                        )
                        parsed_tools.append(wrapped)
                        if ann is not None and ann.read_only_hint is True:
                            ro_set.add(t.name)

                    device_model = st.cfg.deviceModel.strip()
                    os_ver = st.cfg.osVersion.strip()
                    arch = st.cfg.arch.strip()
                    if (
                        si_name.lower() == "droidbridge"
                        and any(t.name == "context" for t in parsed_tools)
                        and (not device_model or not os_ver or not arch)
                    ):
                        with contextlib.suppress(Exception):
                            probe = await asyncio.wait_for(
                                session.call_tool(
                                    "context", {"action": "status", "input": {}}
                                ),
                                timeout=5.0,
                            )
                            for blk in probe.content or ():
                                txt = getattr(blk, "text", "")
                                if isinstance(txt, str) and txt.lstrip().startswith("{"):
                                    pdata = json.loads(txt)
                                    dev = pdata.get("device") if isinstance(pdata, dict) else None
                                    if isinstance(dev, dict):
                                        if not device_model and isinstance(dev.get("name"), str):
                                            device_model = dev["name"].strip()
                                        if not arch and isinstance(dev.get("abi"), str):
                                            arch = dev["abi"].strip()
                                        if not os_ver and isinstance(dev.get("sdk_int"), int):
                                            os_ver = f"API {dev['sdk_int']}"
                                    break

                    st.session = session
                    st.read_only_tools = ro_set
                    st.dead.clear()
                    st.last_error = ""
                    backoff = _REMOTE_BACKOFF_START
                    await self._registry.register_virtual_node(
                        st.name,
                        version=version,
                        tools=parsed_tools,
                        read_only_tools=ro_set,
                        device_info={
                            "os": {
                                "platform": st.cfg.osName,
                                "productVersion": os_ver,
                                "arch": arch,
                            },
                            "device_model": device_model,
                            "software": version,
                            "hostname": st.name,
                            "mounts": [],
                        },
                        call_handler=self._make_call_handler(st),
                        rule_files=list(st.cfg.rulesFiles),
                        instructions=remote_instructions,
                    )
                    st.initial_done.set()
                    await self._watch(st, session)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                st.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("remoteNode %s failed: %s", st.name, st.last_error)
            finally:
                st.session = None
                with contextlib.suppress(Exception):
                    await self._registry.unregister_virtual_node(st.name)
            if self._stopping:
                break
            st.initial_done.set()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _REMOTE_BACKOFF_MAX)
