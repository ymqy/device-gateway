"""Unified 4-zone filesystem & working-directory boundaries (SECRET / RED / YELLOW / GREEN)."""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..core import paths
from ..core.config import Config


class Zone(StrEnum):
    SECRET = "secret"
    RED = "red"
    YELLOW = "yellow"
    GREEN = "green"


CACHE_DIR_NAMES: frozenset[str] = frozenset({
    "dist",
    "build",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".venv",
    "target",
    ".next",
    ".turbo",
    ".cache",
})

_HOME_PROTECTED: tuple[tuple[str, str], ...] = (
    (".cloudflared", "Cloudflare tunnel credentials"),
    (".ssh", "SSH credentials directory"),
    (".gnupg", "GPG credentials directory"),
    (".aws", "AWS credentials directory"),
    ("Library/Keychains", "macOS Keychains"),
    ("Library/Cookies", "macOS Cookies"),
)

_GREEN_TEMP_RAW: tuple[str, ...] = ("/tmp", "/private/tmp", "/private/var/folders")
_SYSTEM_RED_RAW: tuple[str, ...] = (
    "/System",
    "/Library",
    "/Applications",
    "/bin",
    "/sbin",
    "/usr",
    "/opt",
    "/etc",
    "/private/etc",
    "/var",
    "/private/var",
)
_HOME_RED_SUBS: tuple[str, ...] = (
    "Library",
    "Applications",
    ".agents",
    "Documents",
    "Pictures",
    "Movies",
    "Music",
)
_YELLOW_ANCHOR_SUBS: tuple[str, ...] = ("Desktop", "Downloads", "dev")


def _realpath_list(items: tuple[str, ...]) -> list[Path]:
    return [Path(os.path.realpath(p)) for p in items]


def resolve_target_path(
    raw: str | Path, *, base: Path | None = None, follow_leaf: bool = True
) -> Path:
    """Resolve `raw` path; `follow_leaf=False` preserves leaf symlinks (`lstat` semantics)."""
    p = Path(os.path.expanduser(str(raw)))
    if not p.is_absolute():
        p = (base if base is not None else Path.cwd()) / p
    if follow_leaf or p.name in ("", ".", ".."):
        return Path(os.path.realpath(p))
    return Path(os.path.realpath(p.parent)) / p.name


def registered_skill_dirs(cfg: Config) -> list[Path]:
    dirs: list[Path] = []
    for base in cfg.resolved_skills_dirs():
        bp = Path(base)
        if not bp.is_dir():
            continue
        for entry in bp.iterdir():
            if not entry.name.startswith(".") and (entry / "SKILL.md").is_file():
                dirs.append(Path(os.path.realpath(entry)))
    return dirs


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


def classify_path(resolved: Path, *, allow_read_job_logs: bool = False) -> tuple[Zone, str]:
    """Single source of truth classifying a resolved path into SECRET / RED / YELLOW / GREEN."""
    if resolved.is_relative_to(Path(os.path.realpath(paths.shots_dir()))):
        return Zone.GREEN, "gateway shots"
    if _in_worktrees(resolved):
        return Zone.GREEN, "gateway worktrees"
    if allow_read_job_logs and resolved.is_relative_to(
        Path(os.path.realpath(paths.jobs_logs_dir()))
    ):
        return Zone.YELLOW, "job logs"
    if reason := is_protected_path(resolved, allow_read_job_logs=allow_read_job_logs):
        return Zone.SECRET, reason

    home = Path(os.path.realpath(Path.home()))
    if resolved.is_relative_to(home):
        for sub in _HOME_RED_SUBS:
            target = Path(os.path.realpath(home / sub))
            if resolved.is_relative_to(target):
                return Zone.RED, f"~/{sub}"
        rel_parts = resolved.relative_to(home).parts
        if any(part in CACHE_DIR_NAMES for part in rel_parts):
            return Zone.GREEN, "cache/build directory"
        return Zone.YELLOW, "home workspace"

    if any(resolved.is_relative_to(gp) for gp in _realpath_list(_GREEN_TEMP_RAW)):
        return Zone.GREEN, "system temp"
    for sys_p in _realpath_list(_SYSTEM_RED_RAW):
        if resolved.is_relative_to(sys_p):
            return Zone.RED, str(sys_p)
    if resolved == Path("/"):
        return Zone.RED, "/"
    return Zone.RED, "outside home/temp"


def _check_access(
    cfg: Config,
    resolved: Path,
    raw: str,
    *,
    label: str,
    allow_read_job_logs: bool,
    enforce_roots: bool,
    write: bool = False,
) -> dict[str, Any] | None:
    zone, detail = classify_path(resolved, allow_read_job_logs=allow_read_job_logs)
    if zone == Zone.SECRET:
        return {
            "ok": False,
            "error": f"{label} access to protected path denied ({detail})",
            "hint": "Credential and gateway state directories are off-limits.",
            "path": raw,
        }
    if write:
        if zone != Zone.GREEN and ".git" in resolved.parts:
            return {
                "ok": False,
                "error": f"{label} write inside .git directory denied",
                "hint": "Use git commands instead of mutating .git metadata directly.",
                "path": raw,
            }
        if enforce_roots and cfg.roots and not _in_worktrees(resolved):
            roots = allowed_roots(cfg)
            if not any(resolved.is_relative_to(r) for r in roots):
                return {
                    "ok": False,
                    "error": f"{label} outside allowed roots",
                    "hint": f"allowed roots: {[str(r) for r in roots]} (config `roots`)",
                    "path": raw,
                }
        elif enforce_roots and not cfg.roots and zone == Zone.RED:
            msg = (
                f"{label} write outside home/temp denied"
                if detail == "outside home/temp"
                else f"{label} write in red zone denied ({detail})"
            )
            return {
                "ok": False,
                "error": msg,
                "hint": "Write inside ~/dev, ~/Desktop, ~/Downloads, or /tmp.",
                "path": raw,
            }
        return None

    if any(resolved.is_relative_to(sd) for sd in registered_skill_dirs(cfg)):
        return None
    if enforce_roots and cfg.roots and not _in_worktrees(resolved):
        roots = allowed_roots(cfg)
        if not any(resolved.is_relative_to(r) for r in roots):
            return {
                "ok": False,
                "error": f"{label} outside allowed roots",
                "hint": f"allowed roots: {[str(r) for r in roots]} (config `roots`)",
                "path": raw,
            }
    return None


def check_delete_target(
    raw_arg: str, *, cwd: Path | None = None, check_disk_state: bool = True
) -> tuple[str, str] | None:
    """Return `(rule, reason)` if deleting `raw_arg` violates the 4-zone deletion contract."""
    if not raw_arg:
        return None
    target = resolve_target_path(raw_arg, base=cwd, follow_leaf=False)
    zone, detail = classify_path(target)
    if zone == Zone.SECRET:
        return ("protected path", f"{raw_arg} points inside a protected dir ({detail})")
    if zone == Zone.RED:
        return ("rm red zone", f"{raw_arg} is inside protected red zone ({detail})")
    if zone == Zone.GREEN:
        return None

    # Zone.YELLOW: guard anchors, .git metadata, and non-symlink git repo roots
    home = Path(os.path.realpath(Path.home()))
    anchors = {home, *(Path(os.path.realpath(home / sub)) for sub in _YELLOW_ANCHOR_SUBS)}
    if target in anchors:
        return ("workspace anchor", f"refusing to delete workspace root anchor {raw_arg}")
    if target.name == ".git" or (
        target.is_relative_to(home) and ".git" in target.relative_to(home).parts
    ):
        return ("git repository protection", f"refusing to delete .git path {raw_arg}")
    if (
        check_disk_state
        and not target.is_symlink()
        and target.is_dir()
        and (target / ".git").exists()
    ):
        return (
            "git repository protection",
            f"refusing to delete git repository root {raw_arg}",
        )
    return None


def resolve_fs_path(
    cfg: Config, raw_path: str, *, write: bool = False
) -> tuple[Path | None, dict[str, Any] | None]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, {"ok": False, "error": "path must be a non-empty string"}
    resolved = resolve_target_path(raw_path, base=Path.home(), follow_leaf=True)
    if err := _check_access(
        cfg,
        resolved,
        raw_path,
        label="path",
        allow_read_job_logs=not write,
        enforce_roots=True,
        write=write,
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
        cfg,
        resolved,
        cwd,
        label="cwd",
        allow_read_job_logs=False,
        enforce_roots=bool(cfg.roots),
        write=False,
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
