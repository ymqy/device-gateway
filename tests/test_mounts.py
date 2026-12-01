"""M3 integration: mounted stdio MCP servers via a real gateway + fake child server.

Covers SMOKE S4-1..S4-4 at L1 with tests/fixtures/fake_mcp_server.py:
whitelist filtering, call forwarding (content pass-through), crash recovery
(SIGKILL the child via its pid file, plus a mid-call crash via the `boom`
tool), structured "is restarting" errors during the restart window, and
device.info mount statuses (connected / restarting / failed / disabled).
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession

from test_integration import _close_mcp, _mcp_session, running_gateway

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "fake_mcp_server.py"


def _mounts_config(**mount_overrides: Any) -> dict:
    mount: dict[str, Any] = {"command": sys.executable, "args": [str(FIXTURE)]}
    mount.update(mount_overrides)
    return {"mounts": {"fake": mount}}


async def call(session: ClientSession, tool: str, args: dict) -> dict:
    """tools/call whose first content block is the gateway/child JSON payload."""
    result = await session.call_tool(tool, args)
    assert not result.is_error, result
    return json.loads(result.content[0].text)


async def wait_mount(session: ClientSession, name: str, *want: str, timeout: float = 25.0) -> dict:
    """Poll device.info until mount `name` reports one of `want` statuses."""
    deadline = time.time() + timeout
    last: Any = None
    while time.time() < deadline:
        info = await call(session, "device.info", {})
        last = next((m for m in info["mounts"] if m["name"] == name), None)
        if last is not None and last["status"] in want:
            return last
        await asyncio.sleep(0.25)
    raise AssertionError(f"mount {name} never reached {want} within {timeout}s; last: {last}")


@pytest.mark.asyncio
async def test_whitelist_forwarding_and_metadata(dg_home: Path, tmp_path: Path):
    """S4-1/S4-2: only whitelisted tools appear; calls forward; metadata passes through."""
    cfg = _mounts_config(tools=["alpha"])
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()
            await wait_mount(session, "fake", "connected")

            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert "fake.alpha" in tools
            assert "fake.beta" not in tools and "fake.boom" not in tools  # whitelist
            alpha = tools["fake.alpha"]
            assert alpha.description.startswith("[mounted from fake]")
            assert "Alpha tool" in alpha.description  # source description kept
            assert alpha.annotations.read_only_hint is True  # annotations pass-through
            assert "text" in alpha.input_schema["properties"]  # input schema pass-through

            p = await call(session, "fake.alpha", {"text": "ping-m3"})
            assert p == {"ok": True, "tool": "alpha", "echo": "ping-m3"}
            p = await call(session, "fake.alpha", {})  # defaults work over the wire
            assert p["echo"] == "hello"

            info = await call(session, "device.info", {})
            assert {"name": "fake", "status": "connected", "toolCount": 1} in info["mounts"]
        finally:
            await _close_mcp(client, streams_cm, session)


@pytest.mark.asyncio
async def test_kill_child_recovers_with_restarting_window(dg_home: Path, tmp_path: Path):
    """S4-3/S4-4: SIGKILL the child -> structured restarting errors -> auto-reconnect."""
    pid_file = tmp_path / "fake.pid"
    cfg = _mounts_config(tools=["alpha", "boom"], env={"FAKE_PID_FILE": str(pid_file)})
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()
            await wait_mount(session, "fake", "connected")
            assert (await call(session, "fake.alpha", {"text": "up"}))["ok"]

            os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)

            # The restart window must answer with structured errors (never a bare
            # exception), and the mount must heal itself with no client action.
            saw_restarting = False
            recovered: dict = {}
            deadline = time.time() + 30
            while time.time() < deadline:
                result = await session.call_tool("fake.alpha", {"text": "after-kill"})
                payload = json.loads(result.content[0].text)
                if payload.get("ok") is False:
                    assert "mount fake is restarting" in payload["error"], payload
                    assert payload.get("hint")
                    saw_restarting = True
                else:
                    recovered = payload
                    break
            assert saw_restarting, "no structured 'is restarting' error during the restart window"
            assert recovered == {"ok": True, "tool": "alpha", "echo": "after-kill"}

            m = await wait_mount(session, "fake", "connected")
            assert m["toolCount"] == 2  # tool table re-registered after the restart
        finally:
            await _close_mcp(client, streams_cm, session)


@pytest.mark.asyncio
async def test_mid_call_crash_returns_structured_error(dg_home: Path, tmp_path: Path):
    """Child dying while handling a call: that call gets {ok:false,...}, then recovery."""
    cfg = _mounts_config(tools=["alpha", "boom"])
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()
            await wait_mount(session, "fake", "connected")

            result = await session.call_tool("fake.boom", {})  # child os._exit()s mid-call
            payload = json.loads(result.content[0].text)
            assert payload["ok"] is False
            assert "mount fake is restarting" in payload["error"], payload

            await wait_mount(session, "fake", "connected")
            p = await call(session, "fake.alpha", {"text": "post-boom"})
            assert p["echo"] == "post-boom"
        finally:
            await _close_mcp(client, streams_cm, session)


@pytest.mark.asyncio
async def test_disabled_and_failed_mounts(dg_home: Path, tmp_path: Path):
    """disabled stays parked; a broken command reports failed and registers no tools."""
    cfg = {
        "mounts": {
            "off": {"command": sys.executable, "args": [str(FIXTURE)], "enabled": False},
            "broken": {"command": "dg-no-such-binary-xyz"},
        }
    }
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            assert not any(n.startswith(("off.", "broken.")) for n in names)

            info = await call(session, "device.info", {})
            by_name = {m["name"]: m for m in info["mounts"]}
            assert by_name["off"] == {"name": "off", "status": "disabled", "toolCount": 0}
            assert by_name["broken"]["status"] in ("restarting", "failed")  # still backing off

            m = await wait_mount(session, "broken", "failed")  # first attempt failed
            assert m["toolCount"] == 0
        finally:
            await _close_mcp(client, streams_cm, session)
