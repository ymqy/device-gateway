"""shell.exec: synchronous command execution gated by the policy engine (M1)."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from ..config import Config
from ..policy import evaluate

MAX_OUTPUT_BYTES = 65536  # per stream; beyond this the output is truncated
MAX_TIMEOUT = 600  # seconds; guards against forgotten long-running calls

_DESCRIPTION = (
    "Execute a shell command on this Mac synchronously with bash (pipes, &&, ; and "
    "redirects supported). Commands run as the logged-in user without a sandbox; a "
    "policy engine first rejects destructive commands (sudo, dd, mkfs, diskutil, "
    "shutdown, reboot, killall, launchctl, git clean -f, brew uninstall, recursive "
    "chmod/chown on root, rm on root paths) and rewrites `rm` to `trash` (macOS "
    "Trash). Returns a JSON object on success: {ok: true, stdout, stderr, exit_code, "
    "timed_out, stdout_truncated, stderr_truncated, policy_note?} - stdout/stderr are "
    "each truncated at 64 KB, and a timeout kills the whole process group "
    "(exit_code is null then). Policy rejection returns {ok: false, error: "
    "'denied by policy', rule, reason, hint} and the command is NOT executed. Set "
    "destructive operations' expectations accordingly; default timeout is 60 s."
)


def _cap(data: bytes) -> tuple[str, bool]:
    if len(data) > MAX_OUTPUT_BYTES:
        return data[:MAX_OUTPUT_BYTES].decode("utf-8", "replace"), True
    return data.decode("utf-8", "replace"), False


def run_shell(
    cfg: Config,
    cmd: str,
    cwd: str | None = None,
    timeout: float = 60,
) -> dict[str, Any]:
    """Policy-check then run one command. Never raises: errors come back structured."""
    if not isinstance(cmd, str) or not cmd.strip():
        return {"ok": False, "error": "cmd must be a non-empty string"}
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"timeout must be a number, got {timeout!r}"}
    if not 0 < timeout <= MAX_TIMEOUT:
        return {"ok": False, "error": f"timeout must be within (0, {MAX_TIMEOUT}] seconds"}

    workdir: str | None = None
    if cwd is not None:
        workdir = os.path.expanduser(cwd)
        if not os.path.isdir(workdir):
            return {"ok": False, "error": f"cwd does not exist: {workdir}"}

    decision = evaluate(cmd, cfg.policy)
    if decision.action == "deny":
        return {
            "ok": False,
            "error": "denied by policy",
            "rule": decision.rule,
            "reason": decision.reason,
            "hint": decision.hint,
        }

    # bash -c (not -l): no login-profile noise on stdout/stderr; start_new_session
    # gives the command its own process group so a timeout can kill children too.
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, command text is the payload
        ["bash", "-c", decision.cmd],
        cwd=workdir,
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

    stdout, stdout_truncated = _cap(out or b"")
    stderr, stderr_truncated = _cap(err or b"")
    payload: dict[str, Any] = {
        "ok": True,
        "stdout": stdout,
        "stderr": stderr,
        "exit_code": None if timed_out else proc.returncode,
        "timed_out": timed_out,
        "stdout_truncated": stdout_truncated,
        "stderr_truncated": stderr_truncated,
    }
    if decision.action == "rewrite":
        payload["policy_note"] = decision.note
        payload["effective_cmd"] = decision.cmd
    if timed_out:
        payload["hint"] = f"command killed after {timeout:g}s (whole process group)"
    return payload


def register(server: MCPServer, cfg: Config) -> None:
    @server.tool(
        name="shell.exec",
        title="Execute shell command",
        description=_DESCRIPTION,
        annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False),
    )
    def shell_exec(cmd: str, cwd: str | None = None, timeout: float = 60) -> str:
        try:
            payload = run_shell(cfg, cmd, cwd=cwd, timeout=timeout)
        except Exception as exc:  # structured error, never a bare exception (convention 2)
            payload = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "hint": "shell.exec runs via bash; check the command and cwd, then retry.",
            }
        return json.dumps(payload, ensure_ascii=False)
