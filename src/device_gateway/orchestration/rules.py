"""Node-scoped host rules: fresh metadata and read tools for every kind of node.

Rules belong to the controlled node:

- Device Gateway nodes resolve their own local ``rulesFiles`` and read them fresh from disk
  on every tool call.
- Hub-hosted virtual ``remoteNodes`` have no local ``dg serve``; the Hub serves their
  configured ``remoteNodes.<name>.rulesFiles`` (read fresh from Hub-local files) plus any
  ``instructions`` sent by the upstream MCP server during ``initialize``.

Hub clients therefore never see a startup snapshot and never inherit another node's rules.
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

from ..core.config import Config

INSTRUCTIONS_SELECTOR = "mcp:instructions"
_INSTRUCTIONS_ALIASES = frozenset(
    {INSTRUCTIONS_SELECTOR, "mcp://instructions", "instructions", "mcp-instructions"}
)

HOST_RULES_PROTOCOL = (
    "## Node-scoped host rules & skills\n"
    "Host rules and skills belong to the controlled node. Before acting on node N, call "
    "`rules.read(node=N)` to load that node's current host rules (e.g. `AGENTS.md`); "
    "use `rules.list(node=N)` to inspect rule sources/hashes and "
    "`skill.list(node=N)` to inspect that node's skills. On a single-node endpoint the "
    "`node` argument may be omitted. Rules are read fresh for the controlled node — "
    "Device Gateway nodes read their local rule files, while virtual remoteNodes serve "
    "their Hub-configured rule files and any upstream MCP initialize instructions. Never "
    "assume this session's startup instructions contain them and never apply one node's "
    "rules to another."
)


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _configured_paths(raw_paths: list[str] | tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for raw in raw_paths or ():
        configured = str(raw or "").strip()
        if configured:
            out.append(configured)
    return out


def _text_view(text: str, offset: int, limit: int) -> dict[str, Any]:
    start = min(max(0, offset), len(text))
    end = len(text) if limit <= 0 else min(len(text), start + limit)
    view: dict[str, Any] = {
        "chars": len(text),
        "totalChars": len(text),
        "offset": start,
        "text": text[start:end],
        "truncated": start > 0 or end < len(text),
    }
    if limit > 0:
        view["limit"] = limit
    if end < len(text):
        view["nextOffset"] = end
    return view


def _read_rule_entry(
    configured: str,
    *,
    include_text: bool = False,
    offset: int = 0,
    limit: int = 0,
) -> dict[str, Any]:
    path = Path(os.path.expanduser(configured))
    entry: dict[str, Any] = {
        "source": "file",
        "configured": configured,
        "path": str(path),
    }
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
    if include_text:
        entry.update(_text_view(raw.decode("utf-8", errors="replace"), offset, limit))
    return entry


def _instructions_entry(
    instructions: str,
    *,
    include_text: bool = False,
    offset: int = 0,
    limit: int = 0,
) -> dict[str, Any] | None:
    text = str(instructions or "").strip()
    if not text:
        return None
    raw = text.encode("utf-8")
    entry: dict[str, Any] = {
        "source": "mcp-instructions",
        "configured": INSTRUCTIONS_SELECTOR,
        "path": "mcp://instructions",
        "title": "Remote MCP initialize instructions",
        "exists": True,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    if include_text:
        entry.update(_text_view(text, offset, limit))
    return entry


def rule_sources_metadata(
    raw_paths: list[str] | tuple[str, ...], instructions: str = ""
) -> list[dict[str, Any]]:
    """Configured rule files plus optional upstream MCP instructions (metadata only)."""
    entries = [_read_rule_entry(p) for p in _configured_paths(raw_paths)]
    inst = _instructions_entry(instructions)
    if inst is not None:
        entries.append(inst)
    return entries


def rule_files_metadata(cfg: Config) -> list[dict[str, Any]]:
    """Return configured local rule file metadata for this node (never file contents)."""
    return rule_sources_metadata(cfg.resolved_rules_files())


def list_rules_for(
    raw_paths: list[str] | tuple[str, ...],
    *,
    device: str,
    instructions: str = "",
) -> dict[str, Any]:
    """List rule sources for a node without returning any rule text."""
    return {
        "ok": True,
        "device": device,
        "rules": rule_sources_metadata(raw_paths, instructions),
    }


def list_rules(cfg: Config) -> dict[str, Any]:
    """`rules.list`: configured host rule files on this Gateway node, metadata only."""
    return list_rules_for(cfg.resolved_rules_files(), device=cfg.resolved_device_name())


def _matches_selector(configured: str, selector: str) -> bool:
    expanded = os.path.expanduser(configured)
    if selector in (configured, expanded):
        return True
    sel_path = Path(selector).expanduser()
    cfg_path = Path(expanded)
    if sel_path.is_absolute() or "/" in selector:
        return str(cfg_path.resolve()) == str(sel_path.resolve())
    return cfg_path.name == selector


def _matches_instructions(selector: str) -> bool:
    return selector.strip().lower() in _INSTRUCTIONS_ALIASES


def read_rules_for(
    raw_paths: list[str] | tuple[str, ...],
    *,
    device: str,
    instructions: str = "",
    file: str = "",
    offset: int = 0,
    limit: int = 0,
    missing_hint: str = "",
) -> dict[str, Any]:
    """Read a node's rule sources fresh; returns full text unless explicit paging is used.

    Only configured rule files (or the upstream MCP instructions stream, if present) are
    served; arbitrary paths are never read. `offset` / `limit` paginate explicitly in
    characters.
    """
    try:
        start = int(offset)
        cap = int(limit)
    except (TypeError, ValueError):
        return {"ok": False, "error": "offset and limit must be integers"}
    if start < 0 or cap < 0:
        return {"ok": False, "error": "offset and limit must be >= 0"}

    paths = _configured_paths(raw_paths)
    selector = str(file or "").strip()
    selected_paths = paths
    include_instructions = bool(str(instructions or "").strip())
    if selector:
        if include_instructions and _matches_instructions(selector):
            selected_paths = []
            include_instructions = True
        else:
            selected_paths = [p for p in paths if _matches_selector(p, selector)]
            include_instructions = False
            if not selected_paths:
                return {
                    "ok": False,
                    "error": f"rule file not found: {selector}",
                    "device": device,
                    "available": rule_sources_metadata(raw_paths, instructions),
                    "hint": (
                        "rules.read only serves host rule files configured in rulesFiles on this "
                        "node (or `mcp:instructions` when the remote MCP server provides "
                        "initialize instructions); call rules.list to inspect rule sources."
                    ),
                }

    entries = [
        _read_rule_entry(p, include_text=True, offset=start, limit=cap) for p in selected_paths
    ]
    if include_instructions:
        inst = _instructions_entry(instructions, include_text=True, offset=start, limit=cap)
        if inst is not None:
            entries.append(inst)
    readable = [e for e in entries if "sha256" in e]
    if not readable:
        error = (
            f"rule file not found: {selector}"
            if selector
            else "no host rules file found on this node"
        )
        payload: dict[str, Any] = {
            "ok": False,
            "error": error,
            "device": device,
            "rules": entries,
            "hint": missing_hint
            or (
                "This node has no readable host rule file; continue with the gateway base "
                "instructions and tool descriptions, and do not assume another node's rules "
                "apply here."
            ),
        }
        return payload
    return {"ok": True, "device": device, "rules": entries}


def read_rules(cfg: Config, file: str = "", offset: int = 0, limit: int = 0) -> dict[str, Any]:
    """`rules.read`: read this Gateway node's configured rule files fresh from disk."""
    return read_rules_for(
        cfg.resolved_rules_files(),
        device=cfg.resolved_device_name(),
        file=file,
        offset=offset,
        limit=limit,
    )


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
            "List host rule sources for this node (configured files and, for virtual "
            "remoteNodes, upstream MCP initialize instructions) with path, exists, bytes, "
            "mtime and sha256 — never content. Rules are node-scoped; pass `node` on a Hub "
            "to target a device."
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
            "Read this node's host rules (e.g. AGENTS.md) fresh for the controlled node — "
            "full text with sha256, never silently truncated. Call BEFORE acting on a node; "
            "rules differ per node (Device Gateway nodes read local rule files; virtual "
            "remoteNodes serve Hub-configured rule files plus upstream MCP instructions). "
            "Optional `file` selects one source by path/filename or `mcp:instructions`; "
            "`offset`/`limit` paginate explicitly in characters."
        ),
    )
