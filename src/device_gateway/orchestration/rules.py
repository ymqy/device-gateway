"""Node-scoped host rule files (`AGENTS.md` etc.): fresh metadata and read tools.

Rules belong to the controlled node. Each `dg serve` process resolves its own local
`rulesFiles` and reads them fresh from disk on every tool call, so Hub clients never see a
startup snapshot and never inherit another node's rules.
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

from ..core.config import Config

HOST_RULES_PROTOCOL = (
    "## Node-scoped host rules & skills\n"
    "Host rules and skills belong to the controlled node. Before acting on node N, call "
    "`rules.read(node=N)` to load that node's current host rule files (e.g. `AGENTS.md`); "
    "use `rules.list(node=N)` to inspect configured rule paths/hashes and "
    "`skill.list(node=N)` to inspect that node's skills. On a single-node endpoint the "
    "`node` argument may be omitted. Rules are read fresh from the controlled machine — "
    "never assume this session's startup instructions contain them and never apply one "
    "node's rules to another."
)


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _configured_paths(cfg: Config) -> list[str]:
    return [p for p in cfg.resolved_rules_files() if p and p.strip()]


def _read_rule_entry(
    configured: str,
    *,
    include_text: bool = False,
    offset: int = 0,
    limit: int = 0,
) -> dict[str, Any]:
    path = Path(configured).expanduser()
    entry: dict[str, Any] = {"configured": configured, "path": str(path)}
    try:
        if not path.exists():
            entry["exists"] = False
            return entry
        if not path.is_file():
            entry["exists"] = True
            entry["error"] = "not a regular file"
            return entry
        with path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            raw = fh.read()
    except FileNotFoundError:
        entry["exists"] = False
        return entry
    except OSError as exc:
        entry["exists"] = True
        entry["error"] = f"{type(exc).__name__}: {exc}"
        return entry

    entry["exists"] = True
    entry["bytes"] = len(raw)
    entry["mtime"] = _iso_utc(st.st_mtime)
    entry["sha256"] = hashlib.sha256(raw).hexdigest()
    if not include_text:
        return entry

    text = raw.decode("utf-8", errors="replace")
    start = min(max(0, offset), len(text))
    end = len(text) if limit <= 0 else min(len(text), start + limit)
    entry["chars"] = len(text)
    entry["totalChars"] = len(text)
    entry["offset"] = start
    if limit > 0:
        entry["limit"] = limit
    entry["text"] = text[start:end]
    entry["truncated"] = start > 0 or end < len(text)
    if end < len(text):
        entry["nextOffset"] = end
    return entry


def rule_files_metadata(cfg: Config) -> list[dict[str, Any]]:
    """Return configured rule file metadata for this node (never file contents)."""
    return [_read_rule_entry(p) for p in _configured_paths(cfg)]


def list_rules(cfg: Config) -> dict[str, Any]:
    """`rules.list`: configured host rule files on this node, metadata only."""
    return {
        "ok": True,
        "device": cfg.resolved_device_name(),
        "rules": rule_files_metadata(cfg),
    }


def _matches_selector(configured: str, selector: str) -> bool:
    expanded = os.path.expanduser(configured)
    if selector in (configured, expanded):
        return True
    sel_path = Path(selector).expanduser()
    cfg_path = Path(expanded)
    if sel_path.is_absolute() or "/" in selector:
        return str(cfg_path.resolve()) == str(sel_path.resolve())
    return cfg_path.name == selector


def read_rules(cfg: Config, file: str = "", offset: int = 0, limit: int = 0) -> dict[str, Any]:
    """`rules.read`: read this node's configured rule files fresh from disk.

    Only paths configured in `rulesFiles` are served; arbitrary paths are never read.
    Content is returned in full by default (no silent truncation). `offset` / `limit`
    paginate explicitly in characters.
    """
    try:
        start = int(offset)
        cap = int(limit)
    except (TypeError, ValueError):
        return {"ok": False, "error": "offset and limit must be integers"}
    if start < 0 or cap < 0:
        return {"ok": False, "error": "offset and limit must be >= 0"}

    paths = _configured_paths(cfg)
    selector = str(file or "").strip()
    selected = paths
    if selector:
        selected = [p for p in paths if _matches_selector(p, selector)]
        if not selected:
            return {
                "ok": False,
                "error": f"rule file not found: {selector}",
                "device": cfg.resolved_device_name(),
                "available": rule_files_metadata(cfg),
                "hint": (
                    "rules.read only serves host rule files configured in rulesFiles on this "
                    "node; call rules.list to inspect configured paths."
                ),
            }

    entries = [_read_rule_entry(p, include_text=True, offset=start, limit=cap) for p in selected]
    readable = [e for e in entries if "sha256" in e]
    if not readable:
        error = (
            f"rule file not found: {selector}"
            if selector
            else "no host rules file found on this node"
        )
        return {
            "ok": False,
            "error": error,
            "device": cfg.resolved_device_name(),
            "rules": entries,
            "hint": (
                "This node has no readable host rule file; continue with the gateway base "
                "instructions and tool descriptions, and do not assume another node's rules "
                "apply here."
            ),
        }
    return {"ok": True, "device": cfg.resolved_device_name(), "rules": entries}


def register_rules(server: Any, cfg: Config) -> None:
    server.register_tool(
        list_rules,
        cfg,
        name="rules.list",
        title="List host rule files",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "List host rule files configured on this node (path, exists, bytes, mtime, sha256) "
            "without content. Rules are node-scoped; pass `node` on a Hub to target a device."
        ),
    )
    server.register_tool(
        read_rules,
        cfg,
        name="rules.read",
        title="Read host rules",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Read this node's host rule files (e.g. AGENTS.md) fresh from disk — full text "
            "with sha256/mtime, never silently truncated. Call BEFORE acting on a node; rules "
            "differ per node. Optional `file` selects one configured file by path or filename; "
            "`offset`/`limit` paginate explicitly in characters."
        ),
    )
