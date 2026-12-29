"""workflow.* deterministic L4 orchestration: AST sandbox + Code Mode primitives + SQLite resume."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import contextvars
import inspect
import json
import secrets
import textwrap
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
from mcp.types import ToolAnnotations

from ..core import config as paths
from ..core.config import Config
from ..core.db import GatewayDB
from ..guard import paths as fs_guard
from ..guard.shell import scrub_egress_text
from ..guard.snapshots import SnapshotStore
from ..mounts import MountManager
from ..tools import fs as fs_tools
from ..tools.system import run_shell
from . import adapters, jobs

MAX_WORKFLOW_CALLS = 64
MAX_WAIT_SECONDS = 45.0
MAX_EVENTS = 200

_FORBIDDEN_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.ClassDef,
    ast.Delete,
    ast.With,
    ast.AsyncWith,
    ast.TryStar,
)
_FORBIDDEN_NAMES = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "breakpoint",
        "input",
        "type",
        "object",
        "super",
    }
)
_SAFE_BUILTINS: dict[str, Any] = {
    "None": None,
    "True": True,
    "False": False,
    "len": len,
    "min": min,
    "max": max,
    "sum": sum,
    "abs": abs,
    "round": round,
    "sorted": sorted,
    "reversed": reversed,
    "enumerate": enumerate,
    "zip": zip,
    "range": range,
    "list": list,
    "dict": dict,
    "set": set,
    "tuple": tuple,
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "isinstance": isinstance,
    "any": any,
    "all": all,
    "Exception": Exception,
    "ValueError": ValueError,
    "RuntimeError": RuntimeError,
    "json": json,
}

_SCOPE_CTX: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "dg_wf_scope", default=()
)


class WorkflowScriptError(Exception):
    """Raised when a workflow script violates the AST sandbox or runtime limits."""


def validate_workflow_script(source: str) -> Any:
    """Validate script via AST whitelist and compile an async `__dg_wf__` entrypoint."""
    if not isinstance(source, str) or not source.strip():
        raise WorkflowScriptError("workflow script must be non-empty")
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise WorkflowScriptError(f"syntax error at line {exc.lineno}: {exc.msg}") from exc

    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN_NODES):
            raise WorkflowScriptError(f"disallowed syntax in workflow: {type(node).__name__}")
        if isinstance(node, ast.Name) and (node.id.startswith("_") or node.id in _FORBIDDEN_NAMES):
            raise WorkflowScriptError(f"disallowed identifier in workflow: {node.id!r}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise WorkflowScriptError(f"disallowed private attribute access: .{node.attr}")
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("_"):
            raise WorkflowScriptError(f"disallowed function name: {node.name!r}")

    wrapped = (
        "async def __dg_wf__(\n"
        "    agent, parallel, pipeline, phase, shell, log, args,\n"
        "    fs_read, fs_list, fs_search, fs_write, fs_edit, mount_call,\n"
        "):\n"
        + textwrap.indent(source, "    ")
        + "\n"
    )
    code = compile(wrapped, "<dg-workflow>", "exec")
    ns: dict[str, Any] = {"__builtins__": _SAFE_BUILTINS}
    exec(code, ns, ns)  # noqa: S102 - AST-validated restricted namespace
    return ns["__dg_wf__"]


def _resolve_named_script(name: str, cwd: str | None) -> tuple[str | None, str | None]:
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None, f"invalid workflow name: {name!r}"
    candidates: list[Path] = []
    if cwd:
        candidates.append(Path(cwd) / ".workflows" / f"{name}.py")
    candidates.append(paths.workflows_dir() / f"{name}.py")
    for p in candidates:
        if p.is_file():
            return p.read_text(encoding="utf-8"), None
    return None, f"workflow not found: {name!r}"


def _resolve_rel_path(raw: str, base_cwd: str | None) -> str:
    if not raw or not base_cwd:
        return raw
    if raw.startswith(("/", "~")):
        return raw
    return str(Path(base_cwd) / raw)


def _scrub_obj(value: Any) -> Any:
    if isinstance(value, str):
        return scrub_egress_text(value)
    if isinstance(value, list):
        return [_scrub_obj(v) for v in value]
    if isinstance(value, dict):
        return {k: _scrub_obj(v) for k, v in value.items()}
    return value


class _WorkflowRunContext:
    def __init__(
        self,
        *,
        run_id: str,
        cfg: Config,
        db: GatewayDB,
        job_manager: jobs.JobManager,
        base_cwd: str | None,
        mode: str,
        args: dict[str, Any],
        mounts: MountManager | None = None,
        snapshots: SnapshotStore | None = None,
    ):
        self.run_id = run_id
        self.cfg = cfg
        self.db = db
        self.job_manager = job_manager
        self.base_cwd = base_cwd
        self.mode = mode
        self.args = args
        self._mounts = mounts
        self._snapshots = snapshots or SnapshotStore(
            db, retention_days=cfg.policy.snapshotRetentionDays
        )
        self._step_counters: dict[tuple[str, ...], int] = {}
        self._phase_counters: dict[tuple[str, ...], int] = {}
        self._call_count = 0
        self._events: list[dict[str, Any]] = []
        self._workspaces: dict[str, dict[str, str]] = {}
        self._active_jobs: set[str] = set()
        self._lock = asyncio.Lock()

        prev = db.get_workflow_run(run_id)
        if prev:
            with contextlib.suppress(ValueError):
                loaded = json.loads(prev.get("events_json") or "[]")
                if isinstance(loaded, list):
                    self._events = loaded
        for st in db.get_workflow_steps(run_id):
            if st["kind"] == "workspace" and st["status"] == "completed" and st.get("output_json"):
                ws_name = st["step_key"].removeprefix("ws:")
                with contextlib.suppress(ValueError):
                    self._workspaces[ws_name] = json.loads(st["output_json"])

    def log(self, *values: Any) -> None:
        text = " ".join(
            v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) for v in values
        )
        self._record_event("log", scrub_egress_text(text))

    def _record_event(self, kind: str, message: str) -> None:
        seq = (self._events[-1]["seq"] + 1) if self._events else 1
        self._events.append(
            {"seq": seq, "ts": round(time.time(), 3), "kind": kind, "message": message}
        )
        if len(self._events) > MAX_EVENTS:
            self._events = self._events[-MAX_EVENTS:]
        self.db.update_workflow_run(
            self.run_id, events_json=json.dumps(self._events, ensure_ascii=False)
        )

    def _next_step_key(self, kind: str) -> str:
        scope = _SCOPE_CTX.get()
        idx = self._step_counters.get(scope, 0)
        self._step_counters[scope] = idx + 1
        return "/".join((*scope, f"{idx}:{kind}"))

    def _count_call(self) -> None:
        self._call_count += 1
        if self._call_count > MAX_WORKFLOW_CALLS:
            raise WorkflowScriptError(f"workflow exceeded max {MAX_WORKFLOW_CALLS} primitive calls")

    async def _await_job(self, job_id: str) -> dict[str, Any]:
        self._active_jobs.add(job_id)
        try:
            while True:
                res = await anyio.to_thread.run_sync(self.job_manager.wait, [job_id], 2.0)
                if not res.get("ok"):
                    raise RuntimeError(res.get("error", "job wait failed"))
                item = res["jobs"][0]
                if item["state"] in jobs.TERMINAL_STATES:
                    return item
        finally:
            self._active_jobs.discard(job_id)

    async def _run_job_to_value(
        self,
        *,
        step_key: str,
        target: str,
        prompt: str,
        mode: str,
        model: str | None,
        cwd: str | None,
        use_worktree: bool,
        resume_job_id: str | None,
        schema: dict[str, Any] | None,
        effort: str | None = None,
    ) -> Any:
        start_res = await anyio.to_thread.run_sync(
            lambda: self.job_manager.start(
                agent=target,
                prompt=prompt,
                cwd=cwd,
                mode=mode,
                model=model,
                worktree=use_worktree,
                resume_job_id=resume_job_id,
                output_schema=schema,
                effort=effort,
            )
        )
        if not start_res.get("ok"):
            raise RuntimeError(start_res.get("error", "job start failed"))
        job_id = str(start_res["job_id"])
        self.db.put_workflow_step(self.run_id, step_key, "agent", "running", job_id=job_id)
        done = await self._await_job(job_id)
        if done["state"] != "done":
            raise RuntimeError(done.get("error") or f"agent job {job_id} {done['state']}")
        text = str(done.get("result") or "")
        if schema is None:
            return text

        ok_json, parsed, json_err = adapters.extract_json_value(text)
        schema_err = adapters.validate_json_schema(parsed, schema) if ok_json else json_err
        if schema_err is None:
            return parsed

        if done.get("session_id"):
            repair_prompt = (
                f"Your previous answer failed JSON Schema validation ({schema_err}).\n"
                f"Reply ONLY with valid JSON matching: {json.dumps(schema)}"
            )
            rep_start = await anyio.to_thread.run_sync(
                lambda: self.job_manager.start(
                    prompt=repair_prompt,
                    mode="read_only",
                    resume_job_id=job_id,
                    output_schema=schema,
                )
            )
            if rep_start.get("ok"):
                rep_done = await self._await_job(str(rep_start["job_id"]))
                if rep_done["state"] == "done":
                    raw_res = str(rep_done.get("result") or "")
                    ok2, parsed2, err2 = adapters.extract_json_value(raw_res)
                    serr2 = adapters.validate_json_schema(parsed2, schema) if ok2 else err2
                    if serr2 is None:
                        return parsed2
                    schema_err = serr2
        raise RuntimeError(f"schema validation failed: {schema_err}")

    async def _resolve_workspace_cwd(
        self, workspace: str | None, create_worktree: bool
    ) -> tuple[str | None, bool]:
        if workspace is None:
            return self.base_cwd, create_worktree
        if not re_workspace_ok(workspace):
            raise WorkflowScriptError(f"invalid workspace name: {workspace!r}")
        async with self._lock:
            if ws := self._workspaces.get(workspace):
                return ws["cwd"], False
            if self.mode == "read_only":
                raise WorkflowScriptError("read_only workflow cannot create a write workspace")
            if not self.base_cwd:
                raise WorkflowScriptError(
                    "named workspace requires workflow `cwd` inside a git repo"
                )
            wt_cwd, wt_root, branch, err = await anyio.to_thread.run_sync(
                adapters.create_job_worktree, self.base_cwd, f"{self.run_id}-{workspace}"
            )
            if err is not None:
                raise RuntimeError(err)
            meta = {"cwd": wt_cwd, "worktree_path": wt_root, "branch": branch}
            self._workspaces[workspace] = meta
            self.db.put_workflow_step(
                self.run_id,
                f"ws:{workspace}",
                "workspace",
                "completed",
                output_json=json.dumps(meta),
            )
            return wt_cwd, False

    async def agent(
        self,
        prompt: str,
        *,
        target: str,
        mode: str | None = None,
        model: str | None = None,
        worktree: bool = False,
        workspace: str | None = None,
        resume_job_id: str | None = None,
        schema: dict[str, Any] | None = None,
        effort: str | None = None,
        label: str | None = None,
    ) -> Any:
        self._count_call()
        if effort is not None and not adapters.is_valid_effort(effort):
            raise WorkflowScriptError(
                f"effort must be 1..32 chars matching [A-Za-z0-9_.-], got {effort!r}"
            )
        step_key = self._next_step_key(label or "agent")
        cached = self.db.get_workflow_step(self.run_id, step_key)
        if cached and cached["status"] == "completed" and cached.get("output_json") is not None:
            self._record_event("cache_hit", step_key)
            return json.loads(cached["output_json"])

        eff_mode = mode or self.mode
        if self.mode == "read_only" and (eff_mode != "read_only" or worktree or workspace):
            raise WorkflowScriptError("read_only workflow cannot spawn workspace_write or worktree")

        eff_cwd, eff_worktree = await self._resolve_workspace_cwd(workspace, worktree)
        try:
            value = await self._run_job_to_value(
                step_key=step_key,
                target=target,
                prompt=prompt,
                mode=eff_mode,
                model=model,
                cwd=eff_cwd,
                use_worktree=eff_worktree,
                resume_job_id=resume_job_id,
                schema=schema,
                effort=effort,
            )
        except Exception as exc:
            self.db.put_workflow_step(self.run_id, step_key, "agent", "failed", error=str(exc))
            raise
        self.db.put_workflow_step(
            self.run_id,
            step_key,
            "agent",
            "completed",
            output_json=json.dumps(value, ensure_ascii=False),
        )
        return value

    async def shell(
        self, cmd: str, *, cwd: str | None = None, workspace: str | None = None, timeout: float = 60
    ) -> dict[str, Any]:
        self._count_call()
        if self.mode != "workspace_write":
            raise WorkflowScriptError("shell() inside workflow requires mode='workspace_write'")
        step_key = self._next_step_key("shell")
        cached = self.db.get_workflow_step(self.run_id, step_key)
        if cached and cached["status"] == "completed" and cached.get("output_json") is not None:
            self._record_event("cache_hit", step_key)
            return json.loads(cached["output_json"])

        eff_cwd = cwd or (await self._resolve_workspace_cwd(workspace, False))[0]
        res = _scrub_obj(await anyio.to_thread.run_sync(run_shell, self.cfg, cmd, eff_cwd, timeout))
        if not res.get("ok") or res.get("timed_out") or res.get("exit_code") != 0:
            err_tail = str(res.get("stderr", ""))[:200]
            err_msg = res.get("error") or f"exit={res.get('exit_code')}: {err_tail}"
            self.db.put_workflow_step(self.run_id, step_key, "shell", "failed", error=err_msg)
            return res
        self.db.put_workflow_step(
            self.run_id,
            step_key,
            "shell",
            "completed",
            output_json=json.dumps(res, ensure_ascii=False),
        )
        return res

    # --- Code Mode Native Primitives (fs_read, fs_list, fs_search, fs_write, fs_edit, mount_call)

    async def fs_read(
        self,
        path: str = "",
        *,
        max_bytes: int = fs_tools.MAX_READ_BYTES,
        offset: int = 0,
        start_line: int | None = None,
        end_line: int | None = None,
        paths: list[str] | None = None,
        ocr: bool = False,
    ) -> dict[str, Any]:
        self._count_call()
        eff_path = _resolve_rel_path(path, self.base_cwd) if path else ""
        eff_paths = (
            [_resolve_rel_path(p, self.base_cwd) for p in paths] if paths is not None else None
        )
        res = await anyio.to_thread.run_sync(
            lambda: fs_tools.fs_read(
                self.cfg,
                eff_path,
                max_bytes=max_bytes,
                offset=offset,
                start_line=start_line,
                end_line=end_line,
                paths=eff_paths,
                ocr=ocr,
            )
        )
        return _scrub_obj(res)

    async def fs_list(
        self, path: str = "", *, limit: int = fs_tools.MAX_LIST_ENTRIES, depth: int = 1
    ) -> dict[str, Any]:
        self._count_call()
        target = _resolve_rel_path(path, self.base_cwd) if path else (self.base_cwd or "~")
        res = await anyio.to_thread.run_sync(
            lambda: fs_tools.fs_list(self.cfg, target, limit=limit, depth=depth)
        )
        return _scrub_obj(res)

    async def fs_search(
        self, query: str, *, path: str = "", limit: int = 200
    ) -> dict[str, Any]:
        self._count_call()
        target = _resolve_rel_path(path, self.base_cwd) if path else (self.base_cwd or "")
        res = await anyio.to_thread.run_sync(
            lambda: fs_tools.fs_search(self.cfg, query, path=target, limit=limit)
        )
        return _scrub_obj(res)

    async def fs_write(
        self, path: str, content: str, *, append: bool = False
    ) -> dict[str, Any]:
        self._count_call()
        if self.mode != "workspace_write":
            raise WorkflowScriptError("fs_write() inside workflow requires mode='workspace_write'")
        step_key = self._next_step_key("fs_write")
        cached = self.db.get_workflow_step(self.run_id, step_key)
        if cached and cached["status"] == "completed" and cached.get("output_json") is not None:
            self._record_event("cache_hit", step_key)
            return json.loads(cached["output_json"])
        target = _resolve_rel_path(path, self.base_cwd)
        res = await anyio.to_thread.run_sync(
            lambda: fs_tools.fs_write(
                self.cfg, target, content, append=append, snapshots=self._snapshots
            )
        )
        status = "completed" if res.get("ok") else "failed"
        self.db.put_workflow_step(
            self.run_id,
            step_key,
            "fs_write",
            status,
            output_json=json.dumps(res, ensure_ascii=False) if res.get("ok") else None,
            error=str(res.get("error") or "") if not res.get("ok") else None,
        )
        return res

    async def fs_edit(
        self, path: str, old_text: str, new_text: str, *, replace_all: bool = False
    ) -> dict[str, Any]:
        self._count_call()
        if self.mode != "workspace_write":
            raise WorkflowScriptError("fs_edit() inside workflow requires mode='workspace_write'")
        step_key = self._next_step_key("fs_edit")
        cached = self.db.get_workflow_step(self.run_id, step_key)
        if cached and cached["status"] == "completed" and cached.get("output_json") is not None:
            self._record_event("cache_hit", step_key)
            return json.loads(cached["output_json"])
        target = _resolve_rel_path(path, self.base_cwd)
        res = await anyio.to_thread.run_sync(
            lambda: fs_tools.fs_edit(
                self.cfg,
                target,
                old_text,
                new_text,
                replace_all=replace_all,
                snapshots=self._snapshots,
            )
        )
        status = "completed" if res.get("ok") else "failed"
        self.db.put_workflow_step(
            self.run_id,
            step_key,
            "fs_edit",
            status,
            output_json=json.dumps(res, ensure_ascii=False) if res.get("ok") else None,
            error=str(res.get("error") or "") if not res.get("ok") else None,
        )
        return res

    async def mount_call(
        self, tool: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self._count_call()
        if self._mounts is None:
            return {"ok": False, "error": "mount manager unavailable in this context"}
        if self.mode == "read_only" and not self._mounts.is_tool_read_only(tool):
            raise WorkflowScriptError(
                f"mount_call({tool!r}) requires mode='workspace_write' for non-read-only tools"
            )
        if tool.strip() in ("gui.session_begin", "session_begin") or (
            arguments and "gui_session_id" in arguments
        ):
            raise WorkflowScriptError("GUI task handles are not supported in persisted workflows")
        res = await self._mounts.call_any(tool, arguments or {})
        texts = [
            scrub_egress_text(item.text)
            for item in (res.content or [])
            if getattr(item, "type", None) == "text"
            and isinstance(getattr(item, "text", None), str)
        ]
        if len(texts) == 1 and texts[0].lstrip().startswith("{"):
            with contextlib.suppress(ValueError):
                parsed = json.loads(texts[0])
                if isinstance(parsed, dict):
                    return parsed
        return {"ok": not bool(res.is_error), "text": "\n".join(texts)}

    async def phase(self, name: str, fn: Callable[[], Any]) -> Any:
        scope = _SCOPE_CTX.get()
        idx = self._phase_counters.get(scope, 0)
        self._phase_counters[scope] = idx + 1
        token = _SCOPE_CTX.set((*scope, f"ph:{idx}:{name}"))
        self._record_event("phase_start", name)
        try:
            res = fn()
            if asyncio.iscoroutine(res):
                res = await res
            self._record_event("phase_end", name)
            return res
        finally:
            _SCOPE_CTX.reset(token)

    async def parallel(
        self, items: list[Any], worker: Callable[..., Any], concurrency: int = 2
    ) -> list[dict[str, Any]]:
        sem = asyncio.Semaphore(max(1, min(int(concurrency), 8)))
        scope = _SCOPE_CTX.get()
        p_idx = self._step_counters.get(scope, 0)
        self._step_counters[scope] = p_idx + 1

        async def _one(i: int, item: Any) -> dict[str, Any]:
            tok = _SCOPE_CTX.set((*scope, f"par:{p_idx}:{i}"))
            try:
                async with sem:
                    val = _invoke_positional(worker, item, i)
                    if asyncio.iscoroutine(val):
                        val = await val
                    return {"ok": True, "value": val}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            finally:
                _SCOPE_CTX.reset(tok)

        return list(await asyncio.gather(*(_one(i, it) for i, it in enumerate(items))))

    async def pipeline(
        self, items: list[Any], *stages: Callable[..., Any], concurrency: int = 2
    ) -> list[dict[str, Any]]:
        async def _item_pipe(item: Any, idx: int) -> Any:
            val = item
            for stage in stages:
                out = _invoke_positional(stage, val, item, idx)
                if asyncio.iscoroutine(out):
                    out = await out
                val = out
            return val

        return await self.parallel(items, _item_pipe, concurrency=concurrency)


def re_workspace_ok(name: str) -> bool:
    return bool(name) and len(name) <= 64 and all(c.isalnum() or c in "_-" for c in name)


def _invoke_positional(fn: Callable[..., Any], *candidates: Any) -> Any:
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return fn(candidates[0])
    if any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params):
        return fn(*candidates)
    n = min(len(params), len(candidates))
    if n == 2 and len(candidates) == 3 and params[1].name in ("idx", "index", "i"):
        return fn(candidates[0], candidates[2])
    return fn(*candidates[:n])


class WorkflowManager:
    """Executes and persists AST-restricted workflows on top of JobManager + GatewayDB."""

    def __init__(
        self,
        cfg: Config,
        db: GatewayDB,
        job_manager: jobs.JobManager,
        *,
        mounts: MountManager | None = None,
        snapshots: SnapshotStore | None = None,
    ):
        self._cfg = cfg
        self._db = db
        self._job_manager = job_manager
        self._mounts = mounts
        self._snapshots = snapshots
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._done_events: dict[str, asyncio.Event] = {}
        self._ctxs: dict[str, _WorkflowRunContext] = {}

    @property
    def db(self) -> GatewayDB:
        return self._db

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()

    def summary_counts(self) -> dict[str, int]:
        c = self._db.count_workflows_by_state()
        return {"running": c.get("running", 0), "completed": c.get("completed", 0)}

    async def run(
        self,
        script: str = "",
        name: str = "",
        args: dict[str, Any] | None = None,
        cwd: str | None = None,
        mode: str = "read_only",
        resume_id: str | None = None,
        wait_seconds: float = 25.0,
    ) -> dict[str, Any]:
        if resume_id:
            prev = self._db.get_workflow_run(resume_id)
            if prev is None:
                return {"ok": False, "error": f"unknown workflow resume_id: {resume_id}"}
            if prev["state"] == "running" and resume_id in self._tasks:
                return {"ok": False, "error": f"workflow {resume_id} is already running"}
            run_id = resume_id
            eff_script = prev["script"]
            eff_name = prev.get("name")
            eff_cwd = prev.get("cwd")
            eff_mode = prev["mode"]
            eff_args = json.loads(prev["args_json"])
            if eff_cwd:
                _, cwd_err = fs_guard.resolve_workdir(
                    self._cfg, eff_cwd, write=(eff_mode == "workspace_write")
                )
                if cwd_err is not None:
                    return cwd_err
        else:
            if mode not in jobs.VALID_MODES:
                return {"ok": False, "error": f"mode must be one of {sorted(jobs.VALID_MODES)}"}
            eff_cwd, cwd_err = fs_guard.resolve_workdir(
                self._cfg, cwd, write=(mode == "workspace_write")
            )
            if cwd_err is not None:
                return cwd_err
            if script and name:
                return {"ok": False, "error": "pass either `script` or `name`, not both"}
            if name:
                loaded, err = _resolve_named_script(name, eff_cwd)
                if loaded is None:
                    return {"ok": False, "error": err or "workflow not found"}
                eff_script = loaded
            else:
                eff_script = script
            eff_name = name or None
            eff_mode = mode
            eff_args = dict(args or {})
            run_id = f"wf_{secrets.token_hex(5)}"

        try:
            entry_fn = validate_workflow_script(eff_script)
        except WorkflowScriptError as exc:
            return {"ok": False, "error": f"invalid workflow script: {exc}"}

        self._db.upsert_workflow_run(
            {
                "id": run_id,
                "name": eff_name,
                "script": eff_script,
                "args_json": json.dumps(eff_args, ensure_ascii=False),
                "cwd": eff_cwd,
                "mode": eff_mode,
                "state": "running",
                "created_at": time.time(),
            }
        )
        ctx = _WorkflowRunContext(
            run_id=run_id,
            cfg=self._cfg,
            db=self._db,
            job_manager=self._job_manager,
            base_cwd=eff_cwd,
            mode=eff_mode,
            args=eff_args,
            mounts=self._mounts,
            snapshots=self._snapshots,
        )
        done_ev = asyncio.Event()
        self._ctxs[run_id] = ctx
        self._done_events[run_id] = done_ev
        self._tasks[run_id] = asyncio.create_task(self._execute(run_id, entry_fn, ctx, done_ev))

        wait = max(0.0, min(float(wait_seconds), MAX_WAIT_SECONDS))
        if wait > 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(done_ev.wait(), timeout=wait)
        return self._format_run_payload(run_id)

    async def _execute(
        self, run_id: str, entry_fn: Callable[..., Any], ctx: _WorkflowRunContext, ev: asyncio.Event
    ) -> None:
        try:
            result = await entry_fn(
                ctx.agent,
                ctx.parallel,
                ctx.pipeline,
                ctx.phase,
                ctx.shell,
                ctx.log,
                ctx.args,
                ctx.fs_read,
                ctx.fs_list,
                ctx.fs_search,
                ctx.fs_write,
                ctx.fs_edit,
                ctx.mount_call,
            )
            encoded = json.dumps(_scrub_obj(result), ensure_ascii=False)
            self._db.update_workflow_run(
                run_id, state="completed", result_json=encoded, finished_at=time.time()
            )
        except asyncio.CancelledError:
            self._db.update_workflow_run(
                run_id, state="cancelled", error="cancelled by user", finished_at=time.time()
            )
        except Exception as exc:
            self._db.update_workflow_run(
                run_id,
                state="failed",
                error=scrub_egress_text(f"{type(exc).__name__}: {exc}"),
                finished_at=time.time(),
            )
        finally:
            self._tasks.pop(run_id, None)
            self._ctxs.pop(run_id, None)
            ev.set()

    def _format_run_payload(
        self, run_id: str, *, after_seq: int = 0, include_steps: bool = False
    ) -> dict[str, Any]:
        row = self._db.get_workflow_run(run_id)
        if row is None:
            return {"ok": False, "error": f"unknown workflow_id: {run_id}"}
        steps = self._db.get_workflow_steps(run_id)
        raw_ev = json.loads(row.get("events_json") or "[]")
        events = [e for e in raw_ev if e.get("seq", 0) > after_seq]
        completed = sum(
            1 for s in steps if s["status"] == "completed" and s["kind"] != "workspace"
        )
        out: dict[str, Any] = {
            "ok": True,
            "workflow_id": run_id,
            "state": row["state"],
            "mode": row["mode"],
            "steps_completed": completed,
            "events": events,
            "next_check_seconds": 10 if row["state"] == "running" else 0,
        }
        if row.get("name"):
            out["name"] = row["name"]
        if row.get("result_json") is not None:
            out["result"] = json.loads(row["result_json"])
        if row.get("error"):
            out["error"] = row["error"]
        if include_steps:
            out["steps"] = [
                {
                    "step_key": s["step_key"],
                    "kind": s["kind"],
                    "status": s["status"],
                    "job_id": s.get("job_id"),
                    "error": s.get("error"),
                }
                for s in steps
            ]
        return out

    async def status(
        self,
        workflow_id: str = "",
        wait_seconds: float = 0.0,
        after_seq: int = 0,
        limit: int = 20,
    ) -> dict[str, Any]:
        if not workflow_id:
            cap = max(1, min(int(limit), 100))
            return {
                "ok": True,
                "workflows": [
                    {
                        "id": r["id"],
                        "name": r.get("name"),
                        "mode": r["mode"],
                        "state": r["state"],
                        "created_at": r["created_at"],
                        "finished_at": r.get("finished_at"),
                        "error": r.get("error"),
                    }
                    for r in self._db.recent_workflow_runs(cap)
                ],
            }
        wait = max(0.0, min(float(wait_seconds), MAX_WAIT_SECONDS))
        if wait > 0 and (ev := self._done_events.get(workflow_id)) is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ev.wait(), timeout=wait)
        return self._format_run_payload(workflow_id, after_seq=after_seq, include_steps=True)

    async def cancel(self, workflow_id: str) -> dict[str, Any]:
        row = self._db.get_workflow_run(workflow_id)
        if row is None:
            return {"ok": False, "error": f"unknown workflow_id: {workflow_id}"}
        if ctx := self._ctxs.get(workflow_id):
            for jid in list(ctx._active_jobs):
                await anyio.to_thread.run_sync(self._job_manager.cancel, jid)
        if task := self._tasks.get(workflow_id):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        elif row["state"] == "running":
            self._db.update_workflow_run(
                workflow_id, state="cancelled", error="cancelled", finished_at=time.time()
            )
        return self._format_run_payload(workflow_id)


def register(
    server: Any,
    cfg: Config,
    db: GatewayDB,
    job_manager: jobs.JobManager,
    *,
    mounts: MountManager | None = None,
    snapshots: SnapshotStore | None = None,
) -> WorkflowManager:
    manager = WorkflowManager(cfg, db, job_manager, mounts=mounts, snapshots=snapshots)
    rw = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
    ro = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )

    server.register_tool(
        manager.run,
        name="workflow.run",
        title="Run multi-agent workflow",
        annotations=rw,
        description=(
            "Run a persisted AST-sandboxed Python workflow (`script` or named `name` in "
            "DG_HOME/workflows/) with `agent`, `parallel`, `pipeline`, `phase`, `shell`, `log`, "
            "`args`, plus Code Mode native tools (`fs_read`, `fs_list`, `fs_search`, `fs_write`, "
            "`fs_edit`, `mount_call`). Supports `mode` (read_only|workspace_write), `resume_id`, "
            "and `wait_seconds`."
        ),
    )
    server.register_tool(
        manager.status,
        name="workflow.status",
        title="Workflow status or list",
        annotations=ro,
        description=(
            "Inspect a workflow run (steps/events/result, optional `wait_seconds` <= 45s), "
            "or omit `workflow_id` to list recent workflows."
        ),
    )
    server.register_tool(
        manager.cancel,
        name="workflow.cancel",
        title="Cancel workflow",
        annotations=rw,
        description="Cancel a running workflow and any active child agent jobs.",
    )
    return manager
