"""Data-directory layout under DG_HOME (default ~/.device-gateway; overridable via DG_CONFIG)."""

from __future__ import annotations

import os
from pathlib import Path


def dg_home() -> Path:
    env = os.environ.get("DG_HOME")
    return Path(env).expanduser().absolute() if env else Path.home() / ".device-gateway"


def config_file() -> Path:
    env = os.environ.get("DG_CONFIG")
    return Path(env).expanduser().absolute() if env else dg_home() / "config.jsonc"


def schema_file() -> Path:
    return dg_home() / "config.schema.json"


def auth_file() -> Path:
    return dg_home() / "auth.json"


def gateway_db() -> Path:
    return dg_home() / "gateway.db"


def audit_dir() -> Path:
    return dg_home() / "audit"


def jobs_dir() -> Path:
    return dg_home() / "jobs"


def jobs_logs_dir() -> Path:
    return jobs_dir() / "logs"


def job_log_path(job_id: str) -> Path:
    return jobs_logs_dir() / f"{job_id}.log"


def job_exit_path(job_id: str) -> Path:
    return jobs_logs_dir() / f"{job_id}.exit"


def job_last_path(job_id: str) -> Path:
    return jobs_logs_dir() / f"{job_id}.last"


def job_schema_path(job_id: str) -> Path:
    return jobs_logs_dir() / f"{job_id}.schema.json"


def shots_dir() -> Path:
    return dg_home() / "shots"


def libexec_dir() -> Path:
    return dg_home() / "libexec"


def rm_shim_path() -> Path:
    return libexec_dir() / "rm"


def agents_dir() -> Path:
    return dg_home() / "agents"


def workflows_dir() -> Path:
    return dg_home() / "workflows"


def worktrees_dir() -> Path:
    return dg_home() / "worktrees"


def snapshots_dir() -> Path:
    return dg_home() / "snapshots"


def snapshot_blobs_dir() -> Path:
    return snapshots_dir() / "blobs"


def snapshot_trash_dir() -> Path:
    return snapshots_dir() / "trash"


def ensure_dirs() -> None:
    for d in (
        dg_home(),
        audit_dir(),
        jobs_dir(),
        jobs_logs_dir(),
        shots_dir(),
        libexec_dir(),
        agents_dir(),
        workflows_dir(),
        worktrees_dir(),
        snapshots_dir(),
        snapshot_blobs_dir(),
        snapshot_trash_dir(),
    ):
        d.mkdir(parents=True, exist_ok=True)
