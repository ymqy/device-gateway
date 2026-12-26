"""Unified 4-zone filesystem & working-directory boundaries (SECRET / RED / YELLOW / GREEN)."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..core import config as paths
from ..core.config import Config
from ..core.db import GatewayDB, register_rule_change_listener


class Zone(StrEnum):
    SECRET = "secret"
    RED = "red"
    YELLOW = "yellow"
    GREEN = "green"


class AccessLevel(StrEnum):
    NONE = "none"
    READ = "read"
    READ_WRITE = "read_write"


@dataclass(frozen=True)
class PathRule:
    path: str
    access: AccessLevel
    note: str = ""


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
    (".config/device-gateway", "gateway state directory"),
    (".config/bitwarden", "Bitwarden CLI credentials"),
    (".device-gateway", "legacy gateway state directory"),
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

_CACHE_LOCK = threading.Lock()
_CACHED_STAMP: tuple[str, int, int, int, int] | None = None
_CACHED_RULES: tuple[PathRule, ...] = ()


def invalidate_path_rules_cache() -> None:
    global _CACHED_STAMP, _CACHED_RULES
    with _CACHE_LOCK:
        _CACHED_STAMP = None
        _CACHED_RULES = ()


register_rule_change_listener(invalidate_path_rules_cache)


def _db_stat_stamp(db_file: Path) -> tuple[str, int, int, int, int]:
    try:
        st = db_file.stat()
        db_m, db_s = st.st_mtime_ns, st.st_size
    except OSError:
        return (str(db_file), -1, -1, -1, -1)
    wal = Path(f"{db_file}-wal")
    try:
        wst = wal.stat()
        wal_m, wal_s = wst.st_mtime_ns, wst.st_size
    except OSError:
        wal_m, wal_s = 0, 0
    return (str(db_file), db_m, db_s, wal_m, wal_s)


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


def _parse_rule_rows(raw_rows: Sequence[dict[str, Any]]) -> list[PathRule]:
    rules: list[PathRule] = []
    for row in raw_rows:
        try:
            level = AccessLevel(str(row.get("access") or ""))
        except ValueError:
            continue
        p = str(row.get("path") or "").strip()
        if not p:
            continue
        rules.append(PathRule(path=p, access=level, note=str(row.get("note") or "")))
    return rules


def load_path_rules(db: GatewayDB | None = None) -> list[PathRule]:
    """Load directory ACL rules from GatewayDB or stat-validated in-memory cache."""
    global _CACHED_STAMP, _CACHED_RULES
    if db is not None:
        return _parse_rule_rows(db.list_path_rules())

    db_file = paths.gateway_db()
    stamp = _db_stat_stamp(db_file)
    if stamp[1] < 0:
        return []
    with _CACHE_LOCK:
        if stamp == _CACHED_STAMP:
            return list(_CACHED_RULES)

    raw_rows: list[dict[str, Any]] = []
    with contextlib.suppress(sqlite3.Error, OSError):
        conn = sqlite3.connect(str(db_file), timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT path, access, note FROM path_rules ORDER BY path ASC"
            ).fetchall()
            raw_rows = [{"path": r[0], "access": r[1], "note": r[2]} for r in rows]
        finally:
            conn.close()

    parsed = tuple(_parse_rule_rows(raw_rows))
    with _CACHE_LOCK:
        _CACHED_STAMP = _db_stat_stamp(db_file)
        _CACHED_RULES = parsed
    return list(parsed)


def match_path_rule(resolved: Path, rules: Sequence[PathRule]) -> PathRule | None:
    """Return the longest-prefix PathRule matching `resolved`, if any."""
    best: PathRule | None = None
    best_depth = -1
    for rule in rules:
        rp = Path(rule.path)
        if resolved.is_relative_to(rp):
            depth = len(rp.parts)
            if depth > best_depth:
                best = rule
                best_depth = depth
    return best


def is_denied_by_rule(resolved: Path, rules: Sequence[PathRule]) -> bool:
    matched = match_path_rule(resolved, rules)
    return matched is not None and matched.access == AccessLevel.NONE


def validate_path_rule(
    raw_path: str, access: str, note: str = ""
) -> tuple[PathRule | None, str | None]:
    """Validate and normalize a directory ACL rule; rejects Zone.SECRET and '/' read_write."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "path must not be empty"
    try:
        level = AccessLevel(str(access).strip())
    except ValueError:
        return None, f"invalid access level: {access!r} (expected none, read, or read_write)"
    resolved = resolve_target_path(raw_path.strip(), base=Path.home(), follow_leaf=True)
    zone, detail = classify_path(resolved)
    if zone == Zone.SECRET:
        return None, f"cannot configure rule inside protected path ({detail})"
    if resolved == Path("/") and level == AccessLevel.READ_WRITE:
        return None, "cannot grant read_write on '/' directly"
    clean_note = str(note or "").strip()[:200]
    return PathRule(path=str(resolved), access=level, note=clean_note), None


def _check_access(
    cfg: Config,
    resolved: Path,
    raw: str,
    *,
    label: str,
    allow_read_job_logs: bool,
    enforce_roots: bool,
    write: bool = False,
    rules: Sequence[PathRule] | None = None,
) -> dict[str, Any] | None:
    zone, detail = classify_path(resolved, allow_read_job_logs=allow_read_job_logs)
    if zone == Zone.SECRET:
        return {
            "ok": False,
            "error": f"{label} access to protected path denied ({detail})",
            "hint": "Credential and gateway state directories are off-limits.",
            "path": raw,
        }

    active_rules = load_path_rules() if rules is None else rules
    matched = None if _in_worktrees(resolved) else match_path_rule(resolved, active_rules)
    if matched is not None:
        if matched.access == AccessLevel.NONE:
            return {
                "ok": False,
                "error": f"{label} access denied by directory rule ({matched.path} = none)",
                "hint": "Adjust directory permissions in the Console if access is intended.",
                "path": raw,
            }
        if write:
            if matched.access == AccessLevel.READ:
                return {
                    "ok": False,
                    "error": f"{label} write denied by directory rule ({matched.path} = read)",
                    "hint": "Directory is configured as read-only in Directory Permissions.",
                    "path": raw,
                }
            if zone != Zone.GREEN and ".git" in resolved.parts:
                return {
                    "ok": False,
                    "error": f"{label} write inside .git directory denied",
                    "hint": "Use git commands instead of mutating .git metadata directly.",
                    "path": raw,
                }
            return None
        return None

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
    raw_arg: str,
    *,
    cwd: Path | None = None,
    check_disk_state: bool = True,
    rules: Sequence[PathRule] | None = None,
) -> tuple[str, str] | None:
    """Return `(rule, reason)` if deleting `raw_arg` violates 4-zone or ACL deletion rules."""
    if not raw_arg:
        return None
    target = resolve_target_path(raw_arg, base=cwd, follow_leaf=False)
    zone, detail = classify_path(target)
    if zone == Zone.SECRET:
        return ("protected path", f"{raw_arg} points inside a protected dir ({detail})")

    active_rules = load_path_rules() if rules is None else rules
    matched = None if _in_worktrees(target) else match_path_rule(target, active_rules)
    if matched is not None:
        if matched.access == AccessLevel.NONE:
            return (
                "directory rule",
                f"{raw_arg} is denied by directory rule ({matched.path} = none)",
            )
        if matched.access == AccessLevel.READ:
            return (
                "directory rule",
                f"{raw_arg} is read-only by directory rule ({matched.path} = read)",
            )

    if not _in_worktrees(target):
        for r in active_rules:
            if r.access in (AccessLevel.NONE, AccessLevel.READ):
                rp = Path(r.path)
                if rp != target and rp.is_relative_to(target):
                    return (
                        "directory rule",
                        f"refusing to delete {raw_arg}: contains protected child rule "
                        f"{r.path} ({r.access.value})",
                    )

    if zone == Zone.RED and (matched is None or matched.access != AccessLevel.READ_WRITE):
        return ("rm red zone", f"{raw_arg} is inside protected red zone ({detail})")
    if zone == Zone.GREEN:
        return None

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
    cfg: Config,
    raw_path: str,
    *,
    write: bool = False,
    rules: Sequence[PathRule] | None = None,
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
        rules=rules,
    ):
        return None, err
    return resolved, None


def resolve_workdir(
    cfg: Config,
    cwd: str | None,
    *,
    write: bool = False,
    rules: Sequence[PathRule] | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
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
        write=write,
        rules=rules,
    ):
        return None, err
    return str(resolved), None


def search_exclude_args(
    search_root: Path,
    *,
    use_rg: bool,
    rules: Sequence[PathRule] | None = None,
) -> list[str]:
    names = [name for name, _ in _HOME_PROTECTED]
    dg = Path(os.path.realpath(paths.dg_home()))
    if dg.is_relative_to(search_root):
        rel = dg.relative_to(search_root).as_posix()
        if rel and rel != "." and rel not in names:
            names.append(rel)
    active_rules = load_path_rules() if rules is None else rules
    for r in active_rules:
        if r.access == AccessLevel.NONE:
            rp = Path(r.path)
            if rp != search_root and rp.is_relative_to(search_root):
                rel = rp.relative_to(search_root).as_posix()
                if rel and rel != "." and rel not in names:
                    names.append(rel)
    flag = "--glob" if use_rg else "--exclude-dir"
    return [v for pat in names for v in (flag, f"!{pat}/**" if use_rg else Path(pat).name)]


def evaluate_path_access(
    cfg: Config, raw_path: str, *, rules: Sequence[PathRule] | None = None
) -> dict[str, Any]:
    """Evaluate effective read/write/delete access for one path (for simulator UI)."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"ok": False, "error": "path must not be empty"}
    active_rules = load_path_rules() if rules is None else rules
    resolved = resolve_target_path(raw_path.strip(), base=Path.home(), follow_leaf=True)
    zone, detail = classify_path(resolved, allow_read_job_logs=True)
    matched = None if _in_worktrees(resolved) else match_path_rule(resolved, active_rules)

    read_err = _check_access(
        cfg,
        resolved,
        raw_path,
        label="path",
        allow_read_job_logs=True,
        enforce_roots=True,
        write=False,
        rules=active_rules,
    )
    write_err = _check_access(
        cfg,
        resolved,
        raw_path,
        label="path",
        allow_read_job_logs=False,
        enforce_roots=True,
        write=True,
        rules=active_rules,
    )
    del_err = check_delete_target(
        raw_path.strip(), cwd=Path.home(), check_disk_state=True, rules=active_rules
    )

    return {
        "ok": True,
        "raw": raw_path.strip(),
        "resolved": str(resolved),
        "exists": os.path.lexists(resolved),
        "is_dir": resolved.is_dir(),
        "zone": zone.value,
        "zone_detail": detail,
        "matched_rule": (
            {"path": matched.path, "access": matched.access.value, "note": matched.note}
            if matched is not None
            else None
        ),
        "read": read_err is None,
        "write": write_err is None,
        "delete": del_err is None,
        "read_reason": read_err["error"] if read_err else "",
        "write_reason": write_err["error"] if write_err else "",
        "delete_reason": f"{del_err[0]}: {del_err[1]}" if del_err else "",
    }
