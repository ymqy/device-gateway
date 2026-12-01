"""launchd integration (M4): plist generation + bootstrap/bootout for `dg serve`."""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..core import paths

LABEL = "io.local.devicegateway"
PLIST_NAME = f"{LABEL}.plist"
THROTTLE_INTERVAL = 10


class LaunchdError(Exception):
    pass


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / PLIST_NAME


def uv_path() -> str:
    if uv := shutil.which("uv"):
        return uv
    raise LaunchdError("`uv` not found on PATH; install uv (brew install uv) and retry.")


def logs_dir() -> Path:
    return paths.dg_home() / "logs"


def render_plist(port: int | None = None) -> dict[str, Any]:
    args = [uv_path(), "run", "dg", "serve", *(["--port", str(port)] if port is not None else [])]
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
        return subprocess.run(  # noqa: S603
            ["launchctl", *args], capture_output=True, text=True, timeout=30, check=False
        )
    except FileNotFoundError as exc:
        raise LaunchdError("launchctl not found; is this macOS?") from exc
    except subprocess.TimeoutExpired as exc:
        raise LaunchdError(f"launchctl {' '.join(args)} timed out") from exc


def install(port: int | None = None) -> Path:
    uv = uv_path()
    paths.ensure_dirs()
    logs_dir().mkdir(parents=True, exist_ok=True)
    plist = plist_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    plist.write_bytes(render_plist_xml(port))
    res = _launchctl("bootstrap", _domain(), str(plist))
    if res.returncode != 0:
        raise LaunchdError(
            f"launchctl bootstrap failed (exit {res.returncode}): "
            f"{(res.stderr or res.stdout).strip()}\nplist: {plist}\nuv: {uv}"
        )
    return plist


def uninstall() -> bool:
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    plist = plist_path()
    if plist.exists():
        plist.unlink()
        return True
    return False
