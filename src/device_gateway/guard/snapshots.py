"""Reversible time-machine snapshots (SHA-256 blobs + Trash restore + unified Diff + Git refs)."""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from ..core import config as paths
from ..core.db import GatewayDB
from ..core.utils import atomic_write
from . import paths as fs_guard

_PRUNE_INTERVAL = 3600.0
_MAX_DIFF_BYTES = 512 * 1024


def _move_to_trash(target: Path) -> str | None:
    """Safely move `target` to macOS Trash without permanently unlinking."""
    if not target.exists() and not target.is_symlink():
        return None
    shim_dir = str(paths.rm_shim_path().parent)
    search_path = os.pathsep.join(
        p for p in os.environ.get("PATH", "").split(os.pathsep) if p and p != shim_dir
    )
    if trash_bin := shutil.which("trash", path=search_path):
        res = subprocess.run([trash_bin, str(target)], capture_output=True, check=False)  # noqa: S603
        if res.returncode == 0:
            return str(Path.home() / ".Trash" / target.name)
    trash_dir = Path.home() / ".Trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    dest = trash_dir / target.name
    if dest.exists() or dest.is_symlink():
        dest = trash_dir / f"{target.stem}.{int(time.time())}{target.suffix}"
    shutil.move(str(target), str(dest))
    return str(dest)


def _read_diffable_bytes(file_path: Path | None) -> tuple[str | None, bool]:
    """Return `(utf8_text, is_binary)`; `(None, False)` when file does not exist."""
    if file_path is None or not file_path.is_file():
        return None, False
    try:
        with file_path.open("rb") as fh:
            raw = fh.read(_MAX_DIFF_BYTES + 1)
    except OSError:
        return None, False
    if b"\x00" in raw[:8192]:
        return None, True
    try:
        return raw[:_MAX_DIFF_BYTES].decode("utf-8"), False
    except UnicodeDecodeError:
        return raw[:_MAX_DIFF_BYTES].decode("utf-8", "replace"), False


class SnapshotStore:
    """Content-addressed pre-mutation file snapshot store backed by GatewayDB."""

    def __init__(self, db: GatewayDB, *, retention_days: int = 30):
        self._db = db
        self._retention_days = max(1, int(retention_days))
        self._last_prune = 0.0

    def _maybe_prune(self, now: float) -> None:
        if now - self._last_prune < _PRUNE_INTERVAL:
            return
        self._last_prune = now
        cutoff = now - self._retention_days * 86400.0
        keep = self._db.prune_snapshots(cutoff)
        blobs_dir = paths.snapshot_blobs_dir()
        if blobs_dir.is_dir():
            with contextlib.suppress(OSError):
                for entry in blobs_dir.iterdir():
                    if entry.is_file() and entry.name not in keep:
                        entry.unlink(missing_ok=True)
        vault_dir = paths.snapshot_trash_dir()
        if vault_dir.is_dir():
            with contextlib.suppress(OSError):
                for entry in vault_dir.iterdir():
                    st = entry.lstat()
                    if st.st_mtime < cutoff:
                        if entry.is_dir() and not entry.is_symlink():
                            shutil.rmtree(entry, ignore_errors=True)
                        else:
                            entry.unlink(missing_ok=True)

    def capture_before_write(
        self, target: Path, *, op: str, job_id: str | None = None
    ) -> str:
        """Persist pre-write file state to `snapshots/blobs` + SQLite; returns `snapshot_id`."""
        now = time.time()
        sid = f"snap_{secrets.token_hex(6)}"
        existed = int(target.is_file())
        blob_sha: str | None = None
        file_mode: int | None = None
        size_bytes = 0
        if existed:
            data = target.read_bytes()
            size_bytes = len(data)
            file_mode = target.stat().st_mode & 0o777
            blob_sha = hashlib.sha256(data).hexdigest()
            blob_path = paths.snapshot_blobs_dir() / blob_sha
            if not blob_path.exists():
                atomic_write(blob_path, data, mode=0o600)
        self._db.insert_snapshot(
            {
                "id": sid,
                "op": op,
                "path": str(target),
                "existed": existed,
                "blob_sha256": blob_sha,
                "file_mode": file_mode,
                "size_bytes": size_bytes,
                "job_id": job_id,
                "created_at": now,
            }
        )
        self._maybe_prune(now)
        return sid

    def record_trash_move(
        self, original: Path, trash_candidate: Path | None, *, job_id: str | None = None
    ) -> str:
        now = time.time()
        sid = f"snap_{secrets.token_hex(6)}"
        self._db.insert_snapshot(
            {
                "id": sid,
                "op": "rm_trash",
                "path": str(original),
                "existed": 1,
                "trash_path": str(trash_candidate) if trash_candidate is not None else None,
                "job_id": job_id,
                "created_at": now,
            }
        )
        self._maybe_prune(now)
        return sid

    def _resolve_snapshot(self, *, snapshot_id: str = "", path: str = "") -> dict[str, Any] | None:
        if snapshot_id.strip():
            return self._db.get_snapshot(snapshot_id.strip())
        if path.strip():
            raw = os.path.expanduser(path.strip())
            resolved = str(Path(os.path.realpath(raw)))
            return self._db.latest_snapshot_for_path(resolved) or self._db.latest_snapshot_for_path(
                str(Path(os.path.abspath(raw)))
            )
        return None

    def diff(
        self,
        *,
        snapshot_id: str = "",
        path: str = "",
        context_lines: int = 3,
        max_chars: int = 32768,
    ) -> dict[str, Any]:
        """Generate a unified diff between the recorded snapshot state and current disk state."""
        if not snapshot_id.strip() and not path.strip():
            return {"ok": False, "error": "provide snapshot_id or path"}
        snap = self._resolve_snapshot(snapshot_id=snapshot_id, path=path)
        if snap is None:
            key = snapshot_id.strip() or path.strip()
            return {"ok": False, "error": f"snapshot not found: {key}"}

        target = Path(str(snap["path"]))
        if reason := fs_guard.is_protected_path(Path(os.path.realpath(target))):
            return {"ok": False, "error": f"refusing diff inside protected path ({reason})"}

        before_file: Path | None = None
        if snap["op"] == "rm_trash":
            cand_raw = snap.get("trash_path")
            before_file = (
                Path(str(cand_raw)) if cand_raw else (Path.home() / ".Trash" / target.name)
            )
        elif snap.get("existed") and snap.get("blob_sha256"):
            before_file = paths.snapshot_blobs_dir() / str(snap["blob_sha256"])

        before_text, before_bin = _read_diffable_bytes(before_file)
        after_text, after_bin = _read_diffable_bytes(target if target.is_file() else None)
        if before_bin or after_bin:
            return {
                "ok": True,
                "snapshot_id": snap["id"],
                "op": snap["op"],
                "path": str(target),
                "restored": snap.get("restored_at") is not None,
                "binary": True,
                "has_changes": True,
                "diff": f"Binary files {target} (snapshot {snap['id']}) and current differ",
                "truncated": False,
            }

        b_lines = (before_text or "").splitlines(keepends=True)
        a_lines = (after_text or "").splitlines(keepends=True)
        from_lbl = f"a/{target.name} ({snap['id']})" if before_text is not None else "/dev/null"
        to_lbl = f"b/{target.name} (current)" if after_text is not None else "/dev/null"
        diff_text = "".join(
            difflib.unified_diff(
                b_lines,
                a_lines,
                fromfile=from_lbl,
                tofile=to_lbl,
                n=max(0, min(int(context_lines), 20)),
            )
        )
        truncated = len(diff_text) > max_chars
        if truncated:
            diff_text = diff_text[:max_chars] + "\n... (diff truncated)\n"
        return {
            "ok": True,
            "snapshot_id": snap["id"],
            "op": snap["op"],
            "path": str(target),
            "restored": snap.get("restored_at") is not None,
            "binary": False,
            "has_changes": bool(diff_text),
            "diff": diff_text,
            "truncated": truncated,
        }

    def restore(self, *, snapshot_id: str = "", path: str = "") -> dict[str, Any]:
        if not snapshot_id.strip() and not path.strip():
            return {"ok": False, "error": "provide snapshot_id or path"}
        snap = self._resolve_snapshot(snapshot_id=snapshot_id, path=path)
        if snap is None:
            if snapshot_id.strip():
                return {"ok": False, "error": f"snapshot not found: {snapshot_id}"}
            return {"ok": False, "error": f"no pending snapshot for path: {path}"}

        if snap.get("restored_at") is not None:
            return {"ok": False, "error": f"snapshot {snap['id']} was already restored"}

        target = Path(str(snap["path"]))
        if reason := fs_guard.is_protected_path(Path(os.path.realpath(target))):
            return {"ok": False, "error": f"refusing restore into protected path ({reason})"}

        if snap["op"] == "rm_trash":
            if target.exists() or target.is_symlink():
                return {"ok": False, "error": f"target already exists: {target}"}
            cand_raw = snap.get("trash_path")
            cand = Path(str(cand_raw)) if cand_raw else (Path.home() / ".Trash" / target.name)
            if not cand.exists() and not cand.is_symlink():
                return {"ok": False, "error": f"trashed item not found: {cand}"}
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(cand), str(target))
            self._db.mark_snapshot_restored(str(snap["id"]))
            return {
                "ok": True,
                "action": "restored_from_trash",
                "snapshot_id": snap["id"],
                "path": str(target),
            }

        if not snap.get("existed"):
            trash_dest = _move_to_trash(target)
            self._db.mark_snapshot_restored(str(snap["id"]))
            return {
                "ok": True,
                "action": "moved_new_file_to_trash",
                "snapshot_id": snap["id"],
                "path": str(target),
                **({"trash_path": trash_dest} if trash_dest else {}),
            }

        sha = str(snap.get("blob_sha256") or "")
        blob = paths.snapshot_blobs_dir() / sha
        if not sha or not blob.is_file():
            return {"ok": False, "error": f"snapshot blob missing for {snap['id']}"}
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = snap.get("file_mode")
        atomic_write(target, blob.read_bytes(), mode=int(mode) if mode is not None else None)
        self._db.mark_snapshot_restored(str(snap["id"]))
        return {
            "ok": True,
            "action": "restored_content",
            "snapshot_id": snap["id"],
            "path": str(target),
            "bytes": snap.get("size_bytes"),
        }


def capture_git_checkpoint(workdir: str | None, job_id: str) -> str | None:
    """Pin an invisible `refs/dg-snapshots/<job_id>` safety ref before a write job runs."""
    if not workdir or not Path(workdir).is_dir():
        return None
    check = subprocess.run(  # noqa: S603
        ["git", "-C", workdir, "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if check.returncode != 0 or check.stdout.strip() != "true":
        return None
    st = subprocess.run(  # noqa: S603
        ["git", "-C", workdir, "stash", "create"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    commit = st.stdout.strip() if st.returncode == 0 else ""
    if not commit:
        head = subprocess.run(  # noqa: S603
            ["git", "-C", workdir, "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if head.returncode != 0:
            return None
        commit = head.stdout.strip()
    if not commit:
        return None
    ref = f"refs/dg-snapshots/{job_id}"
    upd = subprocess.run(  # noqa: S603
        ["git", "-C", workdir, "update-ref", ref, commit],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    return ref if upd.returncode == 0 else None
