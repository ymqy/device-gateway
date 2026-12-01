"""device.info: read-only device status tool (DESIGN.md section 4)."""

from __future__ import annotations

import json
import platform
import re
import shutil
import subprocess
import time
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from ..config import Config

if TYPE_CHECKING:
    from .mounts import MountManager

_DESCRIPTION = (
    "Get this Mac's status: device name, macOS version, uptime, root-disk usage, and "
    "the status of mounted local MCP servers. Takes no arguments. Returns a JSON "
    "object: {ok, deviceName, os: {platform, productVersion, arch}, uptimeSeconds, "
    "disk: {totalBytes, usedBytes, freeBytes, usedPercent}, mounts: [{name, status: "
    "connected|restarting|failed|disabled, toolCount}]}. On failure returns "
    "{ok: false, error, hint}."
)


def _uptime_seconds() -> int:
    out = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["sysctl", "-n", "kern.boottime"],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    ).stdout
    match = re.search(r"sec\s*=\s*(\d+)", out)
    if not match:
        raise ValueError(f"could not parse kern.boottime: {out!r}")
    return max(0, int(time.time()) - int(match.group(1)))


def collect(cfg: Config, mounts: MountManager | None = None) -> dict[str, Any]:
    release, _, machine = platform.mac_ver()
    if not release:  # non-macOS dev box: fall back to generic platform info
        release, machine = platform.release(), platform.machine()
    total, used, free = shutil.disk_usage("/")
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
        # mounted stdio MCP servers: [{name, status, toolCount}] (M3)
        "mounts": mounts.statuses() if mounts is not None else [],
    }


def register(server: MCPServer, cfg: Config, mounts: MountManager | None = None) -> None:
    @server.tool(
        name="device.info",
        title="Device info",
        description=_DESCRIPTION,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def device_info() -> str:
        try:
            payload = collect(cfg, mounts)
        except Exception as exc:  # structured error, never a bare exception (convention 2)
            payload = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "hint": "device.info needs sysctl and disk stats; check system permissions.",
            }
        return json.dumps(payload, ensure_ascii=False)
