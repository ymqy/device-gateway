"""device.info: read-only device status tool (DESIGN.md section 4)."""

from __future__ import annotations

import platform
import re
import shutil
import subprocess
import time
from typing import Any

from mcp.types import ToolAnnotations

from ..core.config import Config
from ..mounts.manager import MountManager
from ..orchestration.profiles import scan_skills


def _uptime_seconds() -> int:
    out = subprocess.run(  # noqa: S603
        ["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5, check=True
    ).stdout
    if not (m := re.search(r"sec\s*=\s*(\d+)", out)):
        raise ValueError(f"could not parse kern.boottime: {out!r}")
    return max(0, int(time.time()) - int(m.group(1)))


def collect(cfg: Config, mounts: MountManager | None = None) -> dict[str, Any]:
    release, _, machine = platform.mac_ver()
    if not release:
        release, machine = platform.release(), platform.machine()
    total, used, free = shutil.disk_usage("/")
    skills, _ = scan_skills(cfg)
    return {
        "ok": True,
        "deviceName": cfg.resolved_device_name(),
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
    }


def register(server: Any, cfg: Config, mounts: MountManager | None = None) -> None:
    server.register_tool(
        collect,
        cfg,
        mounts,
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
            "Get Mac status (deviceName, os, uptimeSeconds, disk, "
            "mounts: [{name, status, toolCount, totalToolCount}], skills)."
        ),
    )
