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
    mount_on = _Mount(prefix="gui", cfg=MountConfig(command="~/bin/lcu", args=["mcp"]))
    mount_off = _Mount(
        prefix="gui", cfg=MountConfig(command="lcu", args=["mcp"], disclaim=False)
    )

    monkeypatch.setattr("device_gateway.mounts.manager.sys.platform", "darwin")
    p_on = MountManager._stdio_params(mount_on)
    assert p_on.command == sys.executable
    assert p_on.args[0:2] == ["-m", "device_gateway.mounts.disclaim"]
    assert p_on.args[2].endswith("/bin/lcu") and not p_on.args[2].startswith("~")
    assert p_on.args[3:] == ["mcp"]
    p_off = MountManager._stdio_params(mount_off)
    assert p_off.command == "lcu"
    assert p_off.args == ["mcp"]

    monkeypatch.setattr("device_gateway.mounts.manager.sys.platform", "linux")
    p_linux = MountManager._stdio_params(mount_on)
    assert p_linux.command.endswith("/bin/lcu") and not p_linux.command.startswith("~")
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


def test_gateway_instructions_guide_lcu_gui_and_reset():
    from device_gateway.server.app import _INSTRUCTIONS

    assert "gui.js" in _INSTRUCTIONS
    assert "gui.js_reset" in _INSTRUCTIONS
    assert "cua.getState()" in _INSTRUCTIONS


@pytest.mark.asyncio
async def test_sync_tools_appends_description_note():
    cfg = Config(
        mounts={
            "gui": MountConfig(
                command="lcu",
                args=["mcp"],
                descriptionNote="auto-resets after 5 min idle",
            )
        }
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    session = MagicMock()
    session.list_tools = AsyncMock(
        return_value=SimpleNamespace(
            tools=[types.Tool(name="js", description="Run JS", input_schema={"type": "object"})]
        )
    )
    await mgr._sync_tools(mount, session)
    assert "[gateway note] auto-resets after 5 min idle" in mount.tools[0].description


@pytest.mark.asyncio
async def test_mount_auto_resets_after_idle_gap(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("device_gateway.mounts.manager.time.monotonic", lambda: now[0])

    cfg = Config(
        mounts={
            "gui": MountConfig(
                command="lcu",
                args=["mcp"],
                resetTool="js_reset",
                idleResetSeconds=300,
            )
        }
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    calls: list[tuple[str, dict]] = []

    async def fake_call_tool(name: str, arguments: dict):
        calls.append((name, arguments))
        return types.CallToolResult(content=[types.TextContent(type="text", text="ok")])

    session = MagicMock()
    session.call_tool = AsyncMock(side_effect=fake_call_tool)
    mount.session = session
    mount.all_tool_map = {"gui.js": "js", "gui.js_reset": "js_reset"}
    mount.tool_map = dict(mount.all_tool_map)

    # First call: clean mount -> no pre-reset
    await mgr.call(mount, "js", {"code": "1"})
    assert calls == [("js", {"code": "1"})]

    # Call within idle window (100s < 300s) -> no pre-reset
    now[0] = 200.0
    await mgr.call(mount, "js", {"code": "2"})
    assert calls == [("js", {"code": "1"}), ("js", {"code": "2"})]

    # Call past idle window (200 + 305 >= 300) -> auto-resets first
    now[0] = 505.0
    await mgr.call(mount, "js", {"code": "3"})
    assert calls == [
        ("js", {"code": "1"}),
        ("js", {"code": "2"}),
        ("js_reset", {}),
        ("js", {"code": "3"}),
    ]

    # Explicit reset clears dirty flag, so subsequent idle call does NOT double-reset
    now[0] = 510.0
    await mgr.call(mount, "js_reset", {})
    now[0] = 900.0
    await mgr.call(mount, "js", {"code": "4"})
    assert calls[-2:] == [("js_reset", {}), ("js", {"code": "4"})]


def test_disclaim_resolve_mount_executable_expands_tilde(tmp_path, monkeypatch):
    from device_gateway.mounts.disclaim import resolve_mount_executable

    monkeypatch.setenv("HOME", str(tmp_path))
    exe = tmp_path / "my-lcu"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    assert resolve_mount_executable("~/my-lcu") == str(exe)
