"""Live smoke: real CLIs and the real cua-driver MCP server.

Skipped by default; run with `uv run pytest -q -m live`. Needs the opencode CLI
and network access, or the cua-driver binary (~/.local/bin/cua-driver), which
CI has neither, so these are excluded from the normal suite.
"""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path

import pytest

from device_gateway.config import Config
from device_gateway.providers.jobs import JobManager
from test_integration import _close_mcp, _mcp_session, running_gateway

GUI_WHITELIST = ["list_windows", "list_apps"]  # read-only subset is enough for S4


@pytest.mark.live
@pytest.mark.skipif(shutil.which("opencode") is None, reason="opencode CLI not installed")
def test_opencode_real_job(dg_home: Path, tmp_path: Path):
    m = JobManager(Config())  # built-in opencode template
    m.start_worker()
    try:
        r = m.start("opencode", "reply with exactly: DG_OK", cwd=str(tmp_path))
        assert r["ok"], r
        deadline = time.time() + 180
        cursor, out = 0, ""
        while time.time() < deadline:
            st = m.status(r["job_id"], cursor=cursor)
            cursor = st["next_cursor"]
            out += st["new_output"]
            if st["state"] == "done":
                assert st["exit_code"] == 0
                assert "DG_OK" in out, f"agent output: {out[-2000:]!r}"
                return
            if st["state"] in ("failed", "cancelled"):
                pytest.fail(f"job {st['state']} (exit {st.get('exit_code')}): {out[-2000:]!r}")
            time.sleep(2)
        m.cancel(r["job_id"])
        pytest.fail(f"opencode job did not finish in 180s; output so far: {out[-2000:]!r}")
    finally:
        m.close()


@pytest.mark.live
@pytest.mark.skipif(shutil.which("cua-driver") is None, reason="cua-driver binary not installed")
@pytest.mark.asyncio
async def test_cua_driver_mount_live(dg_home: Path):
    """SMOKE S4-1/S4-2 with the real cua-driver: gui.* tools appear and forward.

    Skipped only when the cua-driver binary is missing. TCC permissions are NOT
    a skip condition: without Accessibility/Screen Recording, cua-driver answers
    with a structured tool error, which this test also accepts as proof the
    forwarding path works end to end.
    """
    cfg = {
        "mounts": {
            "gui": {
                "command": shutil.which("cua-driver"),
                "args": ["mcp"],
                "tools": GUI_WHITELIST,
            }
        }
    }
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()

            # mount connect is async: poll tools/list until the whitelist lands (S4-1)
            tools: dict = {}
            deadline = time.time() + 30
            while time.time() < deadline:
                tools = {t.name: t for t in (await session.list_tools()).tools}
                if "gui.list_windows" in tools:
                    break
                await asyncio.sleep(0.5)
            assert "gui.list_windows" in tools, f"gui.* never registered; have: {sorted(tools)}"
            assert "gui.kill_app" not in tools  # outside the whitelist

            result = await session.call_tool("gui.list_windows", {})  # S4-2
            if result.is_error:
                # permission-limited box: still a structured error from the child, not a 500
                assert result.content[0].text.strip(), result
                return
            assert result.content[0].text.strip()  # human-readable window list
            if result.structured_content is not None:  # structuredContent pass-through
                assert isinstance(result.structured_content.get("windows"), list)
        finally:
            await _close_mcp(client, streams_cm, session)
