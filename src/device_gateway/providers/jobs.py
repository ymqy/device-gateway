"""job.* async agent jobs (M2, DESIGN.md section 5.2).

A job runs a CLI template (opencode/codex/claude or a config-provided one) as a
detached child process (`start_new_session=True`, i.e. setsid semantics): it
survives gateway restarts and its output streams to DG_HOME/jobs/logs/<id>.log.
State lives in SQLite (DG_HOME/jobs.db). The spawn wrapper also writes the
exit code to jobs/logs/<id>.exit right before the shell exits, so a restarted
gateway can recover jobs that finished while it was down; jobs whose process
vanished without an exit record are corrected to `failed` via a pid liveness
probe.

State machine: queued -> running -> done (exit 0) / failed (non-zero) /
cancelled (job.cancel killed the process group). A single in-gateway worker
thread dispatches queued jobs FIFO as slots free up (jobs.maxConcurrent,
default 2) and reaps finished processes every second.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import shlex
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .. import paths
from ..config import Config

log = logging.getLogger(__name__)

# Built-in non-interactive CLI templates (verified against the installed
# versions 2026-12-01): `opencode run <message>` and `codex exec <prompt>` take
# the prompt as a positional argument; the job's cwd is applied at spawn time
# (Popen cwd), so no CLI-specific --cd/--dir flag is needed. `claude` uses its
# print mode; when the binary is missing job.start returns a structured error.
DEFAULT_AGENT_TEMPLATES: dict[str, str] = {
    "opencode": "opencode run {prompt}",
    "codex": "codex exec {prompt}",
    "claude": "claude -p {prompt}",
}

MAX_STATUS_OUTPUT = 8192  # job.status new_output cap (bytes)
MAX_OUTPUT_CHUNK = 65536  # job.output per-call cap (bytes)
NEXT_CHECK_RUNNING = 20  # seconds; polling hint while a job runs (DESIGN 5.2: 15-30)
TICK_SECONDS = 1.0
TERMINAL_STATES = frozenset({"done", "failed", "cancelled"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  agent TEXT NOT NULL,
  skill TEXT,
  prompt TEXT NOT NULL,
  cwd TEXT,
  state TEXT NOT NULL,
  pid INTEGER,
  exit_code INTEGER,
  error TEXT,
  log_path TEXT NOT NULL,
  created_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs (state);
"""


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # exists, owned by someone else
        return True
    return True


def _read_exit_file(job_id: str) -> int | None:
    """Exit code recorded by the spawn wrapper, or None while absent/unparsable."""
    try:
        return int(paths.job_exit_path(job_id).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _read_log_slice(log_path: str, cursor: int, cap: int) -> tuple[str, int, bool]:
    """Read up to `cap` bytes from byte-offset `cursor`. Returns (text, next_cursor, eof)."""
    try:
        with open(log_path, "rb") as fh:
            fh.seek(max(0, cursor))
            data = fh.read(cap)
            eof = fh.read(1) == b""
    except OSError:
        return "", cursor, True
    return data.decode("utf-8", "replace"), max(0, cursor) + len(data), eof


class JobStore:
    """SQLite-backed job rows. One short-lived connection per operation (WAL)."""

    def __init__(self, db_path: Path):
        self._path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._tx() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)

    @contextlib.contextmanager
    def _tx(self):
        conn = sqlite3.connect(self._path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def insert(self, job: dict[str, Any]) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO jobs (id, agent, skill, prompt, cwd, state, log_path, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job["id"],
                    job["agent"],
                    job.get("skill"),
                    job["prompt"],
                    job.get("cwd"),
                    job["state"],
                    job["log_path"],
                    job["created_at"],
                ),
            )

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def update(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)  # keys are internal column names
        with self._tx() as conn:
            conn.execute(
                f"UPDATE jobs SET {sets} WHERE id = ?",  # noqa: S608 - internal identifiers only
                (*fields.values(), job_id),
            )

    def by_state(self, state: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE state = ? ORDER BY rowid", (state,)
            ).fetchall()
        return [dict(r) for r in rows]

    def queued_behind(self, job_id: str) -> int:
        """Jobs ahead of this queued one: running (they hold the slots) + queued before it."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT (SELECT COUNT(*) FROM jobs WHERE state = 'running')"
                " + (SELECT COUNT(*) FROM jobs WHERE state = 'queued'"
                "    AND rowid < (SELECT rowid FROM jobs WHERE id = ?)) AS n",
                (job_id,),
            ).fetchone()
        return int(row["n"])

    def recent(self, limit: int) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY rowid DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]


class JobManager:
    """Spawns/reaps jobs and dispatches the queue. One instance per gateway process."""

    def __init__(self, cfg: Config):
        self._cfg = cfg
        self._max = cfg.jobs.maxConcurrent
        self._store = JobStore(paths.jobs_db())
        self._procs: dict[str, subprocess.Popen] = {}  # locally spawned, not yet reaped
        self._lock = threading.Lock()  # serializes dispatch + cancel decisions
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle -------------------------------------------------------------

    def start_worker(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="dg-jobs", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop the worker thread. Running jobs are NOT killed: they are detached
        by design and must outlive the gateway (DESIGN.md section 7)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        for proc in self._procs.values():  # reap our own zombies (best effort)
            proc.poll()

    def _run(self) -> None:
        while not self._stop.wait(TICK_SECONDS):
            try:
                self.tick()
            except Exception:  # keep the worker alive no matter what
                log.exception("jobs worker tick failed")

    def tick(self) -> None:
        """One reap+dispatch pass; also called directly by tests."""
        with self._lock:
            self._reap()
            self._dispatch_locked()

    # -- restart recovery ------------------------------------------------------

    def recover(self) -> dict[str, int]:
        """Correct `running` rows after a gateway restart (DESIGN 5.2).

        - exit file present  -> the job finished while we were down: done/failed
        - pid alive          -> keep running; the detached process never died
        - pid gone, no exit  -> failed with an explanatory error
        `queued` rows stay queued and are re-dispatched by the worker (re-queued).
        """
        counts = {"recovered": 0, "finished": 0, "lost": 0}
        with self._lock:
            for row in self._store.by_state("running"):
                jid = row["id"]
                rc = _read_exit_file(jid)
                if rc is None and _pid_alive(row["pid"]):
                    counts["recovered"] += 1
                    continue
                if rc is None:
                    self._store.update(
                        jid,
                        state="failed",
                        finished_at=time.time(),
                        error="process disappeared without a recorded exit code "
                        "(killed while the gateway was down?)",
                    )
                    counts["lost"] += 1
                else:
                    self._store.update(
                        jid,
                        state="done" if rc == 0 else "failed",
                        exit_code=rc,
                        finished_at=time.time(),
                    )
                    counts["finished"] += 1
        return counts

    # -- public operations (called by the tools) --------------------------------

    def start(
        self,
        agent: str,
        prompt: str,
        cwd: str | None = None,
        skill: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            return {"ok": False, "error": "prompt must be a non-empty string"}
        templates = {**DEFAULT_AGENT_TEMPLATES, **self._cfg.agents}
        if agent not in templates:
            return {
                "ok": False,
                "error": f"unknown agent: {agent!r}",
                "available_agents": sorted(templates),
                "hint": "pick one of available_agents or add a template to config `agents` "
                "(a shell command containing the {prompt} placeholder).",
            }
        template = templates[agent]
        if "{prompt}" not in template:
            return {
                "ok": False,
                "error": f"agents.{agent} template must contain the {{prompt}} placeholder",
                "hint": f"e.g. \"{agent} run {{prompt}}\"",
            }
        binary = template_binary(template)
        if not binary:
            return {"ok": False, "error": f"agents.{agent} template is not a valid shell command"}
        if shutil.which(binary) is None:
            return {
                "ok": False,
                "error": f"agent CLI not found: {binary}",
                "hint": f"install it (or fix PATH for the gateway process), or override "
                f"config `agents.{agent}` with a template that exists on this machine.",
            }

        workdir: str | None = None
        if cwd is not None:
            workdir = os.path.expanduser(cwd)
            if not os.path.isdir(workdir):
                return {"ok": False, "error": f"cwd does not exist: {workdir}"}

        job_id = secrets.token_hex(6)
        log_path = paths.job_log_path(job_id)
        paths.jobs_logs_dir().mkdir(parents=True, exist_ok=True)
        self._store.insert(
            {
                "id": job_id,
                "agent": agent,
                "skill": skill,
                "prompt": prompt,
                "cwd": workdir,
                "state": "queued",
                "log_path": str(log_path),
                "created_at": time.time(),
            }
        )
        with self._lock:
            self._dispatch_locked()
        row = self._store.get(job_id) or {}
        payload: dict[str, Any] = {
            "ok": True,
            "job_id": job_id,
            "log_path": str(log_path),
            "state": row.get("state", "queued"),
        }
        if payload["state"] == "queued":
            payload["queued_behind"] = self._store.queued_behind(job_id)
            payload["reason"] = (
                f"concurrency limit reached ({self._max} running); "
                "the job starts automatically as slots free up"
            )
        return payload

    def status(self, job_id: str, cursor: int | None = None) -> dict[str, Any]:
        return self._read(job_id, cursor, MAX_STATUS_OUTPUT, key="new_output")

    def output(self, job_id: str, cursor: int | None = None) -> dict[str, Any]:
        return self._read(job_id, cursor, MAX_OUTPUT_CHUNK, key="output")

    def _read(self, job_id: str, cursor: int | None, cap: int, key: str) -> dict[str, Any]:
        row = self._store.get(job_id)
        if row is None:
            return {
                "ok": False,
                "error": f"unknown job_id: {job_id}",
                "hint": "ids come from job.start/skill.run or job.list",
            }
        try:
            cursor = max(0, int(cursor or 0))
        except (TypeError, ValueError):
            return {"ok": False, "error": f"cursor must be an integer, got {cursor!r}"}
        text, next_cursor, eof = _read_log_slice(row["log_path"], cursor, cap)
        payload: dict[str, Any] = {
            "ok": True,
            "job_id": job_id,
            "state": row["state"],
            key: text,
            "next_cursor": next_cursor,
            "log_path": row["log_path"],
        }
        if row.get("skill"):
            payload["skill"] = row["skill"]
        if row["state"] in ("done", "failed") and row.get("exit_code") is not None:
            payload["exit_code"] = row["exit_code"]
        if row.get("error"):
            payload["error"] = row["error"]
        if key == "new_output":  # job.status polling hint
            payload["next_check_seconds"] = NEXT_CHECK_RUNNING if row["state"] == "running" else 0
        else:
            payload["eof"] = eof and row["state"] in TERMINAL_STATES
        return payload

    def cancel(self, job_id: str) -> dict[str, Any]:
        row = self._store.get(job_id)
        if row is None:
            return {"ok": False, "error": f"unknown job_id: {job_id}"}
        if row["state"] in TERMINAL_STATES:
            return {
                "ok": True,
                "job_id": job_id,
                "state": row["state"],
                "note": "job already finished; nothing to cancel",
            }
        with self._lock:
            if row["state"] == "running":
                self._kill_group(row["id"], row["pid"])
            self._store.update(row["id"], state="cancelled", finished_at=time.time())
        return {"ok": True, "job_id": job_id, "state": "cancelled"}

    def list(self, limit: int = 20) -> dict[str, Any]:
        limit = max(1, min(int(limit), 200))
        jobs = []
        for row in self._store.recent(limit):
            preview = row["prompt"].replace("\n", " ")
            jobs.append(
                {
                    "id": row["id"],
                    "agent": row["agent"],
                    "skill": row.get("skill"),
                    "state": row["state"],
                    "exit_code": row.get("exit_code"),
                    "created_at": row["created_at"],
                    "finished_at": row.get("finished_at"),
                    "log_path": row["log_path"],
                    "prompt_preview": preview[:120] + ("..." if len(preview) > 120 else ""),
                }
            )
        return {"ok": True, "jobs": jobs}

    # -- internals ---------------------------------------------------------------

    def _dispatch_locked(self) -> None:
        """Spawn queued jobs FIFO while slots are free. Caller holds self._lock."""
        running = len(self._store.by_state("running"))
        slots = self._max - running
        if slots <= 0:
            return
        for row in self._store.by_state("queued")[:slots]:
            self._spawn(row)

    def _spawn(self, row: dict[str, Any]) -> None:
        template = {**DEFAULT_AGENT_TEMPLATES, **self._cfg.agents}[row["agent"]]
        inner = template.replace("{prompt}", shlex.quote(row["prompt"]))
        exit_path = shlex.quote(str(paths.job_exit_path(row["id"])))
        # Record the exit code atomically (tmp+mv) right before the shell exits so
        # a restarted gateway can still tell done from failed.
        script = (
            f"{inner}\n__dg_ec=$?\nprintf %s \"$__dg_ec\" > {exit_path}.tmp\n"
            f"mv {exit_path}.tmp {exit_path}\nexit \"$__dg_ec\""
        )
        try:
            log_fh = open(row["log_path"], "ab")  # noqa: SIM115 - child inherits the fd
            try:
                proc = subprocess.Popen(  # noqa: S603 - argv[0] is bash; template is the payload
                    ["bash", "-c", script],
                    cwd=row.get("cwd") or None,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=log_fh,
                    start_new_session=True,  # detached: own process group, survives us
                )
            finally:
                log_fh.close()
        except OSError as exc:
            self._store.update(
                row["id"],
                state="failed",
                finished_at=time.time(),
                error=f"spawn failed: {exc}",
            )
            return
        self._procs[row["id"]] = proc
        self._store.update(row["id"], state="running", pid=proc.pid, started_at=time.time())

    def _kill_group(self, job_id: str, pid: int | None) -> None:
        """SIGTERM then SIGKILL the job's whole process group (job.cancel, M2-3)."""
        if not pid:
            return
        for sig, grace in ((signal.SIGTERM, 0.3), (signal.SIGKILL, 0.0)):
            if not _pid_alive(pid):
                break
            # PermissionError: every group member is already a zombie (macOS
            # answers EPERM, not ESRCH, until the parent reaps) - effectively dead.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, sig)  # spawned with start_new_session: pgid == pid
            if grace:
                time.sleep(grace)
        proc = self._procs.get(job_id)
        if proc is not None:
            proc.poll()  # reap our own zombie; the tick finishes cleanup

    def _reap(self) -> None:
        """Move finished processes to their terminal state."""
        for jid, proc in list(self._procs.items()):
            row = self._store.get(jid)
            if (row is None or row["state"] in TERMINAL_STATES) and proc.poll() is not None:
                self._procs.pop(jid, None)
        for row in self._store.by_state("running"):
            jid = row["id"]
            proc = self._procs.get(jid)
            if proc is not None:
                rc = proc.poll()
                if rc is None:
                    continue
                self._procs.pop(jid, None)
            else:  # recovered from a previous gateway process: probe
                rc = _read_exit_file(jid)
                if rc is None:
                    if _pid_alive(row["pid"]):
                        continue
                    self._store.update(
                        jid,
                        state="failed",
                        finished_at=time.time(),
                        error="process disappeared without a recorded exit code "
                        "(killed while the gateway was down?)",
                    )
                    continue
            self._store.update(
                jid,
                state="done" if rc == 0 else "failed",
                exit_code=rc,
                finished_at=time.time(),
            )


def template_binary(template: str) -> str:
    """First token of the template = the CLI to check with shutil.which()."""
    try:
        return shlex.split(template.replace("{prompt}", "x"))[0]
    except ValueError:
        return template.split()[0] if template.split() else ""


# -- MCP tool registration -------------------------------------------------------

_START_DESC = (
    "Start an async agent job on this Mac: the prompt is handed to a local coding-agent "
    "CLI (opencode/codex/claude, or a custom template from the gateway `agents` config) "
    "as a detached background process that survives gateway restarts. Returns "
    "immediately (never blocks on the agent): {ok, job_id, log_path, state: "
    "running|queued}. When the concurrency limit (default 2) is reached the answer is "
    "state=queued plus queued_behind:N and the job starts automatically as slots free "
    "up. Poll with job.status (it returns next_check_seconds). Unknown agent or missing "
    "CLI returns {ok:false, error, hint, available_agents?}. cwd must be an existing "
    "directory; skill is an optional label (set automatically by skill.run)."
)
_STATUS_DESC = (
    "Poll an async job: {ok, job_id, state: queued|running|done|failed|cancelled, "
    "new_output (log text appended since `cursor`, capped at 8 KB), next_cursor (pass "
    "this on the next call), next_check_seconds (20 while running, 0 once terminal - "
    "stop polling), log_path, exit_code? (set once done/failed), error?}. Pass the "
    "`cursor` returned by the previous call to get only new output. Read-only; safe to "
    "call repeatedly."
)
_OUTPUT_DESC = (
    "Fetch a job's full log output incrementally from `cursor` (a byte offset; 0 = "
    "start), capped at 64 KB per call. Loop with `next_cursor` until `eof` is true, or "
    "read log_path directly. Returns {ok, job_id, state, output, next_cursor, eof, "
    "log_path}. Read-only."
)
_CANCEL_DESC = (
    "Cancel an async job: queued jobs are dropped; running jobs get SIGTERM then "
    "SIGKILL delivered to the whole process group. Returns {ok, job_id, state: "
    "cancelled}. Cancelling an already-finished job returns ok:true with its final "
    "state; an unknown job_id returns {ok:false, error}."
)
_LIST_DESC = (
    "List recent jobs, newest first (default 20, max 200): {ok, jobs: [{id, agent, "
    "skill?, state, exit_code?, created_at, finished_at?, log_path, prompt_preview}]}. "
    "Read-only."
)


def register(server: MCPServer, cfg: Config) -> JobManager:
    """Register job.* tools; returns the manager (skills.run reuses it)."""
    manager = JobManager(cfg)
    manager.recover()  # fix rows left `running` by a previous gateway process
    manager.start_worker()

    @server.tool(
        name="job.start",
        title="Start agent job",
        description=_START_DESC,
        annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False),
    )
    def job_start(
        agent: str, prompt: str, cwd: str | None = None, skill: str | None = None
    ) -> str:
        try:
            payload = manager.start(agent, prompt, cwd=cwd, skill=skill)
        except Exception as exc:  # structured error, never a bare exception (convention 2)
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return json.dumps(payload, ensure_ascii=False)

    @server.tool(
        name="job.status",
        title="Job status",
        description=_STATUS_DESC,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def job_status(job_id: str, cursor: int | None = None) -> str:
        try:
            payload = manager.status(job_id, cursor=cursor)
        except Exception as exc:
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return json.dumps(payload, ensure_ascii=False)

    @server.tool(
        name="job.output",
        title="Job output",
        description=_OUTPUT_DESC,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def job_output(job_id: str, cursor: int | None = None) -> str:
        try:
            payload = manager.output(job_id, cursor=cursor)
        except Exception as exc:
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return json.dumps(payload, ensure_ascii=False)

    @server.tool(
        name="job.cancel",
        title="Cancel job",
        description=_CANCEL_DESC,
        annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False),
    )
    def job_cancel(job_id: str) -> str:
        try:
            payload = manager.cancel(job_id)
        except Exception as exc:
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return json.dumps(payload, ensure_ascii=False)

    @server.tool(
        name="job.list",
        title="List jobs",
        description=_LIST_DESC,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def job_list(limit: int = 20) -> str:
        try:
            payload = manager.list(limit=limit)
        except Exception as exc:
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return json.dumps(payload, ensure_ascii=False)

    return manager
