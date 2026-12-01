"""launchd integration (M4-1): plist generation + bootstrap/bootout for `dg serve`.

One LaunchAgent, `io.local.devicegateway`, keeps `uv run dg serve` alive in the
repo checkout (KeepAlive + RunAtLoad, ThrottleInterval 10s). The public edge is
deliberately NOT a launchd job on this machine: the local cloudflared quick tunnel
is blocked by the network (docs/DEPLOYMENT.md), so the tunnel side is driven by
scripts/edge-tunnel.sh instead. See docs/DEPLOYMENT.md for the full topology.

All paths are derived from DG_HOME (logs land in <DG_HOME>/logs/) and $HOME, so
tests can isolate by pointing both at a tmp dir and injecting a fake `launchctl`
into PATH (the real user domain is never touched).
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from pathlib import Path
from typing import Any

from . import paths

LABEL = "io.local.devicegateway"
PLIST_NAME = f"{LABEL}.plist"
THROTTLE_INTERVAL = 10  # seconds between launchd respawns after a crash


class LaunchdError(Exception):
    """Raised when install/uninstall cannot proceed (missing uv, launchctl failure)."""


def repo_root() -> Path:
    """Repo checkout containing this package (`uv run` must run inside the project)."""
    return Path(__file__).resolve().parents[2]


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / PLIST_NAME


def uv_path() -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise LaunchdError(
            "`uv` not found on PATH; install uv (brew install uv) and retry. "
            "The plist bakes the absolute uv path into ProgramArguments."
        )
    return uv


def logs_dir() -> Path:
    return paths.dg_home() / "logs"


def render_plist(port: int | None = None) -> dict[str, Any]:
    """Build the LaunchAgent plist dict. `port` appends `--port N` to `dg serve`."""
    args = [uv_path(), "run", "dg", "serve"]
    if port is not None:
        args += ["--port", str(port)]
    return {
        "Label": LABEL,
        "ProgramArguments": args,
        "WorkingDirectory": str(repo_root()),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": THROTTLE_INTERVAL,
        "StandardOutPath": str(logs_dir() / "dg-server.out.log"),
        "StandardErrorPath": str(logs_dir() / "dg-server.err.log"),
        "EnvironmentVariables": {
            # Pin the data dir so logs and state agree even if launchd's HOME
            # environment differs; PATH is snapshotted from the installing shell
            # so mounted CLIs (cua-driver, opencode, ...) resolve like locally.
            "DG_HOME": str(paths.dg_home()),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        },
    }


def render_plist_xml(port: int | None = None) -> bytes:
    return plistlib.dumps(render_plist(port), fmt=plistlib.FMT_XML)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["launchctl", *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except FileNotFoundError as exc:
        raise LaunchdError("launchctl not found; is this macOS?") from exc
    except subprocess.TimeoutExpired as exc:
        raise LaunchdError(f"launchctl {' '.join(args)} timed out") from exc


def _bootout_quiet() -> None:
    """Best-effort bootout; 'not loaded' (and any other error) is ignored."""
    _launchctl("bootout", f"{_domain()}/{LABEL}")


def install(port: int | None = None) -> Path:
    """Write the plist and (re)load it. Idempotent: boots out any previous copy first."""
    uv = uv_path()  # fail before touching anything if uv is missing
    paths.ensure_dirs()
    logs_dir().mkdir(parents=True, exist_ok=True)
    plist = plist_path()
    plist.parent.mkdir(parents=True, exist_ok=True)

    _bootout_quiet()  # idempotency: drop a previously loaded instance first
    plist.write_bytes(render_plist_xml(port))
    result = _launchctl("bootstrap", _domain(), str(plist))
    if result.returncode != 0:
        raise LaunchdError(
            f"launchctl bootstrap failed (exit {result.returncode}): "
            f"{(result.stderr or result.stdout).strip()}\nplist: {plist}\nuv: {uv}"
        )
    return plist


def uninstall() -> bool:
    """Boot out the agent and delete the plist. Idempotent; True if a plist was removed."""
    _bootout_quiet()
    plist = plist_path()
    if plist.exists():
        plist.unlink()
        return True
    return False
