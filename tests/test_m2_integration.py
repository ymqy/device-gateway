"""M2 integration: real server (DG_HOME=tmp, DG_AUTH=disable) drives job.*/skill.*.

Covers SMOKE S3-1/2/3/5/6/7 at L1 with fake agents (echo/sleep templates) and a
tmp skills dir - no opencode/codex execution (that is the `live` test). The
gateway-restart case terminates the server process while a job runs and starts
a new one on the same DG_HOME (S3-2).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path

import pytest

from test_integration import _close_mcp, _mcp_session, running_gateway

M2_TOOLS = {
    "job.start",
    "job.status",
    "job.output",
    "job.cancel",
    "job.list",
    "skill.list",
    "skill.run",
}

SKILL_MD = """---
name: example-skill-test
description: >-
  Test skill for
  DG M2 smoke.
---

# AOCI Test Skill

MARKER-SKILL-BODY
"""


def _config_extra(skills_dir: Path) -> dict:
    return {
        "agents": {
            "echo": "echo {prompt}",
            "sleep": "sh -c 'sleep {prompt}'",
            "opencode": "echo {prompt}",  # skill.run default agent -> echoes the prompt
        },
        "jobs": {"maxConcurrent": 2},
        "skillsDirs": [str(skills_dir)],
    }


def _make_skills(root: Path) -> Path:
    skills = root / "skills"
    (skills / "example-skill-test").mkdir(parents=True)
    (skills / "example-skill-test" / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    (skills / "plain-skill").mkdir()
    (skills / "plain-skill" / "SKILL.md").write_text(
        "Plain skill first line description.\n\nbody\n", encoding="utf-8"
    )
    return skills


async def call(session, tool: str, args: dict) -> dict:
    result = await session.call_tool(tool, args)
    assert not result.is_error, result
    return json.loads(result.content[0].text)


async def poll_until(session, job_id: str, *want: str, timeout: float = 25.0) -> tuple[dict, str]:
    """Poll job.status with cursor increments; returns (final status, all output seen)."""
    cursor, out = 0, ""
    deadline = time.time() + timeout
    p: dict = {}
    while time.time() < deadline:
        p = await call(session, "job.status", {"job_id": job_id, "cursor": cursor})
        out += p["new_output"]
        cursor = p["next_cursor"]
        if p["state"] in want:
            return p, out
        await asyncio.sleep(0.5)
    raise AssertionError(f"job {job_id} never reached {want} within {timeout}s: {p}")


@pytest.mark.asyncio
async def test_m2_tools_registered(dg_home: Path, tmp_path: Path):
    with running_gateway(
        dg_home,
        env_extra={"DG_AUTH": "disable"},
        config_extra=_config_extra(_make_skills(tmp_path)),
    ) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert set(tools) >= M2_TOOLS
            assert tools["job.start"].annotations.destructive_hint is True
            assert tools["job.cancel"].annotations.destructive_hint is True
            assert tools["skill.run"].annotations.destructive_hint is True
            assert tools["job.status"].annotations.read_only_hint is True
            assert tools["job.output"].annotations.read_only_hint is True
            assert tools["skill.list"].annotations.read_only_hint is True
        finally:
            await _close_mcp(client, streams_cm, session)


@pytest.mark.asyncio
async def test_job_lifecycle_and_queueing_via_mcp(dg_home: Path, tmp_path: Path):
    """S3-1 (start->done), S3-3 (cursor increments), S3-5 (limit -> queued), S3-4 (cancel)."""
    with running_gateway(
        dg_home,
        env_extra={"DG_AUTH": "disable"},
        config_extra=_config_extra(_make_skills(tmp_path)),
    ) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()

            p = await call(session, "job.start", {"agent": "echo", "prompt": "hello from m2"})
            assert p["ok"] and p["state"] == "running" and Path(p["log_path"]).is_file()
            st, out = await poll_until(session, p["job_id"], "done")
            assert st["exit_code"] == 0 and st["next_check_seconds"] == 0
            assert "hello from m2" in out

            # S3-3: full output via job.output, second call with cursor returns nothing new
            o1 = await call(session, "job.output", {"job_id": p["job_id"], "cursor": 0})
            assert o1["output"] == "hello from m2\n" and o1["eof"] is True
            o2 = await call(
                session, "job.output", {"job_id": p["job_id"], "cursor": o1["next_cursor"]}
            )
            assert o2["output"] == ""

            # S3-5: two sleepers fill the slots, the third queues behind them
            a = await call(session, "job.start", {"agent": "sleep", "prompt": "2"})
            b = await call(session, "job.start", {"agent": "sleep", "prompt": "2"})
            c = await call(session, "job.start", {"agent": "sleep", "prompt": "2"})
            assert a["state"] == b["state"] == "running"
            assert c["state"] == "queued" and c["queued_behind"] == 2

            # S3-4: cancel the queued job, then let the sleepers finish
            cancelled = await call(session, "job.cancel", {"job_id": c["job_id"]})
            assert cancelled["state"] == "cancelled"
            await poll_until(session, a["job_id"], "done")
            await poll_until(session, b["job_id"], "done")
            st_c = await call(session, "job.status", {"job_id": c["job_id"]})
            assert st_c["state"] == "cancelled"

            lst = await call(session, "job.list", {"limit": 10})
            ids = [j["id"] for j in lst["jobs"]]
            assert {p["job_id"], c["job_id"]} <= set(ids)

            err = await call(session, "job.start", {"agent": "nope", "prompt": "x"})
            assert not err["ok"] and "echo" in err["available_agents"]
        finally:
            await _close_mcp(client, streams_cm, session)

    lines = [
        json.loads(line)
        for f in sorted((dg_home / "audit").glob("*.jsonl"))
        for line in f.read_text(encoding="utf-8").splitlines()
    ]
    assert {"job.start", "job.status", "job.output", "job.cancel", "job.list"} <= {
        e["tool"] for e in lines
    }


@pytest.mark.asyncio
async def test_gateway_restart_job_survives(dg_home: Path, tmp_path: Path):
    """S3-2: kill the gateway while a job runs; the new gateway still sees it running."""
    cfg = _config_extra(_make_skills(tmp_path))
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()
            p = await call(session, "job.start", {"agent": "sleep", "prompt": "8"})
            job_id = p["job_id"]
            assert p["state"] == "running"
        finally:
            await _close_mcp(client, streams_cm, session)
        gw.proc.terminate()
        gw.proc.wait(10)

    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw2:
        client, streams_cm, session = await _mcp_session(gw2, token="unused")
        try:
            await session.initialize()
            st = await call(session, "job.status", {"job_id": job_id})
            assert st["state"] == "running"  # pid probe: the detached job never died
            st, _ = await poll_until(session, job_id, "done")
            assert st["exit_code"] == 0
        finally:
            await _close_mcp(client, streams_cm, session)


@pytest.mark.asyncio
async def test_skill_list_and_run_injection(dg_home: Path, tmp_path: Path):
    """S3-6 (frontmatter + first-line fallback) and S3-7 (SKILL.md injected as prompt)."""
    with running_gateway(
        dg_home,
        env_extra={"DG_AUTH": "disable"},
        config_extra=_config_extra(_make_skills(tmp_path)),
    ) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()

            listed = await call(session, "skill.list", {})
            by_name = {s["name"]: s for s in listed["skills"]}
            assert "example-skill-test" in by_name and "plain-skill" in by_name
            assert by_name["example-skill-test"]["description"] == "Test skill for DG M2 smoke."
            assert by_name["plain-skill"]["description"] == "Plain skill first line description."

            # skill.run injects the SKILL.md text + "## User request" + args (echo template)
            p = await call(session, "skill.run", {"name": "example-skill-test", "args": "please verify"})
            assert p["ok"] and p["skill"] == "example-skill-test" and p["agent"] == "opencode"
            st, out = await poll_until(session, p["job_id"], "done")
            assert st["exit_code"] == 0
            assert "MARKER-SKILL-BODY" in out
            assert "## User request" in out and "please verify" in out

            missing = await call(session, "skill.run", {"name": "no-such-skill"})
            assert not missing["ok"] and "example-skill-test" in missing["available"]
        finally:
            await _close_mcp(client, streams_cm, session)


@pytest.mark.skipif(shutil.which("claude") is not None, reason="claude is installed")
@pytest.mark.asyncio
async def test_missing_agent_cli_structured_error(dg_home: Path, tmp_path: Path):
    with running_gateway(
        dg_home,
        env_extra={"DG_AUTH": "disable"},
        config_extra=_config_extra(_make_skills(tmp_path)),
    ) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()
            p = await call(session, "job.start", {"agent": "claude", "prompt": "hi"})
            assert not p["ok"] and "claude" in p["error"] and p["hint"]
        finally:
            await _close_mcp(client, streams_cm, session)
