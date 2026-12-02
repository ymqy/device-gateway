"""Unit tests for MountManager: JSON-RPC -32601 ping & ToolAnnotations overrides."""

from __future__ import annotations

import asyncio
import ctypes
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import mcp.types as types
import pytest
from mcp.shared.exceptions import MCPError

from device_gateway.core.config import Config, MountConfig
from device_gateway.mounts.manager import ERR_METHOD_NOT_FOUND, MountManager, _Mount


@pytest.mark.asyncio
async def test_watch_survives_ping_not_found(monkeypatch):
    monkeypatch.setattr("device_gateway.mounts.manager.WATCH_INTERVAL", 0.02)
    mgr = MountManager(Config())
    mount = _Mount(prefix="noping", cfg=MountConfig(command="echo"))
    session = MagicMock()
    session.send_ping = AsyncMock(side_effect=MCPError(ERR_METHOD_NOT_FOUND, "Method not found"))

    watch_task = asyncio.create_task(mgr._watch(mount, session))
    await asyncio.sleep(0.15)
    assert not watch_task.done()
    mount.dead.set()
    await asyncio.wait_for(watch_task, timeout=1.0)


@pytest.mark.asyncio
async def test_sync_tools_applies_annotation_overrides():
    cfg = Config(
        mounts={
            "ext": MountConfig(
                command="echo",
                readOnlyTools=["list_items"],
                destructiveTools=["drop_item"],
            )
        }
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["ext"]
    raw_tools = [
        types.Tool(name="list_items", description="list", input_schema={"type": "object"}),
        types.Tool(name="drop_item", description="drop", input_schema={"type": "object"}),
        types.Tool(
            name="keep_src",
            description="keep",
            input_schema={"type": "object"},
            annotations=types.ToolAnnotations(read_only_hint=True),
        ),
    ]
    session = MagicMock()
    session.list_tools = AsyncMock(return_value=SimpleNamespace(tools=raw_tools))
    await mgr._sync_tools(mount, session)

    by_name = {t.name: t for t in mount.tools}
    assert by_name["ext.list_items"].annotations.read_only_hint is True
    assert by_name["ext.list_items"].annotations.destructive_hint is False
    assert by_name["ext.drop_item"].annotations.destructive_hint is True
    assert by_name["ext.drop_item"].annotations.read_only_hint is False
    assert by_name["ext.keep_src"].annotations.read_only_hint is True
    assert by_name["ext.keep_src"].annotations.destructive_hint is False


def test_stdio_params_disclaim_toggle(monkeypatch):
    mount_on = _Mount(prefix="gui", cfg=MountConfig(command="cua-driver", args=["mcp"]))
    mount_off = _Mount(
        prefix="gui", cfg=MountConfig(command="cua-driver", args=["mcp"], disclaim=False)
    )

    monkeypatch.setattr("device_gateway.mounts.manager.sys.platform", "darwin")
    p_on = MountManager._stdio_params(mount_on)
    assert p_on.command == sys.executable
    assert p_on.args == ["-m", "device_gateway.mounts.disclaim", "cua-driver", "mcp"]
    p_off = MountManager._stdio_params(mount_off)
    assert p_off.command == "cua-driver"
    assert p_off.args == ["mcp"]

    monkeypatch.setattr("device_gateway.mounts.manager.sys.platform", "linux")
    p_linux = MountManager._stdio_params(mount_on)
    assert p_linux.command == "cua-driver"
    assert p_linux.args == ["mcp"]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_disclaim_spawns_self_responsible_process():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.responsibility_get_pid_responsible_for_pid.argtypes = [ctypes.c_int]
    lib.responsibility_get_pid_responsible_for_pid.restype = ctypes.c_int

    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "device_gateway.mounts.disclaim", "/bin/sleep", "0.4"]
    )
    try:
        time.sleep(0.15)
        rpid = lib.responsibility_get_pid_responsible_for_pid(proc.pid)
        assert rpid == proc.pid
    finally:
        assert proc.wait(timeout=5) == 0


def test_disclaim_preserves_venv_for_python_sys_executable():
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "device_gateway.mounts.disclaim",
            sys.executable,
            "-c",
            "import mcp; print('ok')",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "ok"


def test_gateway_instructions_guide_gui_session_and_batching():
    from device_gateway.server.app import _INSTRUCTIONS

    assert "session" in _INSTRUCTIONS
    assert "element_token" in _INSTRUCTIONS
    assert "gui.run_steps" in _INSTRUCTIONS
