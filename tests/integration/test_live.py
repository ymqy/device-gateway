"""Live smoke: real local agent CLI and real cua-driver MCP server."""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path

import pytest

from device_gateway.core.config import Config
from device_gateway.orchestration.jobs import JobManager
from helpers import mcp_session, running_gateway

GUI_WHITELIST = ["list_windows", "list_apps"]


@pytest.mark.live
@pytest.mark.skipif(shutil.which("opencode") is None, reason="opencode CLI not installed")
def test_opencode_real_job(dg_home: Path, tmp_path: Path):
    m = JobManager(Config())
    m.start_worker()
    try:
        r = m.start("opencode", "reply with exactly: DG_OK", cwd=str(tmp_path), mode="read_only")
        assert r["ok"], r
        res = m.wait([r["job_id"]], timeout=45.0)
        if not res["all_done"]:
            res = m.wait([r["job_id"]], timeout=45.0)
        job = res["jobs"][0]
        if job["state"] != "done":
            pytest.fail(f"job {job['state']}: {job}")
        assert job["exit_code"] == 0
        out = job.get("result") or m.output(r["job_id"])["output"]
        assert "DG_OK" in out, f"agent output: {out!r}"
    finally:
        m.close()


@pytest.mark.live
@pytest.mark.skipif(shutil.which("cua-driver") is None, reason="cua-driver binary not installed")
@pytest.mark.asyncio
async def test_cua_driver_mount_live(dg_home: Path):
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
        async with mcp_session(gw) as session:
            tools: dict = {}
            deadline = time.time() + 30
            while time.time() < deadline:
                tools = {t.name: t for t in (await session.list_tools()).tools}
                if "gui.list_windows" in tools:
                    break
                await asyncio.sleep(0.5)
            assert "gui.list_windows" in tools and "gui.kill_app" not in tools

            result = await session.call_tool("gui.list_windows", {})
            assert result.content[0].text.strip()
            if not result.is_error and result.structured_content is not None:
                assert isinstance(result.structured_content.get("windows"), list)
