"""Unified SQLite WAL store (gateway.db, mode 0600) for OAuth, jobs, workflows, ACLs, & state."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from . import config as paths

DCR_ORPHAN_TTL_SECONDS = 24 * 3600
DCR_MAX_UNREFERENCED = 200
SAFETY_MODES = frozenset({"normal", "read_only", "paused"})
_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_records (
  kind TEXT NOT NULL,
  key TEXT NOT NULL,
  client_id TEXT NOT NULL,
  pair_token TEXT,
  payload TEXT NOT NULL,
  created_at REAL NOT NULL,
  expires_at REAL,
  PRIMARY KEY (kind, key)
);
CREATE INDEX IF NOT EXISTS oauth_records_client ON oauth_records (client_id, kind);
CREATE INDEX IF NOT EXISTS oauth_records_expiry ON oauth_records (expires_at);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  agent TEXT NOT NULL,
  skill TEXT,
  profile TEXT,
  mode TEXT NOT NULL DEFAULT 'workspace_write',
  model TEXT,
  session_id TEXT,
  parent_job_id TEXT,
  request_id TEXT,
  prompt TEXT NOT NULL,
  cwd TEXT,
  worktree_path TEXT,
  branch TEXT,
  state TEXT NOT NULL,
  pid INTEGER,
  exit_code INTEGER,
  result TEXT,
  output_schema TEXT,
  error TEXT,
  effort TEXT,
  extra_args TEXT,
  error_kind TEXT,
  hint TEXT,
  log_path TEXT NOT NULL,
  created_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs (state);
CREATE TABLE IF NOT EXISTS workflow_runs (
  id TEXT PRIMARY KEY,
  name TEXT,
  script TEXT NOT NULL,
  args_json TEXT NOT NULL,
  cwd TEXT,
  mode TEXT NOT NULL,
  state TEXT NOT NULL,
  result_json TEXT,
  error TEXT,
  events_json TEXT NOT NULL DEFAULT '[]',
  created_at REAL NOT NULL,
  finished_at REAL
);
CREATE INDEX IF NOT EXISTS workflow_runs_state ON workflow_runs (state);
CREATE TABLE IF NOT EXISTS workflow_steps (
  run_id TEXT NOT NULL,
  step_key TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  job_id TEXT,
  output_json TEXT,
  error TEXT,
  updated_at REAL NOT NULL,
  PRIMARY KEY (run_id, step_key)
);
CREATE TABLE IF NOT EXISTS file_snapshots (
  id TEXT PRIMARY KEY,
  op TEXT NOT NULL,
  path TEXT NOT NULL,
  existed INTEGER NOT NULL,
  blob_sha256 TEXT,
  file_mode INTEGER,
  size_bytes INTEGER,
  trash_path TEXT,
  job_id TEXT,
  created_at REAL NOT NULL,
  restored_at REAL
);
CREATE INDEX IF NOT EXISTS file_snapshots_path ON file_snapshots (path, created_at DESC);
CREATE INDEX IF NOT EXISTS file_snapshots_created ON file_snapshots (created_at DESC);
CREATE TABLE IF NOT EXISTS path_rules (
  path TEXT PRIMARY KEY,
  access TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS gateway_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at REAL NOT NULL
);
"""

_JOB_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("profile", "TEXT"),
    ("mode", "TEXT NOT NULL DEFAULT 'workspace_write'"),
    ("model", "TEXT"),
    ("session_id", "TEXT"),
    ("parent_job_id", "TEXT"),
    ("request_id", "TEXT"),
    ("worktree_path", "TEXT"),
    ("branch", "TEXT"),
    ("result", "TEXT"),
    ("output_schema", "TEXT"),
    ("effort", "TEXT"),
    ("extra_args", "TEXT"),
    ("error_kind", "TEXT"),
    ("hint", "TEXT"),
    ("git_snapshot_ref", "TEXT"),
)

_JOB_INSERT_COLS = (
    "id",
    "agent",
    "skill",
    "profile",
    "mode",
    "model",
    "parent_job_id",
    "request_id",
    "prompt",
    "cwd",
    "worktree_path",
    "branch",
    "state",
    "output_schema",
    "effort",
    "extra_args",
    "git_snapshot_ref",
    "log_path",
    "created_at",
)

_UNREF_CLIENT_EXISTS = (
    "NOT EXISTS ("
    "  SELECT 1 FROM oauth_records r"
    "  WHERE r.client_id = oauth_records.client_id AND r.kind != 'client'"
    ")"
)

_RULE_CHANGE_LISTENERS: list[Callable[[], None]] = []


def register_rule_change_listener(cb: Callable[[], None]) -> None:
    if cb not in _RULE_CHANGE_LISTENERS:
        _RULE_CHANGE_LISTENERS.append(cb)


def _notify_rule_change() -> None:
    for cb in _RULE_CHANGE_LISTENERS:
        with contextlib.suppress(Exception):
            cb()


def normalize_pairing_code(raw: str) -> str:
    return "".join(ch for ch in raw.strip().upper() if ch.isalnum())


class GatewayDB:
    """Thread-safe persistent SQLite WAL store backing OAuth, Jobs, Workflows, ACLs, and Mode."""

    def __init__(self, db_path: Path | None = None):
        self._path = db_path or paths.gateway_db()
        self._lock = threading.RLock()
        self._closed = False
        self._rules_cache: list[dict[str, Any]] | None = None
        self._rules_data_version: int | None = None
        self._safety_cache: str | None = None
        self._safety_data_version: int | None = None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not self._path.exists():
            os.close(os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600))
        else:
            os.chmod(self._path, 0o600)
        self._conn = sqlite3.connect(self._path, timeout=10, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._tx() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            self._migrate_jobs_columns(conn)
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS jobs_request_id ON jobs (request_id)"
                " WHERE request_id IS NOT NULL"
            )

    @staticmethod
    def _migrate_jobs_columns(conn: sqlite3.Connection) -> None:
        existing = {str(r["name"]) for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        for col, defn in _JOB_EXTRA_COLUMNS:
            if col not in existing:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {defn}")  # noqa: S608

    @property
    def path(self) -> Path:
        return self._path

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("GatewayDB is closed")
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()
                raise

    def _data_version_locked(self) -> int:
        row = self._conn.execute("PRAGMA data_version").fetchone()
        return int(row[0]) if row else 0

    def _rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._tx() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _update_fields(self, table: str, key_col: str, key: str, fields: dict[str, Any]) -> None:
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields)
            with self._tx() as conn:
                conn.execute(
                    f"UPDATE {table} SET {sets} WHERE {key_col} = ?",  # noqa: S608
                    (*fields.values(), key),
                )

    def _count_by_state(self, table: str) -> dict[str, int]:
        return {
            str(r["state"]): int(r["n"])
            for r in self._rows(f"SELECT state, COUNT(*) AS n FROM {table} GROUP BY state")  # noqa: S608
        }

    # --- Global safety mode & one-time pairing codes --------------------------------

    def get_safety_mode(self) -> str:
        with self._lock:
            if self._closed:
                return "normal"
            dv = self._data_version_locked()
            if self._safety_cache is not None and self._safety_data_version == dv:
                return self._safety_cache
            row = self._conn.execute(
                "SELECT value FROM gateway_meta WHERE key = 'safety_mode'"
            ).fetchone()
            mode = str(row["value"]) if row and str(row["value"]) in SAFETY_MODES else "normal"
            self._safety_cache = mode
            self._safety_data_version = dv
            return mode

    def set_safety_mode(self, mode: str) -> str:
        clean = mode.strip().lower()
        if clean not in SAFETY_MODES:
            raise ValueError(
                f"invalid safety mode {mode!r}; expected one of {sorted(SAFETY_MODES)}"
            )
        now = time.time()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO gateway_meta (key, value, updated_at) VALUES ('safety_mode', ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET"
                "   value = excluded.value, updated_at = excluded.updated_at",
                (clean, now),
            )
            self._safety_cache = clean
            self._safety_data_version = self._data_version_locked()
        return clean

    def issue_pairing_code(
        self, *, ttl_seconds: int = 90, kind: str = "pair", length: int = 8
    ) -> dict[str, Any]:
        raw = "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(max(6, length)))
        formatted = f"{raw[:4]}-{raw[4:]}" if len(raw) == 8 else raw
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        now = time.time()
        exp = now + max(10, int(ttl_seconds))
        self.put_oauth(
            kind,
            digest,
            "owner-pair",
            {"issued_at": now},
            now=now,
            expires_at=exp,
        )
        return {"code": formatted, "expires_at": exp, "ttl_seconds": int(exp - now)}

    def consume_pairing_code(self, raw_code: str, *, kind: str = "pair") -> bool:
        norm = normalize_pairing_code(raw_code)
        if len(norm) < 6:
            return False
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()
        entry, expired = self.pop_oauth(kind, digest)
        return entry is not None and not expired

    # --- OAuth records --------------------------------------------------------------

    @staticmethod
    def _purge_oauth_conn(conn: sqlite3.Connection, now: float) -> None:
        conn.execute(
            "DELETE FROM oauth_records WHERE expires_at IS NOT NULL AND expires_at < ?",
            (now,),
        )
        conn.execute(
            "DELETE FROM oauth_records WHERE kind = 'client' AND created_at < ? AND "
            + _UNREF_CLIENT_EXISTS,
            (now - DCR_ORPHAN_TTL_SECONDS,),
        )
        conn.execute(
            "DELETE FROM oauth_records WHERE kind = 'client' AND key IN ("
            "  SELECT key FROM oauth_records c WHERE c.kind = 'client' AND NOT EXISTS ("
            "    SELECT 1 FROM oauth_records r"
            "    WHERE r.client_id = c.client_id AND r.kind != 'client'"
            "  )"
            "  ORDER BY c.created_at DESC, c.rowid DESC LIMIT -1 OFFSET ?"
            ")",
            (DCR_MAX_UNREFERENCED,),
        )

    def purge_oauth(self, now: float | None = None) -> None:
        with self._tx() as conn:
            self._purge_oauth_conn(conn, time.time() if now is None else now)

    def get_oauth(self, kind: str, key: str) -> dict[str, Any] | None:
        row = self._one(
            "SELECT payload FROM oauth_records WHERE kind = ? AND key = ?",
            (kind, key),
        )
        return json.loads(row["payload"]) if row else None

    def put_oauth(
        self,
        kind: str,
        key: str,
        client_id: str,
        payload: dict[str, Any],
        *,
        now: float | None = None,
        expires_at: float | None = None,
        pair_token: str | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._tx() as conn:
            self._purge_oauth_conn(conn, ts)
            conn.execute(
                "INSERT INTO oauth_records"
                " (kind, key, client_id, pair_token, payload, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(kind, key) DO UPDATE SET"
                "   client_id = excluded.client_id,"
                "   pair_token = COALESCE(excluded.pair_token, oauth_records.pair_token),"
                "   payload = excluded.payload,"
                "   created_at = excluded.created_at,"
                "   expires_at = excluded.expires_at",
                (
                    kind,
                    key,
                    client_id,
                    pair_token,
                    json.dumps(payload, ensure_ascii=False),
                    ts,
                    expires_at,
                ),
            )

    def pop_oauth(
        self, kind: str, key: str, *, now: float | None = None
    ) -> tuple[dict[str, Any] | None, bool]:
        ts = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute(
                "SELECT payload, expires_at FROM oauth_records WHERE kind = ? AND key = ?",
                (kind, key),
            ).fetchone()
            if row is not None:
                conn.execute(
                    "DELETE FROM oauth_records WHERE kind = ? AND key = ?",
                    (kind, key),
                )
            self._purge_oauth_conn(conn, ts)
        if row is None:
            return None, False
        expired = row["expires_at"] is not None and float(row["expires_at"]) < ts
        return (None if expired else json.loads(row["payload"])), expired

    def issue_oauth_pair(
        self,
        *,
        access_token: str,
        refresh_token: str,
        client_id: str,
        access_payload: dict[str, Any],
        refresh_payload: dict[str, Any],
        access_expires_at: float,
        refresh_expires_at: float,
        now: float | None = None,
        consume: tuple[str, str] | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._tx() as conn:
            self._purge_oauth_conn(conn, ts)
            if consume is not None:
                conn.execute("DELETE FROM oauth_records WHERE kind = ? AND key = ?", consume)
            for kind, tok, pair, payload, exp in (
                ("access", access_token, refresh_token, access_payload, access_expires_at),
                ("refresh", refresh_token, access_token, refresh_payload, refresh_expires_at),
            ):
                conn.execute(
                    "INSERT INTO oauth_records VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (kind, tok, client_id, pair, json.dumps(payload, ensure_ascii=False), ts, exp),
                )

    @staticmethod
    def _delete_with_pair(
        conn: sqlite3.Connection, kind: str, token: str, pair_token: str | None
    ) -> None:
        conn.execute("DELETE FROM oauth_records WHERE kind = ? AND key = ?", (kind, token))
        if pair_token:
            pair_kind = "refresh" if kind == "access" else "access"
            conn.execute(
                "DELETE FROM oauth_records WHERE kind = ? AND key = ?",
                (pair_kind, pair_token),
            )

    def revoke_oauth_pair(self, kind: str, token: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute(
                "SELECT pair_token FROM oauth_records WHERE kind = ? AND key = ?",
                (kind, token),
            ).fetchone()
            self._delete_with_pair(conn, kind, token, row["pair_token"] if row else None)
            self._purge_oauth_conn(conn, ts)

    def revoke_client_token(
        self, client_id: str, token: str, *, now: float | None = None
    ) -> bool:
        ts = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute(
                "SELECT kind, client_id, pair_token FROM oauth_records"
                " WHERE key = ? AND kind IN ('access', 'refresh')",
                (token,),
            ).fetchone()
            revoked = row is not None and row["client_id"] == client_id
            if row is not None and row["client_id"] == client_id:
                self._delete_with_pair(conn, row["kind"], token, row["pair_token"])
            self._purge_oauth_conn(conn, ts)
            return revoked

    def oauth_summary(self, now: float | None = None) -> dict[str, Any]:
        """Return read-only active token counts and registered client names (no secrets)."""
        ts = time.time() if now is None else now
        with self._tx() as conn:
            active_access = int(
                conn.execute(
                    "SELECT COUNT(*) FROM oauth_records"
                    " WHERE kind = 'access' AND (expires_at IS NULL OR expires_at >= ?)",
                    (ts,),
                ).fetchone()[0]
            )
            active_refresh = int(
                conn.execute(
                    "SELECT COUNT(*) FROM oauth_records"
                    " WHERE kind = 'refresh' AND (expires_at IS NULL OR expires_at >= ?)",
                    (ts,),
                ).fetchone()[0]
            )
            active_cids = {
                str(r["client_id"])
                for r in conn.execute(
                    "SELECT DISTINCT client_id FROM oauth_records"
                    " WHERE kind IN ('access', 'refresh')"
                    " AND (expires_at IS NULL OR expires_at >= ?)",
                    (ts,),
                ).fetchall()
            }
            client_rows = conn.execute(
                "SELECT client_id, payload FROM oauth_records"
                " WHERE kind = 'client' ORDER BY created_at DESC, rowid DESC"
            ).fetchall()

        active_names: list[str] = []
        recent_names: list[str] = []
        seen: set[str] = set()
        for row in client_rows:
            cid = str(row["client_id"])
            name = ""
            with contextlib.suppress(ValueError, TypeError):
                payload = json.loads(row["payload"])
                if isinstance(payload, dict):
                    name = str(payload.get("client_name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            if cid in active_cids:
                active_names.append(name)
            else:
                recent_names.append(name)
        clients = (active_names + recent_names)[:6]
        return {
            "active_access": active_access,
            "active_refresh": active_refresh,
            "clients": clients,
        }

    # --- Jobs -----------------------------------------------------------------------

    def insert_job(self, job: dict[str, Any]) -> None:
        cols = tuple(c for c in _JOB_INSERT_COLS if c in job)
        with self._tx() as conn:
            conn.execute(
                f"INSERT INTO jobs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",  # noqa: S608
                tuple(job[k] for k in cols),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM jobs WHERE id = ?", (job_id,))

    def get_job_by_request_id(self, request_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM jobs WHERE request_id = ?", (request_id,))

    def update_job(self, job_id: str, **fields: Any) -> None:
        self._update_fields("jobs", "id", job_id, fields)

    def jobs_by_state(self, state: str) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM jobs WHERE state = ? ORDER BY rowid", (state,))

    def count_jobs_by_state(self) -> dict[str, int]:
        return self._count_by_state("jobs")

    def queued_behind(self, job_id: str) -> int:
        row = self._one(
            "SELECT (SELECT COUNT(*) FROM jobs WHERE state = 'running')"
            " + (SELECT COUNT(*) FROM jobs WHERE state = 'queued'"
            "    AND rowid < (SELECT rowid FROM jobs WHERE id = ?)) AS n",
            (job_id,),
        )
        return int(row["n"]) if row else 0

    def recent_jobs(self, limit: int) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM jobs ORDER BY rowid DESC LIMIT ?", (limit,))

    def prune_terminal_jobs(self, keep: int = 200) -> list[tuple[str, str]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT id, log_path FROM jobs WHERE state IN ('done', 'failed', 'cancelled')"
                " ORDER BY rowid DESC LIMIT -1 OFFSET ?",
                (keep,),
            ).fetchall()
            if not rows:
                return []
            ids = [r["id"] for r in rows]
            conn.execute(
                f"DELETE FROM jobs WHERE id IN ({','.join('?' * len(ids))})", ids  # noqa: S608
            )
            return [(str(r["id"]), str(r["log_path"])) for r in rows]

    # --- Workflows ------------------------------------------------------------------

    def upsert_workflow_run(self, run: dict[str, Any]) -> None:
        cols = ("id", "name", "script", "args_json", "cwd", "mode", "state", "created_at")
        with self._tx() as conn:
            conn.execute(
                f"INSERT INTO workflow_runs ({', '.join(cols)})"  # noqa: S608
                f" VALUES ({', '.join('?' * len(cols))})"
                " ON CONFLICT(id) DO UPDATE SET"
                "   state = excluded.state, result_json = NULL, error = NULL, finished_at = NULL",
                tuple(run.get(c) for c in cols),
            )

    def update_workflow_run(self, run_id: str, **fields: Any) -> None:
        self._update_fields("workflow_runs", "id", run_id, fields)

    def get_workflow_run(self, run_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM workflow_runs WHERE id = ?", (run_id,))

    def recent_workflow_runs(self, limit: int) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM workflow_runs ORDER BY rowid DESC LIMIT ?", (limit,))

    def count_workflows_by_state(self) -> dict[str, int]:
        return self._count_by_state("workflow_runs")

    def get_workflow_steps(self, run_id: str) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT * FROM workflow_steps WHERE run_id = ? ORDER BY rowid", (run_id,)
        )

    def get_workflow_step(self, run_id: str, step_key: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM workflow_steps WHERE run_id = ? AND step_key = ?",
            (run_id, step_key),
        )

    def put_workflow_step(
        self,
        run_id: str,
        step_key: str,
        kind: str,
        status: str,
        *,
        job_id: str | None = None,
        output_json: str | None = None,
        error: str | None = None,
    ) -> None:
        now = time.time()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO workflow_steps"
                " (run_id, step_key, kind, status, job_id, output_json, error, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(run_id, step_key) DO UPDATE SET"
                "   status = excluded.status,"
                "   job_id = COALESCE(excluded.job_id, workflow_steps.job_id),"
                "   output_json = excluded.output_json,"
                "   error = excluded.error,"
                "   updated_at = excluded.updated_at",
                (run_id, step_key, kind, status, job_id, output_json, error, now),
            )

    # --- File snapshots -------------------------------------------------------------

    def insert_snapshot(self, snap: dict[str, Any]) -> None:
        cols = (
            "id",
            "op",
            "path",
            "existed",
            "blob_sha256",
            "file_mode",
            "size_bytes",
            "trash_path",
            "job_id",
            "created_at",
        )
        present = tuple(c for c in cols if c in snap)
        with self._tx() as conn:
            conn.execute(
                f"INSERT INTO file_snapshots ({', '.join(present)})"  # noqa: S608
                f" VALUES ({', '.join('?' * len(present))})",
                tuple(snap[c] for c in present),
            )

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM file_snapshots WHERE id = ?", (snapshot_id,))

    def latest_snapshot_for_path(self, path: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM file_snapshots WHERE path = ? AND restored_at IS NULL"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (path,),
        )

    def recent_snapshots(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT * FROM file_snapshots ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        )

    def mark_snapshot_restored(self, snapshot_id: str, *, restored_at: float | None = None) -> None:
        ts = time.time() if restored_at is None else restored_at
        self._update_fields("file_snapshots", "id", snapshot_id, {"restored_at": ts})

    def prune_snapshots(self, cutoff: float) -> set[str]:
        """Delete snapshots older than `cutoff`; return blob hashes still referenced."""
        with self._tx() as conn:
            conn.execute("DELETE FROM file_snapshots WHERE created_at < ?", (cutoff,))
            rows = conn.execute(
                "SELECT DISTINCT blob_sha256 FROM file_snapshots WHERE blob_sha256 IS NOT NULL"
            ).fetchall()
        return {str(r["blob_sha256"]) for r in rows if r["blob_sha256"]}

    # --- Directory path rules (cached via PRAGMA data_version) ----------------------

    def list_path_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("GatewayDB is closed")
            dv = self._data_version_locked()
            if self._rules_cache is not None and self._rules_data_version == dv:
                return [dict(r) for r in self._rules_cache]
            rows = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT path, access, note, updated_at FROM path_rules ORDER BY path ASC"
                ).fetchall()
            ]
            self._rules_cache = rows
            self._rules_data_version = dv
            return [dict(r) for r in rows]

    def upsert_path_rule(self, path: str, access: str, note: str = "") -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO path_rules (path, access, note, updated_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(path) DO UPDATE SET"
                "   access = excluded.access,"
                "   note = excluded.note,"
                "   updated_at = excluded.updated_at",
                (path, access, note, now),
            )
            self._rules_cache = None
        _notify_rule_change()
        return {"path": path, "access": access, "note": note, "updated_at": now}

    def delete_path_rule(self, path: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM path_rules WHERE path = ?", (path,))
            self._rules_cache = None
        if cur.rowcount > 0:
            _notify_rule_change()
            return True
        return False
