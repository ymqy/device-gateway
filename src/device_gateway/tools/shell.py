"""shell.exec: synchronous command execution gated by policy & PATH `rm` shim."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
from typing import Any

from mcp.types import ToolAnnotations

from ..core.config import Config
from ..guard import fs_guard
from ..guard.shell_policy import ensure_rm_shim, evaluate

MAX_OUTPUT_BYTES = 65536
MAX_TIMEOUT = 600


def _cap(data: bytes) -> tuple[str, bool]:
    if len(data) > MAX_OUTPUT_BYTES:
        return data[:MAX_OUTPUT_BYTES].decode("utf-8", "replace"), True
    return data.decode("utf-8", "replace"), False


def _child_env(cfg: Config) -> dict[str, str]:
    env = os.environ.copy()
    if cfg.policy.rewriteRmToTrash and shutil.which("trash") is not None:
        shim_dir = str(ensure_rm_shim().parent)
        env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}" if env.get("PATH") else shim_dir
    return env


def run_shell(
    cfg: Config, cmd: str, cwd: str | None = None, timeout: float = 60
) -> dict[str, Any]:
    if not isinstance(cmd, str) or not cmd.strip():
        return {"ok": False, "error": "cmd must be a non-empty string"}
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"timeout must be a number, got {timeout!r}"}
    if not 0 < timeout <= MAX_TIMEOUT:
        return {"ok": False, "error": f"timeout must be within (0, {MAX_TIMEOUT}] seconds"}

    workdir, cwd_err = fs_guard.resolve_workdir(cfg, cwd)
    if cwd_err is not None:
        return cwd_err

    decision = evaluate(cmd, cfg.policy)
    if decision.action == "deny":
        return {
            "ok": False,
            "error": "denied by policy",
            "rule": decision.rule,
            "reason": decision.reason,
            "hint": decision.hint,
        }

    proc = subprocess.Popen(  # noqa: S603
        ["bash", "-c", decision.cmd],
        cwd=workdir,
        env=_child_env(cfg),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        with contextlib.suppress(ProcessLookupError):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        out, err = proc.communicate()

    stdout, stdout_trunc = _cap(out or b"")
    stderr, stderr_trunc = _cap(err or b"")
    payload: dict[str, Any] = {
        "ok": True,
        "stdout": stdout,
        "stderr": stderr,
        "exit_code": None if timed_out else proc.returncode,
        "timed_out": timed_out,
        "stdout_truncated": stdout_trunc,
        "stderr_truncated": stderr_trunc,
    }
    if decision.note:
        payload["policy_note"] = decision.note
    if timed_out:
        payload["hint"] = f"command killed after {timeout:g}s (whole process group)"
    return payload


def register(server: Any, cfg: Config) -> None:
    server.register_tool(
        run_shell,
        cfg,
        name="shell.exec",
        title="Execute shell command",
        annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False),
        error_hint="shell.exec runs via bash; check the command and cwd, then retry.",
        description=(
            "Run a policy-gated bash command synchronously (default timeout 60s; destructive "
            "commands denied; `rm` routed via PATH shim to macOS `trash`). Returns {ok, stdout, "
            "stderr, exit_code, timed_out, stdout_truncated, stderr_truncated, policy_note?}."
        ),
    )
