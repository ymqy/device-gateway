"""fs.read (+Apple Vision OCR) / fs.write / fs.edit / fs.undo / fs.list / fs.search."""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

from ..core import config as paths
from ..core.config import Config
from ..core.utils import atomic_write
from ..guard import paths as fs_guard
from ..guard.snapshots import SnapshotStore

MAX_READ_BYTES = 262144
MAX_BATCH_FILES = 20
MAX_LIST_ENTRIES = 2000
MAX_TREE_DEPTH = 4
SEARCH_TIMEOUT = 30
_RG_CANDIDATES = ("/opt/homebrew/bin/rg", "/usr/local/bin/rg")
_SKIP_TREE_DIRS = fs_guard.CACHE_DIR_NAMES | {".git"}

_VISION_OCR_SWIFT = """\
import Darwin
import Dispatch
import Foundation
import ImageIO
import Vision

let args = CommandLine.arguments
guard args.count >= 2 else {
    FileHandle.standardError.write("usage: dg-ocr <image>\\n".data(using: .utf8)!)
    Darwin.exit(2)
}
let url = URL(fileURLWithPath: args[1]) as CFURL
guard let src = CGImageSourceCreateWithURL(url, nil),
      let cg = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
    FileHandle.standardError.write("cannot load image: \\(args[1])\\n".data(using: .utf8)!)
    Darwin.exit(1)
}

func runOCR(level: VNRequestTextRecognitionLevel) -> [String]? {
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = level
    if level == .accurate {
        req.automaticallyDetectsLanguage = true
        req.usesLanguageCorrection = true
    }
    do {
        try VNImageRequestHandler(cgImage: cg, options: [:]).perform([req])
    } catch {
        return nil
    }
    return (req.results ?? []).compactMap { $0.topCandidates(1).first?.string }
}

let sem = DispatchSemaphore(value: 0)
nonisolated(unsafe) var lines: [String]? = nil
DispatchQueue.global(qos: .userInitiated).async {
    lines = runOCR(level: .accurate)
    sem.signal()
}
let result: [String]
if sem.wait(timeout: .now() + .seconds(3)) == .success, let acc = lines {
    result = acc
} else {
    result = runOCR(level: .fast) ?? []
}
for line in result {
    print(line)
}
Darwin.exit(0)
"""
_OCR_LOCK = threading.Lock()


def _err(error: str, hint: str = "") -> dict[str, Any]:
    return {"ok": False, "error": error, **({"hint": hint} if hint else {})}


def _rg_binary() -> str | None:
    return shutil.which("rg") or next((p for p in _RG_CANDIDATES if os.path.isfile(p)), None)


def _ensure_ocr_helper() -> tuple[Path | None, str | None]:
    """Compile the embedded 27-line Apple Vision OCR helper into `<DG_HOME>/libexec/dg-ocr`."""
    if sys.platform != "darwin":
        return None, "Apple Vision OCR is only supported on macOS"
    exe = paths.ocr_bin_path()
    stamp_file = exe.with_suffix(".sha256")
    expected = hashlib.sha256(_VISION_OCR_SWIFT.encode("utf-8")).hexdigest()
    with _OCR_LOCK:
        if (
            exe.is_file()
            and os.access(exe, os.X_OK)
            and stamp_file.is_file()
            and stamp_file.read_text(encoding="utf-8").strip() == expected
        ):
            return exe, None
        swiftc = shutil.which("swiftc") or (
            "/usr/bin/swiftc" if os.path.isfile("/usr/bin/swiftc") else None
        )
        if swiftc is None:
            return None, "swiftc not found (install Xcode Command Line Tools)"
        exe.parent.mkdir(parents=True, exist_ok=True)
        src_tmp = exe.with_suffix(".swift")
        atomic_write(src_tmp, _VISION_OCR_SWIFT)
        try:
            res = subprocess.run(  # noqa: S603
                [swiftc, "-O", str(src_tmp), "-o", str(exe)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        finally:
            src_tmp.unlink(missing_ok=True)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()[:300]
            return None, f"failed to compile dg-ocr: {detail}"
        exe.chmod(0o755)
        atomic_write(stamp_file, expected + "\n")
        return exe, None


def _run_image_ocr(resolved: Path, cap: int) -> dict[str, Any]:
    exe, err = _ensure_ocr_helper()
    if exe is None:
        return _err(err or "OCR unavailable")
    try:
        res = subprocess.run(  # noqa: S603
            [str(exe), str(resolved)],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _err("Vision OCR timed out after 30s")
    except OSError as exc:
        return _err(f"Vision OCR failed: {exc}")
    if res.returncode != 0:
        detail = res.stderr.decode("utf-8", "replace").strip() or f"exit {res.returncode}"
        return _err(f"Vision OCR failed: {detail}", "pass a valid PNG/JPEG/TIFF/WebP image path")
    raw = res.stdout
    truncated = len(raw) > cap
    text = raw[:cap].decode("utf-8", "replace")
    return {
        "ok": True,
        "path": str(resolved),
        "ocr": True,
        "content": text,
        "line_count": len(text.splitlines()),
        "size_bytes": resolved.stat().st_size,
        "truncated": truncated,
    }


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


def _read_lines_slice(
    resolved: Path, size: int, cap: int, start_line: int | None, end_line: int | None
) -> dict[str, Any]:
    try:
        s_line = 1 if start_line is None else int(start_line)
    except (TypeError, ValueError):
        return _err(f"start_line must be an integer, got {start_line!r}")
    if s_line < 1:
        return _err(f"start_line must be >= 1, got {s_line}")

    e_line: int | None = None
    if end_line is not None:
        try:
            e_line = int(end_line)
        except (TypeError, ValueError):
            return _err(f"end_line must be an integer, got {end_line!r}")
        if e_line < s_line:
            return _err(f"end_line ({e_line}) must be >= start_line ({s_line})")

    buf = bytearray()
    total_lines = 0
    actual_end = s_line - 1
    truncated = False
    with resolved.open("rb") as fh:
        for total_lines, raw_line in enumerate(fh, start=1):
            if total_lines < s_line or (e_line is not None and total_lines > e_line):
                continue
            if truncated:
                continue
            rem = cap - len(buf)
            if len(raw_line) > rem:
                buf.extend(raw_line[:rem])
                actual_end = total_lines
                truncated = True
            else:
                buf.extend(raw_line)
                actual_end = total_lines

    if actual_end < s_line:
        actual_end = min(total_lines, e_line) if e_line is not None else total_lines
    return {
        "ok": True,
        "path": str(resolved),
        "start_line": s_line,
        "end_line": actual_end,
        "total_lines": total_lines,
        "content": bytes(buf).decode("utf-8", "replace"),
        "size_bytes": size,
        "truncated": truncated,
    }


def _read_single(
    cfg: Config,
    path: str,
    *,
    cap: int,
    offset: int,
    start_line: int | None,
    end_line: int | None,
    ocr: bool = False,
) -> dict[str, Any]:
    resolved, err = _resolve_existing_file(cfg, path, write=False)
    if resolved is None:
        return err or _err("path denied")
    if ocr:
        return _run_image_ocr(resolved, cap)
    try:
        off = int(offset)
    except (TypeError, ValueError):
        return _err(f"offset must be an integer, got {offset!r}")

    size = resolved.stat().st_size
    if start_line is not None or end_line is not None:
        if off != 0:
            return _err("cannot combine non-zero `offset` with `start_line`/`end_line`")
        return _read_lines_slice(resolved, size, cap, start_line, end_line)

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


def fs_read(
    cfg: Config,
    path: str = "",
    max_bytes: int = MAX_READ_BYTES,
    offset: int = 0,
    start_line: int | None = None,
    end_line: int | None = None,
    paths: list[str] | None = None,
    ocr: bool = False,
) -> dict[str, Any]:
    try:
        cap = max(1, min(int(max_bytes), 4 * MAX_READ_BYTES))
    except (TypeError, ValueError):
        return _err(f"max_bytes must be an integer, got {max_bytes!r}")

    if paths is not None:
        if isinstance(path, str) and path.strip():
            return _err("pass either `path` or `paths`, not both")
        if not isinstance(paths, list) or not paths:
            return _err("paths must be a non-empty list of file paths")
        if len(paths) > MAX_BATCH_FILES:
            return _err(f"paths exceeds max batch size ({MAX_BATCH_FILES})")
        files: list[dict[str, Any]] = []
        remaining = cap
        any_truncated = False
        for item in paths:
            raw_p = str(item) if item is not None else ""
            if remaining <= 0:
                files.append({"path": raw_p, "ok": False, "error": "batch max_bytes exhausted"})
                any_truncated = True
                continue
            res = _read_single(
                cfg,
                raw_p,
                cap=remaining,
                offset=offset,
                start_line=start_line,
                end_line=end_line,
                ocr=ocr,
            )
            if res.get("ok"):
                remaining -= len(str(res.get("content", "")).encode("utf-8"))
                if res.get("truncated"):
                    any_truncated = True
                files.append(res)
            else:
                files.append({"path": raw_p, **res})
        return {
            "ok": True,
            "files": files,
            "count": len(files),
            "truncated": any_truncated,
        }

    return _read_single(
        cfg, path, cap=cap, offset=offset, start_line=start_line, end_line=end_line, ocr=ocr
    )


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


def _dedent_spaces(lines: list[str]) -> tuple[list[str], int] | None:
    trimmed = [ln.rstrip(" \t\r\n") for ln in lines]
    non_empty = [ln for ln in trimmed if ln.strip()]
    if not non_empty:
        return None
    for ln in non_empty:
        lead_len = len(ln) - len(ln.lstrip(" \t"))
        if "\t" in ln[:lead_len]:
            return None
    base = min(len(ln) - len(ln.lstrip(" ")) for ln in non_empty)
    return [ln[base:] if ln.strip() else "" for ln in trimmed], base


def _fuzzy_reindent_match(text: str, old_text: str, new_text: str) -> tuple[str | None, int]:
    """Locate unique indentation/trailing-space-normalized block and realign `new_text`."""
    old_parsed = _dedent_spaces(old_text.splitlines())
    if old_parsed is None:
        return None, 0
    old_norm, old_base = old_parsed
    src_lines = text.splitlines(keepends=True)
    n = len(old_norm)
    if n == 0 or n > len(src_lines):
        return None, 0

    hits: list[tuple[int, int]] = []
    for i in range(len(src_lines) - n + 1):
        win_parsed = _dedent_spaces(src_lines[i : i + n])
        if win_parsed is not None and win_parsed[0] == old_norm:
            hits.append((i, win_parsed[1]))

    if len(hits) != 1:
        return None, len(hits)

    idx, win_base = hits[0]
    delta = win_base - old_base
    nl = "\r\n" if src_lines[idx].endswith("\r\n") else "\n"
    end_has_nl = src_lines[idx + n - 1].endswith(("\n", "\r"))
    new_lines = new_text.splitlines()
    reindented: list[str] = []
    for k, raw_ln in enumerate(new_lines):
        r = raw_ln.rstrip(" \t\r\n")
        line_nl = nl if (k < len(new_lines) - 1 or end_has_nl) else ""
        if not r.strip():
            reindented.append(line_nl)
        elif delta >= 0:
            reindented.append((" " * delta) + r + line_nl)
        else:
            lead = len(r) - len(r.lstrip(" "))
            reindented.append(r[min(-delta, lead) :] + line_nl)

    updated = "".join(src_lines[:idx]) + "".join(reindented) + "".join(src_lines[idx + n :])
    return updated, 1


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
        text = resolved.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return _err(f"file is not valid UTF-8: {resolved}")

    count = text.count(old_text)
    if count > 1 and not replace_all:
        return {
            "ok": False,
            "error": (
                f"old_text matched {count} times; provide more context or set replace_all=true"
            ),
            "matches": count,
            "hint": "include surrounding lines so old_text matches uniquely",
        }

    match_mode: str | None = None
    if count >= 1:
        updated = (
            text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
        )
        replacements = count if replace_all else 1
    elif not replace_all:
        fuzzy_updated, fuzzy_hits = _fuzzy_reindent_match(text, old_text, new_text)
        if fuzzy_hits > 1:
            return {
                "ok": False,
                "error": (
                    f"old_text matched {fuzzy_hits} times after indentation normalization; "
                    "provide more context"
                ),
                "matches": fuzzy_hits,
                "hint": "include surrounding lines so old_text matches uniquely",
            }
        if fuzzy_updated is None:
            return _err("old_text not found in file", "read the file and pass a verbatim snippet")
        if fuzzy_updated == text:
            return _err("old_text and new_text must differ")
        updated = fuzzy_updated
        replacements = 1
        match_mode = "fuzzy_indent"
    else:
        return _err("old_text not found in file", "read the file and pass a verbatim snippet")

    sid = snapshots.capture_before_write(resolved, op="fs.edit") if snapshots is not None else None
    atomic_write(resolved, updated)
    out: dict[str, Any] = {
        "ok": True,
        "path": str(resolved),
        "replacements": replacements,
        "bytes_written": len(updated.encode("utf-8")),
    }
    if match_mode is not None:
        out["match_mode"] = match_mode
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


def _entry_record(entry: os.DirEntry[str], name: str) -> dict[str, Any]:
    st = entry.stat(follow_symlinks=False)
    kind = (
        "dir"
        if entry.is_dir(follow_symlinks=False)
        else "file"
        if entry.is_file(follow_symlinks=False)
        else "other"
    )
    return {
        "name": name,
        "type": kind,
        "size_bytes": st.st_size if kind == "file" else None,
        "mtime": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
    }


def fs_list(
    cfg: Config, path: str, limit: int = MAX_LIST_ENTRIES, depth: int = 1
) -> dict[str, Any]:
    resolved, err = fs_guard.resolve_fs_path(cfg, path, write=False)
    if resolved is None:
        return err or _err("path denied")
    if not resolved.exists():
        return _err(f"path does not exist: {resolved}", "check the path")
    if not resolved.is_dir():
        return _err(f"path is not a directory: {resolved}", "use fs.read")
    try:
        cap = max(1, min(int(limit), MAX_LIST_ENTRIES))
    except (TypeError, ValueError):
        return _err(f"limit must be an integer, got {limit!r}")
    try:
        max_depth = int(depth)
    except (TypeError, ValueError):
        return _err(f"depth must be an integer, got {depth!r}")
    if not 1 <= max_depth <= MAX_TREE_DEPTH:
        return _err(f"depth must be within [1, {MAX_TREE_DEPTH}], got {max_depth}")

    if max_depth == 1:
        with os.scandir(resolved) as it:
            all_entries = sorted(it, key=lambda item: item.name)
        truncated = len(all_entries) > cap
        entries = [_entry_record(e, e.name) for e in all_entries[:cap]]
        return {"ok": True, "path": str(resolved), "entries": entries, "truncated": truncated}

    rules = fs_guard.load_path_rules()
    entries = []
    truncated = False

    def _walk(cur_dir: Path, rel_prefix: str, cur_depth: int) -> None:
        nonlocal truncated
        try:
            with os.scandir(cur_dir) as it:
                children = sorted(it, key=lambda item: item.name)
        except OSError:
            return
        for e in children:
            if e.name == ".DS_Store" or e.name in _SKIP_TREE_DIRS:
                continue
            real_child = Path(os.path.realpath(e.path))
            if (
                not e.is_symlink()
                and fs_guard.is_protected_path(real_child, allow_read_job_logs=True) is not None
            ):
                continue
            if fs_guard.is_denied_by_rule(real_child, rules):
                continue
            if len(entries) >= cap:
                truncated = True
                return
            rel_name = f"{rel_prefix}/{e.name}" if rel_prefix else e.name
            try:
                rec = _entry_record(e, rel_name)
            except OSError:
                continue
            entries.append(rec)
            if rec["type"] == "dir" and cur_depth < max_depth:
                _walk(Path(e.path), rel_name, cur_depth + 1)
                if truncated:
                    return

    _walk(resolved, "", 1)
    return {
        "ok": True,
        "path": str(resolved),
        "depth": max_depth,
        "entries": entries,
        "truncated": truncated,
    }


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

    rules = fs_guard.load_path_rules()
    rg = _rg_binary()
    excludes = fs_guard.search_exclude_args(resolved, use_rg=rg is not None, rules=rules)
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
                    if fs_guard.is_protected_path(real, allow_read_job_logs=True) or (
                        fs_guard.is_denied_by_rule(real, rules)
                    ):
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
            f"Read UTF-8 file(s) (default max_bytes={MAX_READ_BYTES}; negative `offset` tails "
            "from EOF; `start_line`/`end_line` slices 1-indexed lines; `paths` batch-reads up to "
            f"{MAX_BATCH_FILES} files; `ocr=true` runs macOS Apple Vision OCR on image files)."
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
            "Surgically replace unique `old_text` with `new_text` (exact match first, then "
            "indentation-adaptive fallback; captures reversible pre-edit snapshot; fails if "
            "missing or ambiguous unless `replace_all=true`)."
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
            f"List directory entries inside allowed roots (up to {MAX_LIST_ENTRIES}; optional "
            f"`depth` 1..{MAX_TREE_DEPTH} walks tree skipping `.git`/cache/credential dirs)."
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
