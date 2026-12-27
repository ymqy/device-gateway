"""Unified 4-zone filesystem & working-directory boundaries (SECRET / RED / YELLOW / GREEN)."""

from __future__ import annotations

import contextlib
import os
import posixpath
import re
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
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


def describe_default_baseline_rules() -> list[dict[str, Any]]:
    """Return structured metadata describing the built-in 4-zone default directory baseline."""
    yellow_paths = [
        *(f"~/{s}" for s in ("dev", "srv", "Desktop", "Downloads")),
        "~/*",
    ]
    green_paths = [
        "/tmp",
        "~/.config/device-gateway/shots",
        "~/.config/device-gateway/worktrees",
        "node_modules / .venv / dist / build / target",
    ]
    red_home_paths = [f"~/{s}" for s in _HOME_RED_SUBS]
    red_sys_paths = [
        p for p in _SYSTEM_RED_RAW if not p.startswith("/private/")
    ]
    secret_paths = [
        f"~/{sub}" for sub, _ in _HOME_PROTECTED if sub != ".device-gateway"
    ]
    return [
        {
            "id": "yellow_workspace",
            "zone": Zone.YELLOW.value,
            "access": AccessLevel.READ_WRITE.value,
            "locked": False,
            "paths": yellow_paths,
            "prefill_paths": ["~/dev", "~/srv", "~/Desktop", "~/Downloads"],
            "title_zh": "工作区黄区",
            "title_en": "Workspace (Yellow)",
            "note_zh": (
                "允许读取、写入与删除（rm 自动转入废纸篓；"
                "~、~/dev、~/Desktop、~/Downloads 根目录本身与 .git 元数据受防误删保护）"
            ),
            "note_en": (
                "Read, write, and reversible Trash delete "
                "(~, ~/dev, ~/Desktop, ~/Downloads anchors and .git protected)."
            ),
        },
        {
            "id": "green_temp_cache",
            "zone": Zone.GREEN.value,
            "access": AccessLevel.READ_WRITE.value,
            "locked": False,
            "paths": green_paths,
            "prefill_paths": ["/tmp"],
            "title_zh": "临时与缓存绿区",
            "title_en": "Temp & Build Cache (Green)",
            "note_zh": "允许自由读写与清理临时文件、截图目录、隔离工作树及构建缓存产物",
            "note_en": (
                "Full read/write/clean access for temp dirs, gateway shots/worktrees, "
                "and build caches."
            ),
        },
        {
            "id": "red_home",
            "zone": Zone.RED.value,
            "access": AccessLevel.READ.value,
            "locked": False,
            "paths": red_home_paths,
            "prefill_paths": ["~/Documents", "~/Pictures", "~/.agents"],
            "title_zh": "个人与配置红区",
            "title_en": "Personal & Config (Red)",
            "note_zh": (
                "默认仅允许只读查看（含已注册 SKILL.md），禁止写入与删除；"
                "可在上方添加规则对指定子目录放开读写或设为禁止"
            ),
            "note_en": (
                "Read-only by default (writes & deletes blocked); "
                "add an override rule above to grant write or deny."
            ),
        },
        {
            "id": "red_system",
            "zone": Zone.RED.value,
            "access": AccessLevel.READ.value,
            "locked": False,
            "paths": red_sys_paths,
            "prefill_paths": ["/opt", "/etc"],
            "title_zh": "系统环境红区",
            "title_en": "System Paths (Red)",
            "note_zh": "系统与运行环境默认仅允许只读排障，禁止写入与删除",
            "note_en": "System directories are read-only for inspection; writes & deletes blocked.",
        },
        {
            "id": "secret_locked",
            "zone": Zone.SECRET.value,
            "access": AccessLevel.NONE.value,
            "locked": True,
            "paths": secret_paths,
            "prefill_paths": [],
            "title_zh": "密钥与凭证禁区",
            "title_en": "Credentials & Secrets (Locked)",
            "note_zh": "读写删全部禁止；在每台机器本地硬编码锁定，添加任何规则均不可覆盖",
            "note_en": (
                "All read/write/delete blocked; permanently locked locally on every machine."
            ),
        },
    ]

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


_HOME_USER_PREFIX_RE = re.compile(r"^/(?:private/)?(?:Users|home)/[^/]+(?:/(.*))?$")
_ROOT_HOME_PREFIX_RE = re.compile(r"^/root(?:/(.*))?$")
_VIRTUAL_HOME = "/__dg_home__"


def _normalize_portable_tilde(raw: str) -> tuple[str | None, str | None]:
    """Normalize `~` / `~/...` into a clean portable path without escaping home."""
    s = raw.strip()
    if s in ("~", "~/"):
        return "~", None
    if not s.startswith("~/"):
        return None, "expected ~/ prefix"
    rel = posixpath.normpath(s[2:])
    if rel in ("", "."):
        return "~", None
    if rel == ".." or rel.startswith("../"):
        return None, "portable '~/' path must not escape home directory"
    return f"~/{rel}", None


def _extract_portable_home_rel(portable_path: str) -> str | None:
    if portable_path == "~":
        return ""
    if portable_path.startswith("~/"):
        return portable_path[2:]
    if m := _HOME_USER_PREFIX_RE.match(portable_path):
        return m.group(1) or ""
    if m := _ROOT_HOME_PREFIX_RE.match(portable_path):
        return m.group(1) or ""
    return None


def _is_portable_protected_path(portable_path: str) -> str | None:
    """Reject credential/gateway secret directories across macOS/Linux user homes."""
    rel = _extract_portable_home_rel(portable_path)
    if rel is not None and rel != "":
        rel_p = PurePosixPath(rel)
        for prot_sub, reason in _HOME_PROTECTED:
            prot_p = PurePosixPath(prot_sub)
            if rel_p == prot_p or rel_p.is_relative_to(prot_p):
                return reason
    if portable_path.startswith("/"):
        dg_real = Path(os.path.realpath(paths.dg_home()))
        dg_raw = paths.dg_home()
        cand = Path(os.path.realpath(portable_path))
        shots = Path(os.path.realpath(paths.shots_dir()))
        wt = Path(os.path.realpath(paths.worktrees_dir()))
        if (
            not cand.is_relative_to(shots)
            and not cand.is_relative_to(wt)
            and (cand.is_relative_to(dg_real) or Path(portable_path).is_relative_to(dg_raw))
        ):
            return "gateway state directory"
    return None


def _to_portable_home_path(resolved: Path) -> str | None:
    """If `resolved` sits inside local `Path.home()`, return portable `~` or `~/...`."""
    home_raw = Path.home()
    home_real = Path(os.path.realpath(home_raw))
    for base in (home_real, home_raw):
        if resolved == base:
            return "~"
        if resolved.is_relative_to(base):
            rel = resolved.relative_to(base).as_posix()
            return f"~/{rel}" if rel and rel != "." else "~"
    return None


def validate_fleet_path_rule(
    scope: str,
    raw_path: str,
    access: str,
    note: str = "",
    *,
    hub_self_name: str = "",
) -> tuple[dict[str, str] | None, str | None]:
    """Validate & normalize a Hub-authoritative fleet path rule (`*` or single device)."""
    try:
        clean_scope = GatewayDB._validate_rule_scope(scope)
    except ValueError as exc:
        return None, str(exc)

    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "path must not be empty"
    try:
        level = AccessLevel(str(access).strip())
    except ValueError:
        return None, f"invalid access level: {access!r} (expected none, read, or read_write)"

    raw = raw_path.strip()
    is_global = clean_scope == "*"
    is_hub_local = bool(hub_self_name) and clean_scope == hub_self_name

    if raw == "~" or raw.startswith("~/"):
        stored, norm_err = _normalize_portable_tilde(raw)
        if stored is None:
            return None, norm_err or "invalid '~/' path"
    elif raw.startswith("/"):
        if is_global:
            resolved_local = resolve_target_path(raw, base=Path.home(), follow_leaf=True)
            portable = _to_portable_home_path(resolved_local)
            stored = portable if portable is not None else posixpath.normpath(raw)
        elif is_hub_local:
            stored = str(resolve_target_path(raw, base=Path.home(), follow_leaf=True))
        else:
            stored = posixpath.normpath(raw)
    else:
        if is_hub_local:
            stored = str(resolve_target_path(raw, base=Path.home(), follow_leaf=True))
        else:
            stored, norm_err = _normalize_portable_tilde(f"~/{raw}")
            if stored is None:
                return None, norm_err or "invalid relative path"

    if stored == "/" and level == AccessLevel.READ_WRITE:
        return None, "cannot grant read_write on '/' directly"

    if reason := _is_portable_protected_path(stored):
        return None, f"cannot configure rule inside protected path ({reason})"

    if is_global or is_hub_local:
        local_resolved = resolve_target_path(stored, base=Path.home(), follow_leaf=True)
        zone, detail = classify_path(local_resolved)
        if zone == Zone.SECRET:
            return None, f"cannot configure rule inside protected path ({detail})"
        if local_resolved == Path("/") and level == AccessLevel.READ_WRITE:
            return None, "cannot grant read_write on '/' directly"

    clean_note = str(note or "").strip()[:200]
    return {
        "scope": clean_scope,
        "path": stored,
        "access": level.value,
        "note": clean_note,
    }, None


def expand_portable_path_local(portable_path: str, *, home: Path | None = None) -> Path:
    """Expand a portable (`~/...`) or absolute rule path onto the current machine."""
    raw = str(portable_path or "").strip()
    base_home = Path(os.path.realpath(home)) if home is not None else Path.home()
    if raw == "~":
        return Path(os.path.realpath(base_home))
    if raw.startswith("~/"):
        return Path(os.path.realpath(base_home / raw[2:]))
    return resolve_target_path(raw, base=base_home, follow_leaf=True)


def compile_specs_to_local_rows(
    specs: Sequence[Mapping[str, Any]], *, home: Path | None = None
) -> list[dict[str, Any]]:
    """Compile Hub rule specs (`*` + node-specific) into local resolved `path_rules` rows.

    Precedence at equal resolved path: node-specific scope overrides `*`.
    Layer 2 Sovereignty: any rule resolving into local `Zone.SECRET` or `/` `read_write` is dropped.
    """
    ordered = sorted(
        specs,
        key=lambda s: (
            0 if str(s.get("scope") or "*").strip() == "*" else 1,
            str(s.get("path") or ""),
        ),
    )
    by_path: dict[str, dict[str, Any]] = {}
    now = time.time()
    for spec in ordered:
        raw = str(spec.get("path") or "").strip()
        if not raw:
            continue
        try:
            level = AccessLevel(str(spec.get("access") or "").strip())
        except ValueError:
            continue
        if _is_portable_protected_path(raw):
            continue
        resolved = expand_portable_path_local(raw, home=home)
        zone, _ = classify_path(resolved)
        if zone == Zone.SECRET:
            continue
        if resolved == Path("/") and level == AccessLevel.READ_WRITE:
            continue
        key = str(resolved)
        by_path[key] = {
            "path": key,
            "access": level.value,
            "note": str(spec.get("note") or "").strip()[:200],
            "updated_at": float(spec.get("updated_at") or now),
        }
    return [by_path[k] for k in sorted(by_path)]


def apply_synced_path_rules(
    db: GatewayDB, specs: Sequence[Mapping[str, Any]], *, home: Path | None = None
) -> int:
    """Compile synced Hub rules onto this node and atomically replace local `path_rules`."""
    rows = compile_specs_to_local_rows(specs, home=home)
    db.replace_local_path_rules(rows)
    return len(rows)


def sync_hub_local_path_rules(db: GatewayDB, hub_self_name: str) -> int:
    """Compile Hub's own effective fleet rules (`*` + `hub_self_name`) into local `path_rules`."""
    specs = db.effective_fleet_rules_for_node(hub_self_name)
    return apply_synced_path_rules(db, specs)


def _portable_compare_path(portable_path: str) -> PurePosixPath:
    if portable_path == "~":
        return PurePosixPath(_VIRTUAL_HOME)
    if portable_path.startswith("~/"):
        return PurePosixPath(f"{_VIRTUAL_HOME}/{portable_path[2:]}")
    return PurePosixPath(posixpath.normpath(portable_path))


def _classify_portable_path(portable_path: str) -> tuple[Zone, str]:
    if reason := _is_portable_protected_path(portable_path):
        return Zone.SECRET, reason
    rel = _extract_portable_home_rel(portable_path)
    if rel is not None:
        if rel:
            rel_p = PurePosixPath(rel)
            for sub in _HOME_RED_SUBS:
                sub_p = PurePosixPath(sub)
                if rel_p == sub_p or rel_p.is_relative_to(sub_p):
                    return Zone.RED, f"~/{sub}"
            if any(part in CACHE_DIR_NAMES for part in rel_p.parts):
                return Zone.GREEN, "cache/build directory"
        return Zone.YELLOW, "home workspace"
    p = PurePosixPath(posixpath.normpath(portable_path))
    for gp in _GREEN_TEMP_RAW:
        gpp = PurePosixPath(gp)
        if p == gpp or p.is_relative_to(gpp):
            return Zone.GREEN, "system temp"
    for sp in _SYSTEM_RED_RAW:
        spp = PurePosixPath(sp)
        if p == spp or p.is_relative_to(spp):
            return Zone.RED, sp
    if p == PurePosixPath("/"):
        return Zone.RED, "/"
    return Zone.RED, "outside home/temp"


def evaluate_offline_node_path(
    raw_path: str,
    specs: Sequence[Mapping[str, Any]],
    *,
    node_name: str,
) -> dict[str, Any]:
    """Static portable access estimate for an offline Worker node."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"ok": False, "error": "path must not be empty"}
    raw = raw_path.strip()
    if raw == "~" or raw.startswith("~/"):
        norm, err = _normalize_portable_tilde(raw)
        if norm is None:
            return {"ok": False, "error": err or "invalid path"}
    elif raw.startswith("/"):
        norm = posixpath.normpath(raw)
    else:
        norm, err = _normalize_portable_tilde(f"~/{raw}")
        if norm is None:
            return {"ok": False, "error": err or "invalid path"}

    zone, detail = _classify_portable_path(norm)
    target_cmp = _portable_compare_path(norm)

    best_spec: Mapping[str, Any] | None = None
    best_key: tuple[int, int] = (-1, -1)
    compiled_specs: list[tuple[PurePosixPath, AccessLevel, Mapping[str, Any]]] = []
    for spec in specs:
        sp = str(spec.get("path") or "").strip()
        if not sp:
            continue
        try:
            lvl = AccessLevel(str(spec.get("access") or "").strip())
        except ValueError:
            continue
        if _is_portable_protected_path(sp):
            continue
        if sp == "/" and lvl == AccessLevel.READ_WRITE:
            continue
        cmp_p = _portable_compare_path(sp)
        compiled_specs.append((cmp_p, lvl, spec))
        if target_cmp == cmp_p or target_cmp.is_relative_to(cmp_p):
            is_specific = 0 if str(spec.get("scope") or "*").strip() == "*" else 1
            cand_key = (len(cmp_p.parts), is_specific)
            if cand_key > best_key:
                best_key = cand_key
                best_spec = spec

    read_err = ""
    write_err = ""
    del_err = ""
    matched_dict: dict[str, Any] | None = None

    if zone == Zone.SECRET:
        msg = f"path access to protected path denied ({detail})"
        read_err = msg
        write_err = msg
        del_err = f"protected path: {raw} points inside a protected dir ({detail})"
    else:
        if best_spec is not None:
            m_acc = AccessLevel(str(best_spec["access"]))
            m_path = str(best_spec["path"])
            matched_dict = {
                "path": m_path,
                "access": m_acc.value,
                "note": str(best_spec.get("note") or ""),
                "scope": str(best_spec.get("scope") or "*"),
            }
            if m_acc == AccessLevel.NONE:
                read_err = f"path access denied by directory rule ({m_path} = none)"
                write_err = read_err
                del_err = f"directory rule: {raw} is denied by directory rule ({m_path} = none)"
            elif m_acc == AccessLevel.READ:
                write_err = f"path write denied by directory rule ({m_path} = read)"
                del_err = f"directory rule: {raw} is read-only by directory rule ({m_path} = read)"
            elif zone != Zone.GREEN and ".git" in target_cmp.parts:
                write_err = "path write inside .git directory denied"
        else:
            if zone != Zone.GREEN and ".git" in target_cmp.parts:
                write_err = "path write inside .git directory denied"
            elif zone == Zone.RED:
                write_err = (
                    "path write outside home/temp denied"
                    if detail == "outside home/temp"
                    else f"path write in red zone denied ({detail})"
                )

        if not del_err:
            for cmp_p, lvl, spec in compiled_specs:
                if (
                    lvl in (AccessLevel.NONE, AccessLevel.READ)
                    and cmp_p != target_cmp
                    and cmp_p.is_relative_to(target_cmp)
                ):
                    del_err = (
                        f"directory rule: refusing to delete {raw}: "
                        f"contains protected child rule {spec['path']} ({lvl.value})"
                    )
                    break
        if not del_err:
            if zone == Zone.RED and (
                matched_dict is None or matched_dict["access"] != AccessLevel.READ_WRITE.value
            ):
                del_err = f"rm red zone: {raw} is inside protected red zone ({detail})"
            elif zone != Zone.GREEN:
                anchors = {
                    PurePosixPath(_VIRTUAL_HOME),
                    *(PurePosixPath(f"{_VIRTUAL_HOME}/{sub}") for sub in _YELLOW_ANCHOR_SUBS),
                }
                if target_cmp in anchors:
                    del_err = f"workspace anchor: refusing to delete workspace root anchor {raw}"
                elif ".git" in target_cmp.parts:
                    del_err = f"git repository protection: refusing to delete .git path {raw}"

    return {
        "ok": True,
        "node": node_name,
        "online": False,
        "offline_estimate": True,
        "raw": raw,
        "resolved": norm,
        "exists": False,
        "is_dir": False,
        "zone": zone.value,
        "zone_detail": detail,
        "matched_rule": matched_dict,
        "read": not read_err,
        "write": not write_err,
        "delete": not del_err,
        "read_reason": read_err,
        "write_reason": write_err,
        "delete_reason": del_err,
    }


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
