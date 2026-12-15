"""Live smoke: real local agent CLI and real LCU MCP server."""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path

import pytest

from device_gateway.core.config import Config
from device_gateway.orchestration.jobs import JobManager
from helpers import mcp_session, running_gateway


def _find_lcu() -> str | None:
    default = Path.home() / ".local" / "share" / "lcu" / "current" / "bin" / "lcu"
    if default.is_file():
        return str(default)
    return shutil.which("lcu")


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
@pytest.mark.skipif(_find_lcu() is None, reason="lcu binary not installed")
@pytest.mark.asyncio
async def test_lcu_mount_live(dg_home: Path):
    lcu_bin = _find_lcu()
    assert lcu_bin is not None
    cfg = {
        "mounts": {
            "gui": {
                "command": lcu_bin,
                "args": ["mcp"],
                "tools": ["js", "js_reset"],
                "resetTool": "js_reset",
                "idleResetSeconds": 300,
            }
        }
    }
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw:
        async with mcp_session(gw) as session:
            tools: dict = {}
            deadline = time.time() + 30
            while time.time() < deadline:
                tools = {t.name: t for t in (await session.list_tools()).tools}
                if "gui.js" in tools:
                    break
                await asyncio.sleep(0.5)
            assert "gui.js" in tools and "gui.js_reset" in tools
            assert tools["gui.js"].annotations.read_only_hint is True

            reset_res = await session.call_tool("gui.js_reset", {})
            assert not reset_res.is_error

            result = await session.call_tool(
                "gui.js",
                {"code": 'nodeRepl.write("DG_LCU_OK")', "title": "Smoke test LCU REPL"},
            )
            assert not result.is_error
            text = "\n".join(
                getattr(item, "text", "") for item in result.content if getattr(item, "text", None)
            )
            assert "DG_LCU_OK" in text, text
