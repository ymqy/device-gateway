"""System & terminal tools: `device.info` (host/lock/tunnel/mode) and `shell.exec` (+spillover)."""

from __future__ import annotations

import contextlib
import ctypes
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

from ..core import config as paths
from ..core.config import Config
from ..core.db import GatewayDB
from ..core.utils import atomic_write
from ..guard import paths as fs_guard
from ..guard.shell import evaluate, scrub_egress_text, shell_env
from ..mounts import MountManager
from ..orchestration.adapters import scan_skills
from ..orchestration.rules import rule_files_metadata

MAX_OUTPUT_BYTES = 65536
MAX_TIMEOUT = 600


def _uptime_seconds() -> int:
    proc_uptime = Path("/proc/uptime")
    if proc_uptime.is_file():
        with contextlib.suppress(OSError, ValueError, IndexError):
            raw = proc_uptime.read_text(encoding="utf-8").split()[0]
            return max(0, int(float(raw)))
    out = subprocess.run(  # noqa: S603
        ["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5, check=True
    ).stdout
    if not (m := re.search(r"sec\s*=\s*(\d+)", out)):
        raise ValueError(f"could not parse kern.boottime: {out!r}")
    return max(0, int(time.time()) - int(m.group(1)))


def _probe_screen_locked() -> bool | None:
    """Fast CoreGraphics session probe for macOS screen-lock state (None if unavailable)."""
    if sys.platform != "darwin":
        return None
    with contextlib.suppress(OSError, AttributeError):
        cg = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFDictionaryGetValueIfPresent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        cf.CFDictionaryGetValueIfPresent.restype = ctypes.c_ubyte
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        cf.CFBooleanGetValue.restype = ctypes.c_ubyte

        sess = cg.CGSessionCopyCurrentDictionary()
        if not sess:
            return None
        try:
            key = cf.CFStringCreateWithCString(None, b"CGSSessionScreenIsLocked", 0x08000100)
            if not key:
                return None
            try:
                val = ctypes.c_void_p(0)
                present = cf.CFDictionaryGetValueIfPresent(sess, key, ctypes.byref(val))
                return bool(present and val.value and cf.CFBooleanGetValue(val))
            finally:
                cf.CFRelease(key)
        finally:
            cf.CFRelease(sess)
    return None


def probe_tunnel_running() -> bool:
    """Check whether a local `cloudflared` tunnel daemon is currently running."""
    pgrep = shutil.which("pgrep") or "/usr/bin/pgrep"
    if not os.path.isfile(pgrep):
        return False
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        res = subprocess.run(  # noqa: S603
            [pgrep, "-x", "cloudflared"],
            capture_output=True,
            timeout=2,
            check=False,
        )
        return res.returncode == 0
    return False


def collect_device_info(
    cfg: Config, mounts: MountManager | None = None, db: GatewayDB | None = None
) -> dict[str, Any]:
    release, _, machine = platform.mac_ver()
    if not release:
        release, machine = platform.release(), platform.machine()
    total, used, free = shutil.disk_usage("/")
    skills, _ = scan_skills(cfg)
    payload: dict[str, Any] = {
        "ok": True,
        "deviceName": cfg.resolved_device_name(),
        "safetyMode": db.get_safety_mode() if db is not None else "normal",
        "tunnelRunning": probe_tunnel_running(),
        "roots": list(cfg.roots),
        "os": {
            "platform": "macOS" if platform.system() == "Darwin" else platform.system(),
            "productVersion": release,
            "arch": machine,
        },
        "uptimeSeconds": _uptime_seconds(),
        "disk": {
            "totalBytes": total,
            "usedBytes": used,
            "freeBytes": free,
            "usedPercent": round(used / total * 100, 1) if total else 0.0,
        },
        "mounts": mounts.statuses() if mounts is not None else [],
        "skills": [s["name"] for s in skills],
        "rules": rule_files_metadata(cfg),
    }
    if (locked := _probe_screen_locked()) is not None:
        payload["screenLocked"] = locked
    return payload


def _cap(data: bytes) -> tuple[str, bool]:
    if len(data) > MAX_OUTPUT_BYTES:
        return data[:MAX_OUTPUT_BYTES].decode("utf-8", "replace"), True
    return data.decode("utf-8", "replace"), False


def _spill_full_output(out: bytes, err: bytes) -> tuple[str, int] | None:
    """Persist full untruncated stdout/stderr to `<DG_HOME>/jobs/logs/shell-<id>.log`."""
    with contextlib.suppress(OSError):
        log_dir = paths.jobs_logs_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        spill = log_dir / f"shell-{secrets.token_hex(5)}.log"
        combined = scrub_egress_text(
            out.decode("utf-8", "replace")
            + ("\n--- stderr ---\n" + err.decode("utf-8", "replace") if err else "")
        )
        atomic_write(spill, combined, mode=0o600)
        return str(spill), len(combined.splitlines())
    return None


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

    decision = evaluate(cmd, cfg.policy, cwd=workdir)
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
        env=shell_env(cfg.policy),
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

    raw_out = out or b""
    raw_err = err or b""
    stdout, stdout_trunc = _cap(raw_out)
    stderr, stderr_trunc = _cap(raw_err)
    payload: dict[str, Any] = {
        "ok": True,
        "stdout": stdout,
        "stderr": stderr,
        "exit_code": None if timed_out else proc.returncode,
        "timed_out": timed_out,
        "stdout_truncated": stdout_trunc,
        "stderr_truncated": stderr_trunc,
    }
    if (stdout_trunc or stderr_trunc) and (spilled := _spill_full_output(raw_out, raw_err)):
        payload["full_output_path"] = spilled[0]
        payload["full_output_lines"] = spilled[1]
    if decision.note:
        payload["policy_note"] = decision.note
    if timed_out:
        payload["hint"] = f"command killed after {timeout:g}s (whole process group)"
    return payload


def register(
    server: Any,
    cfg: Config,
    mounts: MountManager | None = None,
    db: GatewayDB | None = None,
) -> None:
    server.register_tool(
        collect_device_info,
        cfg,
        mounts,
        db,
        name="device.info",
        title="Device info",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        error_hint="device.info needs sysctl and disk stats; check system permissions.",
        description=(
            "Get Mac status (deviceName, safetyMode, tunnelRunning, screenLocked?, os, "
            "uptimeSeconds, disk, mounts: [{name, status, toolCount, totalToolCount}], skills, "
            "rules: [{configured, path, exists, bytes, mtime, sha256}]). Call `rules.read` to "
            "load this node's host rule text."
        ),
    )
    server.register_tool(
        run_shell,
        cfg,
        name="shell.exec",
        title="Execute shell command",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, open_world_hint=False
        ),
        error_hint="shell.exec runs via bash; check the command and cwd, then retry.",
        description=(
            "Run a policy-gated bash command synchronously (default timeout 60s; destructive "
            "commands & protected paths denied; `rm` routed via PATH shim to macOS `trash`; "
            "oversized output spills to `full_output_path` for `fs.read` line slicing)."
        ),
    )
