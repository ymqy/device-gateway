"""fs.read / fs.write / fs.list / fs.search: file tools restricted to allowed roots (M1).

Every path is expanded (`~`), resolved with realpath (symlinks in existing
ancestors are followed, so `root/esc -> /etc` cannot escape) and must sit inside
one of `roots` (default: the home directory). Violations return a structured
denial, never an exception (conventions 2 + 3).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from ..config import Config

MAX_READ_BYTES = 262144  # default fs.read cap (256 KB)
MAX_LIST_ENTRIES = 2000
SEARCH_TIMEOUT = 30  # seconds
_RG_CANDIDATES = ("/opt/homebrew/bin/rg", "/usr/local/bin/rg")

_READ_DESC = (
    "Read a UTF-8 text file inside the allowed roots (config `roots`; default: the "
    "home directory). Returns {ok, path, content, size_bytes, truncated}: files "
    f"larger than max_bytes (default {MAX_READ_BYTES}) are truncated with "
    "truncated=true. Paths outside the roots, missing paths and directories return "
    "{ok: false, error, hint}. Relative paths resolve against the home directory."
)
_WRITE_DESC = (
    "Write a UTF-8 text file inside the allowed roots, creating parent directories "
    "as needed; append=true adds to the file instead of overwriting (overwrite is "
    "why this tool is marked destructive). Returns {ok, path, bytes_written, "
    "appended}. Paths outside the roots return {ok: false, error, hint}."
)
_LIST_DESC = (
    "List a directory inside the allowed roots. Returns {ok, path, entries: "
    "[{name, type: file|dir|other, size_bytes, mtime}], truncated} sorted by name; "
    "type is classified without following symlinks. Up to limit entries (default "
    f"{MAX_LIST_ENTRIES}). Outside-root or non-directory paths return "
    "{ok: false, error, hint}."
)
_SEARCH_DESC = (
    "Search file contents (ripgrep regex syntax, grep -r fallback) under a "
    "directory inside the allowed roots. Returns {ok, query, path, matches: "
    "[{file, line, text}], count, truncated} with at most limit matches (default "
    "200). Hidden files are skipped (ripgrep default). Empty result is ok=true "
    "with matches=[]. Outside-root directories return {ok: false, error, hint}."
)


def _roots(cfg: Config) -> list[Path]:
    raw = cfg.roots or ["~"]
    return [Path(os.path.realpath(os.path.expanduser(r))) for r in raw]


def _err(error: str, hint: str = "", **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "error": error}
    if hint:
        payload["hint"] = hint
    payload.update(extra)
    return payload


def _outside_error(cfg: Config, path: str) -> dict[str, Any]:
    return _err(
        "path outside allowed roots",
        f"allowed roots: {[str(r) for r in _roots(cfg)]} (config `roots`)",
        path=path,
    )


def _resolve_in_roots(cfg: Config, path: str) -> tuple[Path | None, dict[str, Any] | None]:
    """(realpath, None) when inside roots, else (None, structured denial)."""
    if not isinstance(path, str) or not path.strip():
        return None, {"ok": False, "error": "path must be a non-empty string"}
    p = Path(os.path.expanduser(path))
    if not p.is_absolute():
        p = Path.home() / p
    resolved = Path(os.path.realpath(str(p)))  # resolves symlinks in existing ancestors
    for root in _roots(cfg):
        if resolved == root or resolved.is_relative_to(root):
            return resolved, None
    return None, _outside_error(cfg, path)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def fs_read(cfg: Config, path: str, max_bytes: int = MAX_READ_BYTES) -> dict[str, Any]:
    resolved, err = _resolve_in_roots(cfg, path)
    if resolved is None:
        return err or _outside_error(cfg, path)
    if not resolved.exists():
        return _err(f"path does not exist: {resolved}", "check the path or create it with fs.write")
    if resolved.is_dir():
        return _err(f"path is a directory: {resolved}", "use fs.list")
    max_bytes = max(1, min(int(max_bytes), 4 * MAX_READ_BYTES))
    data = resolved.read_bytes()
    truncated = len(data) > max_bytes
    return {
        "ok": True,
        "path": str(resolved),
        "content": data[:max_bytes].decode("utf-8", "replace"),
        "size_bytes": len(data),
        "truncated": truncated,
    }


def fs_write(cfg: Config, path: str, content: str, append: bool = False) -> dict[str, Any]:
    resolved, err = _resolve_in_roots(cfg, path)
    if resolved is None:
        return err or _outside_error(cfg, path)
    if resolved.is_dir():
        return _err(f"path is a directory: {resolved}", "give a file path")
    resolved.parent.mkdir(parents=True, exist_ok=True)  # auto-create parents (M1-4)
    data = content.encode("utf-8")
    with resolved.open("ab" if append else "wb") as fh:
        fh.write(data)
    return {"ok": True, "path": str(resolved), "bytes_written": len(data), "appended": bool(append)}


def fs_list(cfg: Config, path: str, limit: int = MAX_LIST_ENTRIES) -> dict[str, Any]:
    resolved, err = _resolve_in_roots(cfg, path)
    if resolved is None:
        return err or _outside_error(cfg, path)
    if not resolved.exists():
        return _err(f"path does not exist: {resolved}", "check the path")
    if not resolved.is_dir():
        return _err(f"path is not a directory: {resolved}", "use fs.read")
    limit = max(1, min(int(limit), MAX_LIST_ENTRIES))
    entries: list[dict[str, Any]] = []
    with os.scandir(resolved) as it:
        for entry in sorted(it, key=lambda e: e.name):
            st = entry.stat(follow_symlinks=False)
            kind = (
                "dir" if entry.is_dir(follow_symlinks=False)
                else "file" if entry.is_file(follow_symlinks=False)
                else "other"
            )
            entries.append(
                {
                    "name": entry.name,
                    "type": kind,
                    "size_bytes": st.st_size if kind == "file" else None,
                    "mtime": _iso(st.st_mtime),
                }
            )
    truncated = len(entries) > limit
    return {"ok": True, "path": str(resolved), "entries": entries[:limit], "truncated": truncated}


def _rg_binary() -> str | None:
    """Prefer rg on PATH, then the known Homebrew locations; None -> grep fallback."""
    found = shutil.which("rg")
    if found:
        return found
    return next((p for p in _RG_CANDIDATES if os.path.isfile(p)), None)


def fs_search(cfg: Config, query: str, path: str = "", limit: int = 200) -> dict[str, Any]:
    if not isinstance(query, str) or not query:
        return {"ok": False, "error": "query must be a non-empty string"}
    directory = path or str(_roots(cfg)[0])  # default: first allowed root
    resolved, err = _resolve_in_roots(cfg, directory)
    if resolved is None:
        return err or _outside_error(cfg, directory)
    if not resolved.is_dir():
        return _err(f"search path is not a directory: {resolved}", "give a directory")
    limit = max(1, min(int(limit), 1000))

    rg = _rg_binary()
    if rg is not None:
        argv = [rg, "--line-number", "--no-heading", "--color", "never", "--", query, str(resolved)]
    else:  # grep -r fallback (M1-4): fixed-string-free, BRE semantics
        argv = ["grep", "-rn", "-I", "--", query, str(resolved)]
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, query is the payload
            argv, capture_output=True, timeout=SEARCH_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        return _err(f"search timed out after {SEARCH_TIMEOUT}s", "narrow the path or query")
    if proc.returncode not in (0, 1):  # 0 = matches, 1 = none, >1 = real error
        detail = proc.stderr.decode("utf-8", "replace").strip()[:400]
        return _err(f"search failed (exit {proc.returncode}): {detail}", "check regex syntax")

    lines = proc.stdout.decode("utf-8", "replace").splitlines()
    matches = []
    for line in lines[:limit]:
        parts = line.split(":", 2)
        if len(parts) == 3 and parts[1].isdigit():
            matches.append({"file": parts[0], "line": int(parts[1]), "text": parts[2]})
        else:
            matches.append({"file": "", "line": 0, "text": line})
    return {
        "ok": True,
        "query": query,
        "path": str(resolved),
        "matches": matches,
        "count": len(matches),
        "truncated": len(lines) > limit,
    }


def register(server: MCPServer, cfg: Config) -> None:
    def _wrap(fn, **kwargs) -> str:
        try:
            payload = fn(cfg, **kwargs)
        except Exception as exc:  # structured error, never a bare exception (convention 2)
            payload = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "hint": "check the path (must be inside the allowed roots) and retry.",
            }
        return json.dumps(payload, ensure_ascii=False)

    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @server.tool(name="fs.read", title="Read file", description=_READ_DESC, annotations=read_only)
    def fs_read_tool(path: str, max_bytes: int = MAX_READ_BYTES) -> str:
        return _wrap(fs_read, path=path, max_bytes=max_bytes)

    @server.tool(
        name="fs.write",
        title="Write file",
        description=_WRITE_DESC,
        annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False),
    )
    def fs_write_tool(path: str, content: str, append: bool = False) -> str:
        return _wrap(fs_write, path=path, content=content, append=append)

    @server.tool(
        name="fs.list", title="List directory", description=_LIST_DESC, annotations=read_only
    )
    def fs_list_tool(path: str, limit: int = MAX_LIST_ENTRIES) -> str:
        return _wrap(fs_list, path=path, limit=limit)

    @server.tool(
        name="fs.search",
        title="Search file contents",
        description=_SEARCH_DESC,
        annotations=read_only,
    )
    def fs_search_tool(query: str, path: str = "", limit: int = 200) -> str:
        return _wrap(fs_search, query=query, path=path, limit=limit)
