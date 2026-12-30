"""Unified SQLite WAL store (gateway.db, mode 0600) for OAuth, jobs, workflows, ACLs, & state."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import config as paths

DCR_ORPHAN_TTL_SECONDS = 24 * 3600
DCR_MAX_UNREFERENCED = 200
SAFETY_MODES = frozenset({"normal", "read_only", "paused"})
HUB_NODE_MODES = frozenset({"normal", "read_only", "locked"})
HUB_LEASE_MODES = frozenset({"normal", "read_only"})
_NODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def resolve_client_display_name(payload: Mapping[str, Any] | None, client_id: str = "") -> str:
    """Resolve user-friendly OAuth client display name (custom alias > Gemini auto-detect > raw)."""
    if isinstance(payload, Mapping):
        if custom := str(payload.get("custom_label") or "").strip():
            return custom
        raw_name = str(payload.get("client_name") or "").strip()
        redirects = payload.get("redirect_uris") or []
        if (
            raw_name.lower() == "google"
            and isinstance(redirects, list)
            and any("googleusercontent.com" in str(u) or "custom-mcp" in str(u) for u in redirects)
        ):
            return "Gemini"
        if raw_name:
            return raw_name
    return client_id[:12] if client_id else ""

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
CREATE TABLE IF NOT EXISTS fleet_path_rules (
  scope TEXT NOT NULL DEFAULT '*',
  path TEXT NOT NULL,
  access TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL,
  PRIMARY KEY (scope, path)
);
CREATE TABLE IF NOT EXISTS gateway_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_nodes (
  name TEXT PRIMARY KEY,
  token_sha256 TEXT NOT NULL,
  hub_mode TEXT NOT NULL DEFAULT 'read_only',
  lease_mode TEXT,
  lease_until REAL,
  meta_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  last_seen_at REAL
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
        self._hub_nodes_count_cache: int | None = None
        self._hub_nodes_data_version: int | None = None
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

    def get_hub_self_policy(self, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        row = self._one("SELECT value FROM gateway_meta WHERE key = 'hub_self_policy'")
        parsed: dict[str, Any] = {}
        if row and row.get("value"):
            with contextlib.suppress(ValueError, TypeError):
                obj = json.loads(str(row["value"]))
                if isinstance(obj, dict):
                    parsed = obj
        raw_mode = str(parsed.get("hub_mode") or "normal").strip().lower()
        hub_mode = raw_mode if raw_mode in HUB_NODE_MODES else "normal"
        lease_mode = parsed.get("lease_mode")
        raw_until = parsed.get("lease_until")
        lease_until = float(raw_until) if raw_until is not None else None
        lease_active = bool(
            lease_mode in HUB_LEASE_MODES and lease_until is not None and lease_until >= ts
        )
        effective_mode = str(lease_mode) if lease_active else hub_mode
        return {
            "hub_mode": hub_mode,
            "lease_mode": str(lease_mode) if lease_active else None,
            "lease_until": lease_until if lease_active else None,
            "lease_active": lease_active,
            "lease_remaining_seconds": max(0, int(lease_until - ts))
            if (lease_active and lease_until is not None)
            else 0,
            "effective_mode": effective_mode,
        }

    def _write_hub_self_policy(self, payload: dict[str, Any], *, now: float) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO gateway_meta (key, value, updated_at)"
                " VALUES ('hub_self_policy', ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET"
                "   value = excluded.value, updated_at = excluded.updated_at",
                (json.dumps(payload, ensure_ascii=False), now),
            )

    def set_hub_self_mode(self, hub_mode: str) -> dict[str, Any]:
        clean = hub_mode.strip().lower()
        if clean not in HUB_NODE_MODES:
            raise ValueError(
                f"invalid hub_mode {hub_mode!r}; expected one of {sorted(HUB_NODE_MODES)}"
            )
        now = time.time()
        self._write_hub_self_policy(
            {"hub_mode": clean, "lease_mode": None, "lease_until": None}, now=now
        )
        return self.get_hub_self_policy(now=now)

    def set_hub_self_lease(
        self, *, lease_mode: str = "normal", ttl_seconds: int = 900
    ) -> dict[str, Any]:
        clean_lease = lease_mode.strip().lower()
        if clean_lease not in HUB_LEASE_MODES:
            raise ValueError(
                f"invalid lease_mode {lease_mode!r}; expected one of {sorted(HUB_LEASE_MODES)}"
            )
        now = time.time()
        cur = self.get_hub_self_policy(now=now)
        until = now + max(10, min(int(ttl_seconds), 7 * 86400))
        self._write_hub_self_policy(
            {"hub_mode": cur["hub_mode"], "lease_mode": clean_lease, "lease_until": until},
            now=now,
        )
        return self.get_hub_self_policy(now=now)

    def clear_hub_self_lease(self) -> bool:
        now = time.time()
        cur = self.get_hub_self_policy(now=now)
        self._write_hub_self_policy(
            {"hub_mode": cur["hub_mode"], "lease_mode": None, "lease_until": None}, now=now
        )
        return True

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

    def resolve_oauth_client_name(self, client_id: str) -> str:
        if not client_id:
            return ""
        payload = self.get_oauth("client", client_id)
        return resolve_client_display_name(payload, client_id)

    def resolve_oauth_client_for_token(self, access_token: str) -> tuple[str, str]:
        """Resolve `(real_client_id, display_name)` for an active access token."""
        if not access_token:
            return "", ""
        row = self._one(
            "SELECT client_id FROM oauth_records WHERE kind = 'access' AND key = ?",
            (access_token,),
        )
        if not row or not row.get("client_id"):
            return "", ""
        cid = str(row["client_id"])
        return cid, self.resolve_oauth_client_name(cid)

    def set_oauth_client_label(self, client_id: str, label: str) -> str:
        if not client_id:
            return ""
        clean = label.strip()[:48]
        with self._tx() as conn:
            row = conn.execute(
                "SELECT payload FROM oauth_records WHERE kind = 'client' AND key = ?",
                (client_id,),
            ).fetchone()
            if row is None:
                return ""
            try:
                parsed = json.loads(row["payload"])
            except (ValueError, TypeError):
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            if clean:
                parsed["custom_label"] = clean
            else:
                parsed.pop("custom_label", None)
            conn.execute(
                "UPDATE oauth_records SET payload = ? WHERE kind = 'client' AND key = ?",
                (json.dumps(parsed, ensure_ascii=False), client_id),
            )
            return resolve_client_display_name(parsed, client_id)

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

    def list_oauth_grants(self, now: float | None = None) -> list[dict[str, Any]]:
        """List active OAuth clients with aggregated scopes & token counts (zero raw tokens)."""
        ts = time.time() if now is None else now
        with self._tx() as conn:
            tok_rows = conn.execute(
                "SELECT kind, client_id, payload, created_at, expires_at FROM oauth_records"
                " WHERE kind IN ('access', 'refresh')"
                " AND (expires_at IS NULL OR expires_at >= ?)"
                " ORDER BY created_at DESC",
                (ts,),
            ).fetchall()
            client_rows = conn.execute(
                "SELECT client_id, payload, created_at FROM oauth_records WHERE kind = 'client'"
            ).fetchall()

        client_meta: dict[str, dict[str, Any]] = {}
        for cr in client_rows:
            cid = str(cr["client_id"])
            meta: dict[str, Any] = {
                "client_name": cid[:12],
                "display_name": cid[:12],
                "custom_label": "",
                "redirect_uris": [],
            }
            with contextlib.suppress(ValueError, TypeError):
                parsed = json.loads(cr["payload"])
                if isinstance(parsed, dict):
                    if cname := str(parsed.get("client_name") or "").strip():
                        meta["client_name"] = cname
                    meta["custom_label"] = str(parsed.get("custom_label") or "").strip()
                    meta["display_name"] = resolve_client_display_name(parsed, cid)
                    if isinstance(parsed.get("redirect_uris"), list):
                        meta["redirect_uris"] = [str(u) for u in parsed["redirect_uris"][:2]]
            client_meta[cid] = meta

        grouped: dict[str, dict[str, Any]] = {}
        for tr in tok_rows:
            cid = str(tr["client_id"])
            g = grouped.get(cid)
            if g is None:
                cmeta = client_meta.get(
                    cid,
                    {
                        "client_name": cid[:12],
                        "display_name": cid[:12],
                        "custom_label": "",
                        "redirect_uris": [],
                    },
                )
                g = {
                    "client_id": cid,
                    "client_name": cmeta["client_name"],
                    "display_name": cmeta["display_name"],
                    "custom_label": cmeta["custom_label"],
                    "redirect_uris": cmeta["redirect_uris"],
                    "access_count": 0,
                    "refresh_count": 0,
                    "scopes": set(),
                    "resource": "",
                    "latest_issued_at": float(tr["created_at"]),
                    "max_expires_at": float(tr["expires_at"]) if tr["expires_at"] else None,
                }
                grouped[cid] = g
            if tr["kind"] == "access":
                g["access_count"] += 1
            else:
                g["refresh_count"] += 1
            g["latest_issued_at"] = max(g["latest_issued_at"], float(tr["created_at"]))
            if tr["expires_at"] is not None:
                exp = float(tr["expires_at"])
                g["max_expires_at"] = (
                    exp if g["max_expires_at"] is None else max(g["max_expires_at"], exp)
                )
            with contextlib.suppress(ValueError, TypeError):
                tp = json.loads(tr["payload"])
                if isinstance(tp, dict):
                    for s in tp.get("scopes") or []:
                        if isinstance(s, str) and s:
                            g["scopes"].add(s)
                    if not g["resource"] and tp.get("resource"):
                        g["resource"] = str(tp["resource"])

        out: list[dict[str, Any]] = []
        for g in grouped.values():
            raw_scopes = sorted(g.pop("scopes"))
            node_grants: list[dict[str, str]] = []
            saw_node_scope = False
            for s in raw_scopes:
                if s.startswith("dg_node:"):
                    saw_node_scope = True
                    parts = s.split(":", 2)
                    if len(parts) == 3 and parts[1] != "__none__":
                        node_grants.append({"node": parts[1], "mode": parts[2]})
            g["scopes"] = raw_scopes
            g["scoped_to_nodes"] = saw_node_scope
            g["node_grants"] = node_grants
            out.append(g)
        out.sort(key=lambda item: float(item["latest_issued_at"]), reverse=True)
        return out

    def update_oauth_client_node_grants(
        self,
        client_id: str,
        node_grants: Mapping[str, str],
        now: float | None = None,
    ) -> int:
        """Replace `dg_node:` scopes on all active access & refresh tokens for `client_id`."""
        clean = client_id.strip()
        if not clean:
            return 0
        valid: dict[str, str] = {}
        for raw_node, raw_mode in node_grants.items():
            node = str(raw_node).strip()
            mode = str(raw_mode).strip().lower()
            if node and mode in HUB_LEASE_MODES:
                valid[node] = mode
        node_scopes = (
            [f"dg_node:{n}:{m}" for n, m in sorted(valid.items())]
            if valid
            else ["dg_node:__none__:read_only"]
        )
        ts = time.time() if now is None else now
        updated = 0
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT kind, key, payload FROM oauth_records"
                " WHERE client_id = ? AND kind IN ('access', 'refresh')"
                " AND (expires_at IS NULL OR expires_at >= ?)",
                (clean, ts),
            ).fetchall()
            for row in rows:
                try:
                    parsed = json.loads(row["payload"])
                except (ValueError, TypeError):
                    continue
                if not isinstance(parsed, dict):
                    continue
                raw_scopes = parsed.get("scopes")
                base_scopes = [
                    s
                    for s in (raw_scopes if isinstance(raw_scopes, list) else [])
                    if isinstance(s, str) and s and not s.startswith("dg_node:")
                ]
                parsed["scopes"] = [*base_scopes, *node_scopes]
                conn.execute(
                    "UPDATE oauth_records SET payload = ? WHERE kind = ? AND key = ?",
                    (
                        json.dumps(parsed, ensure_ascii=False),
                        row["kind"],
                        row["key"],
                    ),
                )
                updated += 1
        return updated

    def revoke_oauth_client(self, client_id: str) -> int:
        """Revoke all active codes, tickets, access tokens, and refresh tokens for `client_id`."""
        clean = client_id.strip()
        if not clean:
            return 0
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM oauth_records"
                " WHERE client_id = ? AND kind IN ('access', 'refresh', 'code', 'ticket')",
                (clean,),
            )
            return int(cur.rowcount)

    def revoke_all_oauth_tokens(self) -> int:
        """Emergency revocation of all issued OAuth tokens across all clients."""
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM oauth_records WHERE kind IN ('access', 'refresh', 'code', 'ticket')"
            )
            return int(cur.rowcount)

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

    def replace_local_path_rules(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Atomically replace local effective `path_rules` (e.g. compiled from Hub sync)."""
        now = time.time()
        with self._tx() as conn:
            conn.execute("DELETE FROM path_rules")
            for row in rows:
                p = str(row.get("path") or "").strip()
                acc = str(row.get("access") or "").strip()
                if not p or not acc:
                    continue
                note = str(row.get("note") or "")
                ts = float(row.get("updated_at") or now)
                conn.execute(
                    "INSERT INTO path_rules (path, access, note, updated_at)"
                    " VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(path) DO UPDATE SET"
                    "   access = excluded.access,"
                    "   note = excluded.note,"
                    "   updated_at = excluded.updated_at",
                    (p, acc, note, ts),
                )
            self._rules_cache = None
        _notify_rule_change()

    # --- Hub-Authoritative Fleet Directory Rules ----------------------------------

    @classmethod
    def _validate_rule_scope(cls, scope: str) -> str:
        clean = scope.strip()
        if clean == "*":
            return "*"
        return cls._validate_node_name(clean)

    def list_fleet_path_rules(self, *, scope: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("GatewayDB is closed")
            if scope is not None:
                clean = self._validate_rule_scope(scope)
                rows = self._conn.execute(
                    "SELECT scope, path, access, note, updated_at FROM fleet_path_rules"
                    " WHERE scope = ? ORDER BY path ASC",
                    (clean,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT scope, path, access, note, updated_at FROM fleet_path_rules"
                    " ORDER BY CASE WHEN scope = '*' THEN 0 ELSE 1 END, scope ASC, path ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    def upsert_fleet_path_rule(
        self, scope: str, path: str, access: str, note: str = ""
    ) -> dict[str, Any]:
        clean_scope = self._validate_rule_scope(scope)
        now = time.time()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO fleet_path_rules (scope, path, access, note, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(scope, path) DO UPDATE SET"
                "   access = excluded.access,"
                "   note = excluded.note,"
                "   updated_at = excluded.updated_at",
                (clean_scope, path, access, note, now),
            )
        return {
            "scope": clean_scope,
            "path": path,
            "access": access,
            "note": note,
            "updated_at": now,
        }

    def delete_fleet_path_rule(self, path: str, *, scope: str | None = None) -> int:
        with self._tx() as conn:
            if scope is not None and scope.strip():
                clean_scope = self._validate_rule_scope(scope)
                cur = conn.execute(
                    "DELETE FROM fleet_path_rules WHERE scope = ? AND path = ?",
                    (clean_scope, path),
                )
            else:
                cur = conn.execute("DELETE FROM fleet_path_rules WHERE path = ?", (path,))
        return int(cur.rowcount or 0)

    def effective_fleet_rules_for_node(self, node_name: str) -> list[dict[str, Any]]:
        """Return ordered Hub rules (`*` first, then `node_name`) applicable to `node_name`."""
        clean_node = self._validate_node_name(node_name)
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("GatewayDB is closed")
            rows = self._conn.execute(
                "SELECT scope, path, access, note, updated_at FROM fleet_path_rules"
                " WHERE scope = '*' OR scope = ?"
                " ORDER BY CASE WHEN scope = '*' THEN 0 ELSE 1 END, path ASC",
                (clean_node,),
            ).fetchall()
            return [dict(r) for r in rows]

    def seed_fleet_rules_from_local_if_empty(self, hub_self_name: str) -> int:
        """One-time migration: copy existing local `path_rules` into Hub `fleet_path_rules`."""
        clean_hub = self._validate_node_name(hub_self_name)
        with self._tx() as conn:
            cnt = int(conn.execute("SELECT COUNT(*) FROM fleet_path_rules").fetchone()[0])
            if cnt > 0:
                return 0
            local_rows = conn.execute(
                "SELECT path, access, note, updated_at FROM path_rules ORDER BY path ASC"
            ).fetchall()
            if not local_rows:
                return 0
            for r in local_rows:
                conn.execute(
                    "INSERT OR IGNORE INTO fleet_path_rules"
                    " (scope, path, access, note, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (clean_hub, r["path"], r["access"], r["note"], r["updated_at"]),
                )
            return len(local_rows)

    # --- Fleet Hub Nodes & Time-Bounded Leases --------------------------------------

    @staticmethod
    def _validate_node_name(name: str) -> str:
        clean = name.strip()
        if not _NODE_NAME_RE.fullmatch(clean):
            raise ValueError(
                f"invalid node name {name!r}; "
                "expected 1-64 chars matching [A-Za-z0-9][A-Za-z0-9_-]*"
            )
        return clean

    @staticmethod
    def _format_hub_node_row(row: Mapping[str, Any], ts: float) -> dict[str, Any]:
        hub_mode = str(row["hub_mode"]) if str(row["hub_mode"]) in HUB_NODE_MODES else "locked"
        lease_mode = row["lease_mode"]
        lease_until = float(row["lease_until"]) if row["lease_until"] is not None else None
        lease_active = bool(
            lease_mode in HUB_LEASE_MODES and lease_until is not None and lease_until >= ts
        )
        effective_mode = str(lease_mode) if lease_active else hub_mode
        meta: dict[str, Any] = {}
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(str(row["meta_json"] or "{}"))
            if isinstance(parsed, dict):
                meta = parsed
        return {
            "name": str(row["name"]),
            "hub_mode": hub_mode,
            "lease_mode": str(lease_mode) if lease_active else None,
            "lease_until": lease_until if lease_active else None,
            "lease_active": lease_active,
            "lease_remaining_seconds": max(0, int(lease_until - ts))
            if (lease_active and lease_until is not None)
            else 0,
            "effective_mode": effective_mode,
            "meta": meta,
            "created_at": float(row["created_at"]),
            "last_seen_at": float(row["last_seen_at"])
            if row["last_seen_at"] is not None
            else None,
        }

    def has_hub_nodes(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            dv = self._data_version_locked()
            if self._hub_nodes_count_cache is not None and self._hub_nodes_data_version == dv:
                return self._hub_nodes_count_cache > 0
            row = self._conn.execute("SELECT COUNT(*) FROM hub_nodes").fetchone()
            cnt = int(row[0]) if row else 0
            self._hub_nodes_count_cache = cnt
            self._hub_nodes_data_version = dv
            return cnt > 0

    def list_hub_nodes(self, *, now: float | None = None) -> list[dict[str, Any]]:
        ts = time.time() if now is None else now
        rows = self._rows("SELECT * FROM hub_nodes ORDER BY name ASC")
        return [self._format_hub_node_row(r, ts) for r in rows]

    def get_hub_node(self, name: str, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else now
        row = self._one("SELECT * FROM hub_nodes WHERE name = ?", (name.strip(),))
        return self._format_hub_node_row(row, ts) if row else None

    def verify_hub_node_token(self, name: str, raw_token: str) -> bool:
        if not name or not raw_token:
            return False
        row = self._one(
            "SELECT token_sha256 FROM hub_nodes WHERE name = ?",
            (name.strip(),),
        )
        if row is None:
            return False
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest, str(row["token_sha256"]))

    def upsert_hub_node(
        self,
        name: str,
        *,
        token_sha256: str,
        hub_mode: str = "read_only",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_name = self._validate_node_name(name)
        clean_mode = hub_mode.strip().lower()
        if clean_mode not in HUB_NODE_MODES:
            raise ValueError(
                f"invalid hub_mode {hub_mode!r}; expected one of {sorted(HUB_NODE_MODES)}"
            )
        now = time.time()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO hub_nodes"
                " (name, token_sha256, hub_mode, lease_mode, lease_until, meta_json, created_at)"
                " VALUES (?, ?, ?, NULL, NULL, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET"
                "   token_sha256 = excluded.token_sha256,"
                "   hub_mode = excluded.hub_mode,"
                "   lease_mode = NULL,"
                "   lease_until = NULL,"
                "   meta_json = CASE WHEN excluded.meta_json = '{}'"
                "               THEN hub_nodes.meta_json ELSE excluded.meta_json END",
                (clean_name, token_sha256, clean_mode, meta_json, now),
            )
            self._hub_nodes_count_cache = None
        node = self.get_hub_node(clean_name, now=now)
        assert node is not None
        return node

    def set_hub_node_mode(self, name: str, hub_mode: str) -> dict[str, Any] | None:
        clean_mode = hub_mode.strip().lower()
        if clean_mode not in HUB_NODE_MODES:
            raise ValueError(
                f"invalid hub_mode {hub_mode!r}; expected one of {sorted(HUB_NODE_MODES)}"
            )
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE hub_nodes SET hub_mode = ?, lease_mode = NULL, lease_until = NULL"
                " WHERE name = ?",
                (clean_mode, name.strip()),
            )
        if cur.rowcount == 0:
            return None
        return self.get_hub_node(name.strip())

    def set_hub_node_lease(
        self, name: str, *, lease_mode: str = "normal", ttl_seconds: int = 900
    ) -> dict[str, Any] | None:
        clean_lease = lease_mode.strip().lower()
        if clean_lease not in HUB_LEASE_MODES:
            raise ValueError(
                f"invalid lease_mode {lease_mode!r}; expected one of {sorted(HUB_LEASE_MODES)}"
            )
        now = time.time()
        until = now + max(10, min(int(ttl_seconds), 7 * 86400))
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE hub_nodes SET lease_mode = ?, lease_until = ? WHERE name = ?",
                (clean_lease, until, name.strip()),
            )
        if cur.rowcount == 0:
            return None
        return self.get_hub_node(name.strip(), now=now)

    def clear_hub_node_lease(self, name: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE hub_nodes SET lease_mode = NULL, lease_until = NULL WHERE name = ?",
                (name.strip(),),
            )
        return cur.rowcount > 0

    def effective_hub_node_mode(self, name: str, *, now: float | None = None) -> str | None:
        node = self.get_hub_node(name, now=now)
        return str(node["effective_mode"]) if node is not None else None

    def touch_hub_node(self, name: str, *, meta: dict[str, Any] | None = None) -> None:
        now = time.time()
        with self._tx() as conn:
            if meta is None:
                conn.execute(
                    "UPDATE hub_nodes SET last_seen_at = ? WHERE name = ?",
                    (now, name.strip()),
                )
            else:
                conn.execute(
                    "UPDATE hub_nodes SET last_seen_at = ?, meta_json = ? WHERE name = ?",
                    (now, json.dumps(meta, ensure_ascii=False), name.strip()),
                )

    def delete_hub_node(self, name: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM hub_nodes WHERE name = ?", (name.strip(),))
            self._hub_nodes_count_cache = None
        return cur.rowcount > 0

    def issue_node_enrollment(
        self, node_name: str, *, hub_mode: str = "read_only", ttl_seconds: int = 300
    ) -> dict[str, Any]:
        clean_name = self._validate_node_name(node_name)
        clean_mode = hub_mode.strip().lower()
        if clean_mode not in HUB_NODE_MODES:
            raise ValueError(
                f"invalid hub_mode {hub_mode!r}; expected one of {sorted(HUB_NODE_MODES)}"
            )
        raw = "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(16))
        formatted = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:16]}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        now = time.time()
        exp = now + max(30, min(int(ttl_seconds), 86400))
        self.put_oauth(
            "node_enroll",
            digest,
            f"node:{clean_name}",
            {"node_name": clean_name, "hub_mode": clean_mode, "issued_at": now},
            now=now,
            expires_at=exp,
        )
        return {
            "code": formatted,
            "node_name": clean_name,
            "hub_mode": clean_mode,
            "expires_at": exp,
            "ttl_seconds": int(exp - now),
        }

    def consume_node_enrollment(
        self,
        raw_code: str,
        *,
        expected_name: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        norm = normalize_pairing_code(raw_code)
        if len(norm) < 12:
            return None
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()
        now = time.time()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT payload, expires_at FROM oauth_records"
                " WHERE kind = 'node_enroll' AND key = ?",
                (digest,),
            ).fetchone()
            if row is None:
                self._purge_oauth_conn(conn, now)
                return None
            expired = row["expires_at"] is not None and float(row["expires_at"]) < now
            if expired:
                conn.execute(
                    "DELETE FROM oauth_records WHERE kind = 'node_enroll' AND key = ?",
                    (digest,),
                )
                self._purge_oauth_conn(conn, now)
                return None
            payload = json.loads(row["payload"])
            node_name = str(payload.get("node_name") or "").strip()
            hub_mode = str(payload.get("hub_mode") or "read_only").strip().lower()
            if expected_name and expected_name.strip() != node_name:
                return None
            conn.execute(
                "DELETE FROM oauth_records WHERE kind = 'node_enroll' AND key = ?",
                (digest,),
            )
            self._purge_oauth_conn(conn, now)
            node_token = secrets.token_urlsafe(32)
            tok_sha = hashlib.sha256(node_token.encode("utf-8")).hexdigest()
            meta_json = json.dumps(meta or {}, ensure_ascii=False)
            conn.execute(
                "INSERT INTO hub_nodes"
                " (name, token_sha256, hub_mode, lease_mode, lease_until, meta_json, created_at)"
                " VALUES (?, ?, ?, NULL, NULL, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET"
                "   token_sha256 = excluded.token_sha256,"
                "   hub_mode = excluded.hub_mode,"
                "   lease_mode = NULL,"
                "   lease_until = NULL,"
                "   meta_json = CASE WHEN excluded.meta_json = '{}'"
                "               THEN hub_nodes.meta_json ELSE excluded.meta_json END",
                (node_name, tok_sha, hub_mode, meta_json, now),
            )
            self._hub_nodes_count_cache = None
        return {
            "node_name": node_name,
            "hub_mode": hub_mode,
            "node_token": node_token,
        }
