"""Unified filesystem & working-directory security boundaries (roots + protected dirs)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..core import paths
from ..core.config import Config

_HOME_PROTECTED: tuple[tuple[str, str], ...] = (
    (".cloudflared", "Cloudflare tunnel credentials"),
    (".ssh", "SSH credentials directory"),
    (".gnupg", "GPG credentials directory"),
    (".aws", "AWS credentials directory"),
)


def allowed_roots(cfg: Config) -> list[Path]:
    return [Path(os.path.realpath(os.path.expanduser(r))) for r in (cfg.roots or ["~"])]


def protected_roots() -> list[tuple[Path, str]]:
    home = Path.home()
    entries = [
        (paths.dg_home(), "gateway state directory"),
        *((home / name, reason) for name, reason in _HOME_PROTECTED),
    ]
    return [(Path(os.path.realpath(p)), reason) for p, reason in entries]


def _in_worktrees(resolved: Path) -> bool:
    return resolved.is_relative_to(Path(os.path.realpath(paths.worktrees_dir())))


def is_protected_path(resolved: Path, *, allow_read_job_logs: bool = False) -> str | None:
    if resolved.is_relative_to(Path(os.path.realpath(paths.shots_dir()))):
        return None
    if _in_worktrees(resolved):
        return None
    if allow_read_job_logs and resolved.is_relative_to(
        Path(os.path.realpath(paths.jobs_logs_dir()))
    ):
        return None
    for root, reason in protected_roots():
        if resolved.is_relative_to(root):
            return reason
    return None


def _check_access(
    cfg: Config,
    resolved: Path,
    raw: str,
    *,
    label: str,
    allow_read_job_logs: bool,
    enforce_roots: bool,
) -> dict[str, Any] | None:
    if reason := is_protected_path(resolved, allow_read_job_logs=allow_read_job_logs):
        return {
            "ok": False,
            "error": f"{label} access to protected path denied ({reason})",
            "hint": "Credential and gateway state directories are off-limits.",
            "path": raw,
        }
    if enforce_roots and not _in_worktrees(resolved):
        roots = allowed_roots(cfg)
        if not any(resolved.is_relative_to(r) for r in roots):
            return {
                "ok": False,
                "error": f"{label} outside allowed roots",
                "hint": f"allowed roots: {[str(r) for r in roots]} (config `roots`)",
                "path": raw,
            }
    return None


def resolve_fs_path(
    cfg: Config, raw_path: str, *, write: bool = False
) -> tuple[Path | None, dict[str, Any] | None]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, {"ok": False, "error": "path must be a non-empty string"}
    p = Path(os.path.expanduser(raw_path))
    if not p.is_absolute():
        p = Path.home() / p
    resolved = Path(os.path.realpath(p))
    if err := _check_access(
        cfg, resolved, raw_path, label="path", allow_read_job_logs=not write, enforce_roots=True
    ):
        return None, err
    return resolved, None


def resolve_workdir(cfg: Config, cwd: str | None) -> tuple[str | None, dict[str, Any] | None]:
    if cwd is None:
        return None, None
    if not isinstance(cwd, str) or not cwd.strip():
        return None, {"ok": False, "error": "cwd must be a non-empty string"}
    expanded = os.path.expanduser(cwd)
    if not os.path.isdir(expanded):
        return None, {"ok": False, "error": f"cwd does not exist: {expanded}"}
    resolved = Path(os.path.realpath(expanded))
    if err := _check_access(
        cfg, resolved, cwd, label="cwd", allow_read_job_logs=False, enforce_roots=bool(cfg.roots)
    ):
        return None, err
    return str(resolved), None


def search_exclude_args(search_root: Path, *, use_rg: bool) -> list[str]:
    names = [".device-gateway", *(name for name, _ in _HOME_PROTECTED)]
    dg = Path(os.path.realpath(paths.dg_home()))
    if dg.is_relative_to(search_root):
        rel = dg.relative_to(search_root).as_posix()
        if rel and rel != "." and rel not in names:
            names.append(rel)
    flag = "--glob" if use_rg else "--exclude-dir"
    return [v for pat in names for v in (flag, f"!{pat}/**" if use_rg else Path(pat).name)]
