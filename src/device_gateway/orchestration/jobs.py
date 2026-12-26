"""job.* async agent jobs (L1-L3): structured CLIs, profiles, resume, worktree, wait, caffeinate."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

from ..core import config as paths
from ..core.config import Config
from ..core.db import GatewayDB
from ..guard import paths as fs_guard
from ..guard import shell as shell_policy
from ..guard.snapshots import capture_git_checkpoint
from . import adapters

log = logging.getLogger(__name__)
MAX_STATUS_OUTPUT = 8192
MAX_OUTPUT_CHUNK = 65536
NEXT_CHECK_RUNNING = 20
TERMINAL_STATES = frozenset({"done", "failed", "cancelled"})
VALID_MODES = frozenset({"read_only", "workspace_write"})
MAX_RETAINED_TERMINAL_JOBS = 200
_CAFFEINATE_BIN = "/usr/bin/caffeinate"


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_exit_file(job_id: str) -> int | None:
    try:
        return int(paths.job_exit_path(job_id).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _read_log_slice(log_path: str, cursor: int, cap: int) -> tuple[str, int, bool]:
    try:
        with open(log_path, "rb") as fh:
            fh.seek(max(0, cursor))
            data = fh.read(cap)
            text = shell_policy.scrub_egress_text(data.decode("utf-8", "replace"))
            return text, max(0, cursor) + len(data), fh.read(1) == b""
    except OSError:
        return "", cursor, True


def _job_summary(cfg: Config, row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "job_id": row["id"],
        "agent": row["agent"],
        "mode": row.get("mode") or "workspace_write",
        "state": row["state"],
        "log_path": row["log_path"],
    }
    keys = (
        "profile",
        "skill",
        "model",
        "session_id",
        "worktree_path",
        "branch",
        "git_snapshot_ref",
        "error",
        "effort",
        "error_kind",
        "hint",
    )
    for key in keys:
        if row.get(key) is not None:
            out[key] = row[key]
    if row["state"] in ("done", "failed") and row.get("exit_code") is not None:
        out["exit_code"] = row["exit_code"]
    if row.get("result") is not None:
        out["result"] = row["result"]
    if prog := adapters.extract_job_progress(cfg, row):
        out["progress"] = prog
    return out


class JobManager:
    """Spawns/reaps jobs, holds caffeinate while active, and dispatches the FIFO queue."""

    def __init__(self, cfg: Config, db: GatewayDB | None = None):
        self._cfg = cfg
        self._max = cfg.jobs.maxConcurrent
        self._owns_db = db is None
        self._db = db or GatewayDB(paths.gateway_db())
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._caffeinate_proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.RLock()
        self._state_cv = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def db(self) -> GatewayDB:
        return self._db

    def start_worker(self) -> None:
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="dg-jobs", daemon=True)
            self._thread.start()

    def _sync_caffeinate_locked(self, has_running: bool) -> None:
        if sys.platform != "darwin" or not os.path.isfile(_CAFFEINATE_BIN):
            return
        if has_running and not self._stop.is_set():
            if self._caffeinate_proc is None or self._caffeinate_proc.poll() is not None:
                with contextlib.suppress(OSError):
                    self._caffeinate_proc = subprocess.Popen(  # noqa: S603
                        [_CAFFEINATE_BIN, "-i", "-w", str(os.getpid())],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
        elif self._caffeinate_proc is not None:
            proc = self._caffeinate_proc
            self._caffeinate_proc = None
            with contextlib.suppress(OSError):
                proc.terminate()
                proc.wait(timeout=1.0)

    def close(self) -> None:
        self._stop.set()
        self._wakeup.set()
        with self._lock:
            self._sync_caffeinate_locked(False)
            self._state_cv.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        for proc in self._procs.values():
            proc.poll()
        if self._owns_db:
            self._db.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            has_untracked = False
            try:
                has_untracked = self._tick_step()
            except Exception:
                log.exception("jobs worker tick failed")
            self._wakeup.wait(timeout=1.0 if has_untracked else 300.0)
            self._wakeup.clear()

    def _wait_proc(self, proc: subprocess.Popen[bytes]) -> None:
        with contextlib.suppress(Exception):
            proc.wait()
        if self._stop.is_set():
            return
        with self._lock:
            if self._stop.is_set():
                return
            with contextlib.suppress(sqlite3.ProgrammingError):
                _, still = self._reconcile_running_locked()
                self._dispatch_locked(len(still))
        self._wakeup.set()

    def _tick_step(self) -> bool:
        with self._lock:
            _, still_running = self._reconcile_running_locked()
            self._dispatch_locked(len(still_running))
            return any(r["id"] not in self._procs for r in still_running)

    def tick(self) -> None:
        self._tick_step()

    def recover(self) -> dict[str, int]:
        with self._lock:
            counts, still = self._reconcile_running_locked()
            self._dispatch_locked(len(still))
            return counts

    def _reconcile_running_locked(self) -> tuple[dict[str, int], list[dict[str, Any]]]:
        counts = {"recovered": 0, "finished": 0, "lost": 0}
        still_running: list[dict[str, Any]] = []
        changed = False
        for jid, proc in list(self._procs.items()):
            row = self._db.get_job(jid)
            if (row is None or row["state"] in TERMINAL_STATES) and proc.poll() is not None:
                self._procs.pop(jid, None)
        for row in self._db.jobs_by_state("running"):
            jid = row["id"]
            if (proc := self._procs.get(jid)) is not None:
                if (rc := proc.poll()) is None:
                    counts["recovered"] += 1
                    still_running.append(row)
                    continue
                self._procs.pop(jid, None)
            elif (rc := _read_exit_file(jid)) is None:
                if _pid_alive(row["pid"]):
                    counts["recovered"] += 1
                    still_running.append(row)
                    continue
                self._db.update_job(
                    jid,
                    state="failed",
                    finished_at=time.time(),
                    error="process disappeared without a recorded exit code (killed while down?)",
                    error_kind="lost",
                )
                counts["lost"] += 1
                changed = True
                continue
            sid, result = adapters.parse_job_output(self._cfg, row)
            fields: dict[str, Any] = {
                "state": "done" if rc == 0 else "failed",
                "exit_code": rc,
                "session_id": sid or row.get("session_id"),
                "result": result,
                "finished_at": time.time(),
            }
            if rc != 0:
                err_kind, err_msg, err_hint = adapters.classify_job_failure(self._cfg, row, rc)
                fields["error_kind"] = err_kind
                fields["error"] = err_msg
                fields["hint"] = err_hint
            self._db.update_job(jid, **fields)
            counts["finished"] += 1
            changed = True
        self._sync_caffeinate_locked(bool(still_running))
        if changed:
            self._state_cv.notify_all()
        return counts, still_running

    def start(
        self,
        agent: str = "",
        prompt: str = "",
        cwd: str | None = None,
        skill: str | None = None,
        resume_job_id: str | None = None,
        mode: str | None = None,
        model: str | None = None,
        worktree: bool = False,
        request_id: str | None = None,
        output_schema: dict[str, Any] | None = None,
        effort: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            return {"ok": False, "error": "prompt must be a non-empty string"}
        if effort is not None and not adapters.is_valid_effort(effort):
            return {
                "ok": False,
                "error": (
                    "effort must be 1..32 chars matching [A-Za-z0-9_.-] "
                    f"(e.g. low/high/xhigh/max/thinking), got {effort!r}"
                ),
                "error_kind": "invalid_request",
            }
        if mode is not None and mode not in VALID_MODES:
            return {
                "ok": False,
                "error": f"mode must be one of {sorted(VALID_MODES)}, got {mode!r}",
            }
        if request_id is not None and (not isinstance(request_id, str) or len(request_id) > 128):
            return {"ok": False, "error": "request_id must be a non-empty string <= 128 chars"}

        profile_name: str | None = None
        parent_job_id: str | None = None
        worktree_path: str | None = None
        branch: str | None = None
        eff_extra_args: list[str] | None = None
        job_id = secrets.token_hex(6)

        if resume_job_id:
            parent = self._db.get_job(resume_job_id)
            if parent is None:
                return {"ok": False, "error": f"unknown resume_job_id: {resume_job_id}"}
            if parent["state"] not in TERMINAL_STATES:
                return {
                    "ok": False,
                    "error": (
                        f"job {resume_job_id} is still {parent['state']}; wait or cancel first"
                    ),
                }
            if not parent.get("session_id"):
                return {
                    "ok": False,
                    "error": f"job {resume_job_id} has no resumable session_id",
                    "hint": "only completed native codex/opencode/claude jobs carry session_id.",
                }
            if parent.get("mode") == "read_only" and mode == "workspace_write":
                return {
                    "ok": False,
                    "error": "cannot escalate a read_only job to workspace_write on resume",
                }
            resolved_agent = str(parent["agent"])
            profile_name = parent.get("profile")
            eff_mode = mode or str(parent.get("mode") or "workspace_write")
            eff_model = model or parent.get("model")
            eff_effort = effort if effort is not None else parent.get("effort")
            eff_extra_args = adapters.decode_extra_args(parent.get("extra_args")) or None
            workdir = parent.get("cwd")
            worktree_path = parent.get("worktree_path")
            branch = parent.get("branch")
            parent_job_id = resume_job_id
            eff_prompt = prompt
            _, err = adapters.check_agent_spec(self._cfg, resolved_agent)
            if err is not None:
                return err
        else:
            workdir, cwd_err = fs_guard.resolve_workdir(self._cfg, cwd)
            if cwd_err is not None:
                return {**cwd_err, "error_kind": "policy_denied"}
            profs = {p.name: p for p in adapters.scan_profiles(self._cfg, workdir)}
            if prof := profs.get(agent):
                if prof.args_error:
                    return {
                        "ok": False,
                        "error": f"profile {prof.name!r}: {prof.args_error}",
                        "error_kind": "policy_denied",
                    }
                resolved_agent = prof.agent
                profile_name = prof.name
                eff_mode = mode or prof.mode or "workspace_write"
                eff_model = model or prof.model
                eff_effort = effort if effort is not None else prof.effort
                eff_extra_args = list(prof.args) if prof.args else None
                eff_prompt = f"{prof.instructions}\n\n{prompt}" if prof.instructions else prompt
            else:
                resolved_agent = agent
                eff_mode = mode or "workspace_write"
                eff_model = model
                eff_effort = effort
                eff_prompt = prompt

            _, err = adapters.check_agent_spec(self._cfg, resolved_agent)
            if err is not None:
                return err

        if workdir:
            need_write = eff_mode == "workspace_write" and not worktree and not worktree_path
            _, wd_err = fs_guard.resolve_workdir(self._cfg, workdir, write=need_write)
            if wd_err is not None:
                return {**wd_err, "error_kind": "policy_denied"}

        if adapters.is_builtin_shell(self._cfg, resolved_agent):
            if eff_effort is not None:
                return {
                    "ok": False,
                    "error": "agent='shell' does not support `effort`",
                    "error_kind": "invalid_request",
                    "hint": "omit `effort` for shell jobs.",
                }
            if eff_mode == "read_only":
                return {
                    "ok": False,
                    "error": "agent='shell' cannot run in read_only mode",
                    "error_kind": "invalid_request",
                    "hint": "omit mode or use mode='workspace_write'.",
                }
            decision = shell_policy.evaluate(eff_prompt, self._cfg.policy, cwd=workdir)
            if decision.action == "deny":
                return {
                    "ok": False,
                    "error": "denied by policy",
                    "error_kind": "policy_denied",
                    "rule": decision.rule,
                    "reason": decision.reason,
                    "hint": decision.hint,
                }

        if (
            adapters.is_native_agent(self._cfg, resolved_agent)
            and resolved_agent == "opencode"
            and eff_effort
            and not eff_model
        ):
            return {
                "ok": False,
                "error": "agent='opencode' requires `model` when `effort` is set",
                "error_kind": "invalid_request",
                "hint": (
                    "pass `model='provider/model'` with `effort`, "
                    "or pass `model='provider/model#variant'` directly."
                ),
            }

        if request_id and (existing := self._db.get_job_by_request_id(request_id)):
            if (
                existing["prompt"] != eff_prompt
                or existing["agent"] != resolved_agent
                or existing.get("parent_job_id") != parent_job_id
                or existing.get("model") != eff_model
                or existing.get("effort") != eff_effort
            ):
                return {
                    "ok": False,
                    "error": f"request_id {request_id!r} conflicts with an existing job",
                }
            res = _job_summary(self._cfg, existing)
            res["ok"] = True
            res["deduplicated"] = True
            return res

        if not resume_job_id and worktree:
            if eff_mode == "read_only":
                return {"ok": False, "error": "worktree=true cannot be used with read_only mode"}
            if not workdir:
                return {
                    "ok": False,
                    "error": "worktree=true requires cwd pointing inside a git repository",
                }
            wt_cwd, worktree_path, branch, wt_err = adapters.create_job_worktree(workdir, job_id)
            if wt_err is not None:
                return {"ok": False, "error": wt_err}
            workdir = wt_cwd

        for jid, lp in self._db.prune_terminal_jobs(keep=MAX_RETAINED_TERMINAL_JOBS):
            with contextlib.suppress(OSError):
                Path(lp).unlink(missing_ok=True)
                for p in (
                    paths.job_exit_path(jid),
                    paths.job_last_path(jid),
                    paths.job_schema_path(jid),
                ):
                    p.unlink(missing_ok=True)

        git_snapshot_ref = (
            capture_git_checkpoint(worktree_path or workdir, job_id)
            if eff_mode != "read_only"
            else None
        )

        log_path = paths.job_log_path(job_id)
        paths.jobs_logs_dir().mkdir(parents=True, exist_ok=True)
        self._db.insert_job(
            {
                "id": job_id,
                "agent": resolved_agent,
                "skill": skill,
                "profile": profile_name,
                "mode": eff_mode,
                "model": eff_model,
                "parent_job_id": parent_job_id,
                "request_id": request_id,
                "prompt": eff_prompt,
                "cwd": workdir,
                "worktree_path": worktree_path,
                "branch": branch,
                "state": "queued",
                "output_schema": json.dumps(output_schema) if output_schema is not None else None,
                "effort": eff_effort,
                "extra_args": json.dumps(eff_extra_args) if eff_extra_args else None,
                "git_snapshot_ref": git_snapshot_ref,
                "log_path": str(log_path),
                "created_at": time.time(),
            }
        )
        with self._lock:
            self._dispatch_locked()
        fallback = {"id": job_id, "state": "queued", "log_path": str(log_path)}
        row = self._db.get_job(job_id) or fallback
        state = row["state"]
        payload: dict[str, Any] = {
            "ok": True,
            "job_id": job_id,
            "agent": resolved_agent,
            "mode": eff_mode,
            "log_path": str(log_path),
            "state": state,
        }
        if profile_name:
            payload["profile"] = profile_name
        if eff_model:
            payload["model"] = eff_model
        if worktree_path:
            payload["worktree_path"] = worktree_path
            payload["branch"] = branch
        if git_snapshot_ref:
            payload["git_snapshot_ref"] = git_snapshot_ref
        if parent_job_id:
            payload["parent_job_id"] = parent_job_id
        if eff_effort:
            payload["effort"] = eff_effort
        if state == "queued":
            payload["queued_behind"] = self._db.queued_behind(job_id)
            payload["reason"] = f"concurrency limit reached ({self._max} running); queued FIFO"
        return payload

    def wait(self, job_ids: list[str], timeout: float = 25.0) -> dict[str, Any]:
        """Block until all specified jobs finish or `timeout` seconds elapse (max 45s)."""
        if not isinstance(job_ids, list) or not job_ids or len(job_ids) > 16:
            return {"ok": False, "error": "job_ids must be a list of 1 to 16 job IDs"}
        cap_timeout = max(0.1, min(float(timeout), 45.0))
        deadline = time.monotonic() + cap_timeout
        with self._lock:
            _, still = self._reconcile_running_locked()
            self._dispatch_locked(len(still))
            while True:
                rows = []
                for jid in job_ids:
                    row = self._db.get_job(jid)
                    if row is None:
                        return {"ok": False, "error": f"unknown job_id: {jid}"}
                    rows.append(row)
                if all(r["state"] in TERMINAL_STATES for r in rows):
                    return {
                        "ok": True,
                        "all_done": True,
                        "timed_out": False,
                        "jobs": [_job_summary(self._cfg, r) for r in rows],
                    }
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return {
                        "ok": True,
                        "all_done": False,
                        "timed_out": True,
                        "jobs": [_job_summary(self._cfg, r) for r in rows],
                    }
                self._state_cv.wait(timeout=min(rem, 0.5))
                _, still = self._reconcile_running_locked()
                self._dispatch_locked(len(still))

    def _read(
        self, job_id: str, cursor: int | None, cap: int, *, key: str, poll_hint: bool
    ) -> dict[str, Any]:
        if (row := self._db.get_job(job_id)) is None:
            return {"ok": False, "error": f"unknown job_id: {job_id}", "hint": "use job.start/list"}
        try:
            pos = max(0, int(cursor or 0))
        except (TypeError, ValueError):
            return {"ok": False, "error": f"cursor must be an integer, got {cursor!r}"}
        text, next_cursor, eof = _read_log_slice(row["log_path"], pos, cap)
        payload: dict[str, Any] = {
            "ok": True,
            "job_id": job_id,
            "state": row["state"],
            key: text,
            "next_cursor": next_cursor,
            "eof": eof and row["state"] in TERMINAL_STATES,
            "log_path": row["log_path"],
            "mode": row.get("mode") or "workspace_write",
        }
        opts = (
            "skill",
            "profile",
            "model",
            "session_id",
            "worktree_path",
            "branch",
            "result",
            "error",
            "effort",
            "error_kind",
            "hint",
        )
        for opt in opts:
            if row.get(opt) is not None:
                payload[opt] = row[opt]
        if row["state"] in ("done", "failed") and row.get("exit_code") is not None:
            payload["exit_code"] = row["exit_code"]
        if poll_hint:
            payload["next_check_seconds"] = NEXT_CHECK_RUNNING if row["state"] == "running" else 0
            if prog := adapters.extract_job_progress(self._cfg, row):
                payload["progress"] = prog
        return payload

    def status(
        self, job_id: str, cursor: int | None = None, max_bytes: int = MAX_STATUS_OUTPUT
    ) -> dict[str, Any]:
        cap = max(1, min(int(max_bytes), MAX_OUTPUT_CHUNK))
        return self._read(job_id, cursor, cap, key="new_output", poll_hint=True)

    def output(self, job_id: str, cursor: int | None = None) -> dict[str, Any]:
        return self._read(job_id, cursor, MAX_OUTPUT_CHUNK, key="output", poll_hint=False)

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            if (row := self._db.get_job(job_id)) is None:
                return {"ok": False, "error": f"unknown job_id: {job_id}"}
            if row["state"] in TERMINAL_STATES:
                return {
                    "ok": True,
                    "job_id": job_id,
                    "state": row["state"],
                    "note": "already finished",
                }
            pid = row["pid"] if row["state"] == "running" else None
            proc = self._procs.pop(job_id, None)
            self._db.update_job(job_id, state="cancelled", finished_at=time.time())
            self._state_cv.notify_all()
        if pid:
            self._kill_group(pid, proc)
        with self._lock:
            self._dispatch_locked()
            self._state_cv.notify_all()
        self._wakeup.set()
        return {"ok": True, "job_id": job_id, "state": "cancelled"}

    def list(self, limit: int = 20) -> dict[str, Any]:
        cap = max(1, min(int(limit), 200))
        jobs_out: list[dict[str, Any]] = []
        for r in self._db.recent_jobs(cap):
            preview = r["prompt"].replace("\n", " ")
            if len(preview) > 120:
                preview = preview[:120] + "..."
            item: dict[str, Any] = {
                "id": r["id"],
                "agent": r["agent"],
                "profile": r.get("profile"),
                "skill": r.get("skill"),
                "mode": r.get("mode") or "workspace_write",
                "state": r["state"],
                "session_id": r.get("session_id"),
                "branch": r.get("branch"),
                "exit_code": r.get("exit_code"),
                "created_at": r["created_at"],
                "finished_at": r.get("finished_at"),
                "log_path": r["log_path"],
                "prompt_preview": preview,
            }
            for key in ("model", "effort", "error_kind", "hint"):
                if r.get(key) is not None:
                    item[key] = r[key]
            jobs_out.append(item)
        return {"ok": True, "jobs": jobs_out}

    def summary_counts(self) -> dict[str, int]:
        counts = self._db.count_jobs_by_state()
        return {"running": counts.get("running", 0), "queued": counts.get("queued", 0)}

    def _dispatch_locked(self, running_count: int | None = None) -> None:
        if running_count is None:
            running_count = len(self._db.jobs_by_state("running"))
        slots = self._max - running_count
        spawned = 0
        if slots > 0:
            for row in self._db.jobs_by_state("queued")[:slots]:
                if self._spawn(row):
                    spawned += 1
        self._sync_caffeinate_locked((running_count + spawned) > 0)

    def _spawn(self, row: dict[str, Any]) -> bool:
        parent_sid = None
        if pid_ref := row.get("parent_job_id"):
            parent_sid = (self._db.get_job(pid_ref) or {}).get("session_id")
        inner, env_extra = adapters.build_agent_command(self._cfg, row, session_id=parent_sid)
        ep = shlex.quote(str(paths.job_exit_path(row["id"])))
        script = (
            f"{inner}\n__dg_ec=$?\nprintf %s \"$__dg_ec\" > {ep}.tmp\n"
            f"mv {ep}.tmp {ep}\nexit \"$__dg_ec\""
        )
        env = os.environ.copy()
        env.update(env_extra)
        try:
            log_fh = open(row["log_path"], "ab")  # noqa: SIM115
            try:
                proc = subprocess.Popen(  # noqa: S603
                    ["bash", "-c", script],
                    cwd=row.get("cwd") or None,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=log_fh,
                    start_new_session=True,
                )
            finally:
                log_fh.close()
        except OSError as exc:
            self._db.update_job(
                row["id"], state="failed", finished_at=time.time(), error=f"spawn failed: {exc}"
            )
            self._state_cv.notify_all()
            return False
        self._procs[row["id"]] = proc
        self._db.update_job(row["id"], state="running", pid=proc.pid, started_at=time.time())
        threading.Thread(target=self._wait_proc, args=(proc,), daemon=True).start()
        return True

    @staticmethod
    def _kill_group(pid: int, proc: subprocess.Popen[bytes] | None) -> None:
        if proc is not None and proc.poll() is not None:
            return
        if _pid_alive(pid):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGTERM)
            deadline = time.monotonic() + 0.3
            while time.monotonic() < deadline and _pid_alive(pid):
                if proc is not None and proc.poll() is not None:
                    break
                time.sleep(0.02)
        if _pid_alive(pid):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
        if proc is not None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)


def register(server: Any, cfg: Config, db: GatewayDB | None = None) -> JobManager:
    manager = JobManager(cfg, db=db)
    manager.recover()
    ro = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    rw = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

    server.register_tool(
        manager.start,
        name="job.start",
        title="Start agent job",
        annotations=rw,
        description=(
            "Start a detached async agent job (shell, codex/opencode/claude, profile, or "
            "config template; `shell` = policy-gated shell). Supports `mode` "
            "(read_only|workspace_write), `model`, `effort` (model-native reasoning "
            "level/variant, e.g. low/high/xhigh/max/thinking), `worktree`, `resume_job_id`, "
            "`request_id` (idempotent), and `output_schema`. Returns {ok, job_id, state, "
            "model?, effort?, worktree_path?, branch?}."
        ),
    )
    server.register_tool(
        manager.wait,
        name="job.wait",
        title="Wait for jobs",
        annotations=ro,
        description=(
            "Block (up to 45s) until 1..16 `job_ids` finish and return clean structured results "
            "{ok, all_done, timed_out, jobs: [{job_id, state, result?, session_id?, branch?}]}."
        ),
    )
    server.register_tool(
        manager.status,
        name="job.status",
        title="Job status",
        annotations=ro,
        description=(
            "Poll an async job: {ok, job_id, state, new_output, next_cursor, eof, "
            "next_check_seconds, progress?, result?, session_id?, log_path, exit_code?, error?, "
            "error_kind?, hint?}."
        ),
    )
    server.register_tool(
        manager.output,
        name="job.output",
        title="Job output",
        annotations=ro,
        description=(
            "Fetch raw job log incrementally from byte `cursor` (max 64 KB): "
            "{ok, job_id, state, output, next_cursor, eof, log_path}."
        ),
    )
    server.register_tool(
        manager.cancel,
        name="job.cancel",
        title="Cancel job",
        annotations=rw,
        description=(
            "Cancel a queued or running job (SIGTERM/SIGKILL process group). "
            "Returns {ok, job_id, state}."
        ),
    )
    server.register_tool(
        manager.list,
        name="job.list",
        title="List jobs",
        annotations=ro,
        description="List recent jobs newest first (default 20, max 200): {ok, jobs: [...]}.",
    )
    return manager
