"""Data-directory layout. All state lives under DG_HOME (default ~/.device-gateway).

Environment overrides:
- DG_HOME:   redirect the data directory (tests MUST set this to a tmp dir).
- DG_CONFIG: point at an explicit config.jsonc instead of DG_HOME/config.jsonc.
"""

from __future__ import annotations

import os
from pathlib import Path


def dg_home() -> Path:
    env = os.environ.get("DG_HOME")
    if env:
        return Path(env).expanduser().absolute()
    return Path.home() / ".device-gateway"


def config_file() -> Path:
    env = os.environ.get("DG_CONFIG")
    if env:
        return Path(env).expanduser().absolute()
    return dg_home() / "config.jsonc"


def auth_file() -> Path:
    """Owner credentials (password), written by `dg init`, mode 0600."""
    return dg_home() / "auth.json"


def oauth_file() -> Path:
    """OAuth state: DCR clients, tickets, codes, access/refresh tokens."""
    return dg_home() / "oauth.json"


def audit_dir() -> Path:
    return dg_home() / "audit"


def jobs_dir() -> Path:
    return dg_home() / "jobs"


def shots_dir() -> Path:
    """Public screenshot drop zone served at /<pathSecret>/shots/<name> (HTTP, no OAuth)."""
    return dg_home() / "shots"


def jobs_db() -> Path:
    """SQLite job store (M2)."""
    return dg_home() / "jobs.db"


def jobs_logs_dir() -> Path:
    return jobs_dir() / "logs"


def job_log_path(job_id: str) -> Path:
    return jobs_logs_dir() / f"{job_id}.log"


def job_exit_path(job_id: str) -> Path:
    """Exit-code file written by the spawn wrapper just before the shell exits.

    Lets a restarted gateway recover the exit code of a job that finished
    while the gateway was down (DESIGN.md section 5.2).
    """
    return jobs_logs_dir() / f"{job_id}.exit"


def ensure_dirs() -> None:
    """Create the data directory tree (idempotent)."""
    for d in (dg_home(), audit_dir(), jobs_dir(), jobs_dir() / "logs"):
        d.mkdir(parents=True, exist_ok=True)
