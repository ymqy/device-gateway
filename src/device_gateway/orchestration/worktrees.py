"""Git worktree creation and cleanup for isolated parallel writing agents."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from ..core import paths


def _git(*args: str, cwd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", "-C", cwd, *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def create_job_worktree(workdir: str, job_id: str) -> tuple[str, str, str, str | None]:
    """Create `<DG_HOME>/worktrees/<job_id>` on branch `dg/<job_id>` from `HEAD`.

    Returns `(effective_cwd, worktree_root, branch, error)`.
    """
    top = _git("rev-parse", "--show-toplevel", cwd=workdir)
    if top.returncode != 0:
        return "", "", "", f"worktree=true requires a git repository (cwd={workdir})"
    repo_root = os.path.realpath(top.stdout.strip())
    if _git("rev-parse", "--verify", "HEAD", cwd=repo_root).returncode != 0:
        return (
            "",
            "",
            "",
            "git repository has no HEAD commit yet; commit before using worktree=true",
        )

    wt_root = paths.worktrees_dir() / job_id
    wt_root.parent.mkdir(parents=True, exist_ok=True)
    branch = f"dg/{job_id}"
    res = _git("worktree", "add", "-b", branch, str(wt_root), "HEAD", cwd=repo_root)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        return "", "", "", f"git worktree add failed: {detail}"

    rel = Path(os.path.realpath(workdir)).relative_to(Path(repo_root))
    wt_real = Path(os.path.realpath(wt_root))
    eff_cwd = str(wt_real / rel) if str(rel) != "." else str(wt_real)
    return eff_cwd, str(wt_real), branch, None


def cleanup_worktree_if_clean(wt_path: str | None) -> bool:
    """Remove a managed worktree only when its working tree has no uncommitted changes."""
    if not wt_path or not os.path.isdir(wt_path):
        return False
    status = _git("status", "--porcelain", cwd=wt_path)
    if status.returncode != 0 or status.stdout.strip():
        return False
    common = _git("rev-parse", "--git-common-dir", cwd=wt_path)
    if common.returncode != 0:
        return False
    repo_dir = str(Path(common.stdout.strip()).resolve().parent)
    rm = _git("worktree", "remove", wt_path, cwd=repo_dir)
    return rm.returncode == 0
