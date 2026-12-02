"""fs.read / fs.write / fs.edit / fs.list / fs.search: file tools inside allowed roots."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

from ..core.config import Config
from ..core.markdown import atomic_write
from ..guard import fs_guard
from ..guard.snapshots import SnapshotStore

MAX_READ_BYTES = 262144
MAX_LIST_ENTRIES = 2000
SEARCH_TIMEOUT = 30
_RG_CANDIDATES = ("/opt/homebrew/bin/rg", "/usr/local/bin/rg")


def _err(error: str, hint: str = "") -> dict[str, Any]:
    return {"ok": False, "error": error, **({"hint": hint} if hint else {})}


def _rg_binary() -> str | None:
    return shutil.which("rg") or next((p for p in _RG_CANDIDATES if os.path.isfile(p)), None)


def _resolve_existing_file(
    cfg: Config, path: str, *, write: bool
) -> tuple[Path | None, dict[str, Any] | None]:
    resolved, err = fs_guard.resolve_fs_path(cfg, path, write=write)
    if resolved is None:
        return None, err or _err("path denied")
    if not resolved.exists():
        return None, _err(
            f"path does not exist: {resolved}", "check the path or create it with fs.write"
        )
    if resolved.is_dir():
        return None, _err(f"path is a directory: {resolved}", "use fs.list")
    if not resolved.is_file():
        return None, _err(f"path is not a regular file: {resolved}", "give a regular file path")
    return resolved, None


def fs_read(
    cfg: Config, path: str, max_bytes: int = MAX_READ_BYTES, offset: int = 0
) -> dict[str, Any]:
    resolved, err = _resolve_existing_file(cfg, path, write=False)
    if resolved is None:
        return err or _err("path denied")
    try:
        off = int(offset)
    except (TypeError, ValueError):
        return _err(f"offset must be an integer, got {offset!r}")
    cap = max(1, min(int(max_bytes), 4 * MAX_READ_BYTES))
    size = resolved.stat().st_size
    start = max(0, size + off) if off < 0 else off
    with resolved.open("rb") as fh:
        if start > 0:
            fh.seek(start)
        chunk = fh.read(cap + 1)
    effective_size = max(size, start + len(chunk[:cap])) if chunk else size
    return {
        "ok": True,
        "path": str(resolved),
        "offset": start,
        "content": chunk[:cap].decode("utf-8", "replace"),
        "size_bytes": effective_size,
        "truncated": len(chunk) > cap or (start + cap < effective_size),
    }


def fs_write(
    cfg: Config,
    path: str,
    content: str,
    append: bool = False,
    snapshots: SnapshotStore | None = None,
) -> dict[str, Any]:
    resolved, err = fs_guard.resolve_fs_path(cfg, path, write=True)
    if resolved is None:
        return err or _err("path denied")
    if resolved.is_dir():
        return _err(f"path is a directory: {resolved}", "give a file path")
    sid = snapshots.capture_before_write(resolved, op="fs.write") if snapshots is not None else None
    resolved.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    if append:
        with resolved.open("ab") as fh:
            fh.write(data)
    else:
        atomic_write(resolved, data)
    out: dict[str, Any] = {
        "ok": True,
        "path": str(resolved),
        "bytes_written": len(data),
        "appended": bool(append),
    }
    if sid is not None:
        out["snapshot_id"] = sid
    return out


def fs_edit(
    cfg: Config,
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
    snapshots: SnapshotStore | None = None,
) -> dict[str, Any]:
    if not isinstance(old_text, str) or not old_text:
        return _err("old_text must be a non-empty string")
    if not isinstance(new_text, str):
        return _err("new_text must be a string")
    if old_text == new_text:
        return _err("old_text and new_text must differ")
    resolved, err = _resolve_existing_file(cfg, path, write=True)
    if resolved is None:
        return err or _err("path denied")
    try:
        text = resolved.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return _err(f"file is not valid UTF-8: {resolved}")
    count = text.count(old_text)
    if count == 0:
        return _err("old_text not found in file", "read the file and pass a verbatim snippet")
    if count > 1 and not replace_all:
        return {
            "ok": False,
            "error": (
                f"old_text matched {count} times; provide more context or set replace_all=true"
            ),
            "matches": count,
            "hint": "include surrounding lines so old_text matches uniquely",
        }
    sid = snapshots.capture_before_write(resolved, op="fs.edit") if snapshots is not None else None
    updated = (
        text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
    )
    atomic_write(resolved, updated)
    out: dict[str, Any] = {
        "ok": True,
        "path": str(resolved),
        "replacements": count if replace_all else 1,
        "bytes_written": len(updated.encode("utf-8")),
    }
    if sid is not None:
        out["snapshot_id"] = sid
    return out


def fs_undo(
    _cfg: Config,
    snapshots: SnapshotStore | None = None,
    snapshot_id: str = "",
    path: str = "",
) -> dict[str, Any]:
    if snapshots is None:
        return _err("snapshot store unavailable")
    return snapshots.restore(snapshot_id=snapshot_id, path=path)


def fs_list(cfg: Config, path: str, limit: int = MAX_LIST_ENTRIES) -> dict[str, Any]:
    resolved, err = fs_guard.resolve_fs_path(cfg, path, write=False)
    if resolved is None:
        return err or _err("path denied")
    if not resolved.exists():
        return _err(f"path does not exist: {resolved}", "check the path")
    if not resolved.is_dir():
        return _err(f"path is not a directory: {resolved}", "use fs.read")
    cap = max(1, min(int(limit), MAX_LIST_ENTRIES))
    with os.scandir(resolved) as it:
        all_entries = sorted(it, key=lambda item: item.name)
    truncated = len(all_entries) > cap
    entries: list[dict[str, Any]] = []
    for e in all_entries[:cap]:
        st = e.stat(follow_symlinks=False)
        kind = (
            "dir"
            if e.is_dir(follow_symlinks=False)
            else "file"
            if e.is_file(follow_symlinks=False)
            else "other"
        )
        entries.append(
            {
                "name": e.name,
                "type": kind,
                "size_bytes": st.st_size if kind == "file" else None,
                "mtime": (
                    datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds")
                ),
            }
        )
    return {"ok": True, "path": str(resolved), "entries": entries, "truncated": truncated}


def fs_search(cfg: Config, query: str, path: str = "", limit: int = 200) -> dict[str, Any]:
    if not isinstance(query, str) or not query:
        return _err("query must be a non-empty string")
    directory = path or str(fs_guard.allowed_roots(cfg)[0])
    resolved, err = fs_guard.resolve_fs_path(cfg, directory, write=False)
    if resolved is None:
        return err or _err("path denied")
    if not resolved.is_dir():
        return _err(f"search path is not a directory: {resolved}", "give a directory")
    cap = max(1, min(int(limit), 1000))

    rg = _rg_binary()
    excludes = fs_guard.search_exclude_args(resolved, use_rg=rg is not None)
    argv = (
        [
            rg,
            "--line-number",
            "--no-heading",
            "--color",
            "never",
            *excludes,
            "--",
            query,
            str(resolved),
        ]
        if rg is not None
        else ["grep", "-rn", "-I", *excludes, "--", query, str(resolved)]
    )
    proc = subprocess.Popen(  # noqa: S603
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    timed_out = False

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)

    timer = threading.Timer(SEARCH_TIMEOUT, _on_timeout)
    timer.start()
    matches: list[dict[str, Any]] = []
    truncated = False
    stderr_bytes = b""
    try:
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                parts = line.split(":", 2)
                if len(parts) == 3 and parts[1].isdigit():
                    real = Path(os.path.realpath(parts[0]))
                    if fs_guard.is_protected_path(real, allow_read_job_logs=True):
                        continue
                    item = {"file": parts[0], "line": int(parts[1]), "text": parts[2]}
                else:
                    item = {"file": "", "line": 0, "text": line}
                if len(matches) >= cap:
                    truncated = True
                    with contextlib.suppress(ProcessLookupError, OSError):
                        os.killpg(proc.pid, signal.SIGTERM)
                    break
                matches.append(item)
            proc.stdout.close()
        if proc.stderr is not None:
            stderr_bytes = proc.stderr.read()
            proc.stderr.close()
        rc = proc.wait()
    finally:
        timer.cancel()

    if timed_out:
        return _err(f"search timed out after {SEARCH_TIMEOUT}s", "narrow the path or query")
    if not truncated and rc not in (0, 1):
        detail = stderr_bytes.decode("utf-8", "replace").strip()[:400]
        return _err(f"search failed (exit {rc}): {detail}", "check regex syntax")
    return {
        "ok": True,
        "query": query,
        "path": str(resolved),
        "matches": matches,
        "count": len(matches),
        "truncated": truncated,
    }


def _tool_fs_write(
    cfg: Config,
    snapshots: SnapshotStore | None,
    path: str,
    content: str,
    append: bool = False,
) -> dict[str, Any]:
    return fs_write(cfg, path, content, append=append, snapshots=snapshots)


def _tool_fs_edit(
    cfg: Config,
    snapshots: SnapshotStore | None,
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
) -> dict[str, Any]:
    return fs_edit(cfg, path, old_text, new_text, replace_all=replace_all, snapshots=snapshots)


def _tool_fs_undo(
    cfg: Config,
    snapshots: SnapshotStore | None,
    snapshot_id: str = "",
    path: str = "",
) -> dict[str, Any]:
    return fs_undo(cfg, snapshots=snapshots, snapshot_id=snapshot_id, path=path)


def register(server: Any, cfg: Config, *, snapshots: SnapshotStore | None = None) -> None:
    ro = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    rw = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
    undo_ann = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
    hint = "check the path (must be inside allowed roots and not protected) and retry."

    server.register_tool(
        fs_read,
        cfg,
        name="fs.read",
        title="Read file",
        annotations=ro,
        error_hint=hint,
        description=(
            f"Read a UTF-8 file (default max_bytes={MAX_READ_BYTES}; "
            "negative `offset` reads backwards from EOF like `tail`). "
            "Returns {ok, path, offset, content, size_bytes, truncated}."
        ),
    )
    server.register_tool(
        _tool_fs_write,
        cfg,
        snapshots,
        name="fs.write",
        title="Write file",
        annotations=rw,
        error_hint=hint,
        description=(
            "Write/append a UTF-8 file (auto-creates parents; captures reversible pre-write "
            "snapshot). Returns {ok, path, bytes_written, appended, snapshot_id?}."
        ),
    )
    server.register_tool(
        _tool_fs_edit,
        cfg,
        snapshots,
        name="fs.edit",
        title="Edit file block",
        annotations=rw,
        error_hint=hint,
        description=(
            "Surgically replace exact `old_text` with `new_text` (captures reversible pre-edit "
            "snapshot; fails if missing or ambiguous unless `replace_all=true`). "
            "Returns {ok, path, replacements, bytes_written, snapshot_id?}."
        ),
    )
    server.register_tool(
        _tool_fs_undo,
        cfg,
        snapshots,
        name="fs.undo",
        title="Undo file change",
        annotations=undo_ann,
        error_hint="pass a valid snapshot_id or path with an un-restored snapshot.",
        description=(
            "Restore a file or trashed item to its pre-change snapshot state "
            "(newly created files move safely to ~/.Trash). Pass `snapshot_id` or `path`."
        ),
    )
    server.register_tool(
        fs_list,
        cfg,
        name="fs.list",
        title="List directory",
        annotations=ro,
        error_hint=hint,
        description=(
            f"List directory entries inside allowed roots (up to {MAX_LIST_ENTRIES}): "
            "{ok, path, entries: [{name, type, size_bytes, mtime}], truncated}."
        ),
    )
    server.register_tool(
        fs_search,
        cfg,
        name="fs.search",
        title="Search file contents",
        annotations=ro,
        error_hint=hint,
        description=(
            "Regex search (ripgrep/grep) inside allowed roots (skips hidden & credential dirs). "
            "Returns {ok, query, path, matches: [{file, line, text}], count, truncated}."
        ),
    )
