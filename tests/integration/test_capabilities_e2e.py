"""End-to-end integration tests over real StreamableHTTP MCP server subprocess."""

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

from helpers import FAKE_MCP_SERVER, call_tool_json, mcp_session, read_audit_lines, running_gateway

SKILL_MD = """---
name: example-skill-test
description: >-
  Test skill for
  DG M2 smoke.
---

# AOCI Test Skill

MARKER-SKILL-BODY
"""


def _make_skills(root: Path) -> Path:
    skills = root / "skills"
    (skills / "example-skill-test").mkdir(parents=True)
    (skills / "example-skill-test" / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    return skills


async def wait_mount(session, name: str, *want: str, timeout: float = 25.0) -> dict:
    deadline = time.time() + timeout
    last: Any = None
    while time.time() < deadline:
        info = await call_tool_json(session, "device.info", {})
        last = next((m for m in info["mounts"] if m["name"] == name), None)
        if last is not None and last["status"] in want:
            return last
        await asyncio.sleep(0.25)
    raise AssertionError(f"mount {name} never reached {want}: {last}")


@pytest.mark.asyncio
async def test_shell_fs_edit_and_audit_end_to_end(dg_home: Path, tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    with running_gateway(
        dg_home, env_extra={"DG_AUTH": "disable"}, config_extra={"roots": [str(ws)]}
    ) as gw:
        async with mcp_session(gw) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert {
                "fs.read", "fs.write", "fs.edit", "fs.list", "fs.search", "shell.exec"
            } <= set(tools)
            assert tools["fs.edit"].annotations.destructive_hint is True

            echo_res = await call_tool_json(
                session, "shell.exec", {"cmd": "echo hi | tr a-z A-Z"}
            )
            assert echo_res["stdout"] == "HI\n"
            sudo_res = await call_tool_json(session, "shell.exec", {"cmd": "sudo ls"})
            assert sudo_res["rule"] == "sudo"

            victim = ws / "victim.txt"
            victim.write_text("x")
            rm_res = await call_tool_json(session, "shell.exec", {"cmd": f"rm {victim}"})
            assert rm_res["ok"] and not victim.exists()

            target = str(ws / "app.py")
            await call_tool_json(session, "fs.write", {"path": target, "content": "a = 1\nb = 2\n"})
            ed = await call_tool_json(
                session, "fs.edit", {"path": target, "old_text": "b = 2", "new_text": "b = 99"}
            )
            assert ed["ok"] and ed["replacements"] == 1 and ed["snapshot_id"].startswith("snap_")
            tail = await call_tool_json(session, "fs.read", {"path": target, "offset": -7})
            assert tail["ok"] and tail["content"] == "b = 99\n"
            undone = await call_tool_json(
                session, "fs.undo", {"snapshot_id": ed["snapshot_id"]}
            )
            assert undone["ok"] and undone["action"] == "restored_content"
            assert (ws / "app.py").read_text(encoding="utf-8") == "a = 1\nb = 2\n"

            assert not (await call_tool_json(session, "fs.read", {"path": "/etc/passwd"}))["ok"]

    lines = read_audit_lines(dg_home)
    assert any(e["tool"] == "fs.edit" and e["ok"] for e in lines)
    assert any(e["tool"] == "shell.exec" and not e["ok"] and e.get("rule") == "sudo" for e in lines)


@pytest.mark.asyncio
async def test_jobs_wait_skills_workflows_and_restart_survival(dg_home: Path, tmp_path: Path):
    cfg = {
        "agents": {
            "echo": "echo {prompt}",
            "sleep": "sh -c 'sleep {prompt}'",
            "opencode": "echo {prompt}",
        },
        "jobs": {"maxConcurrent": 2},
        "skillsDirs": [str(_make_skills(tmp_path))],
    }
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw:
        async with mcp_session(gw) as session:
            j1 = await call_tool_json(session, "job.start", {"agent": "echo", "prompt": "hi-wait"})
            w1 = await call_tool_json(
                session, "job.wait", {"job_ids": [j1["job_id"]], "timeout": 15}
            )
            assert w1["all_done"] and "hi-wait" in w1["jobs"][0]["result"]

            sk_read = await call_tool_json(session, "skill.list", {"name": "example-skill-test"})
            assert sk_read["ok"] and "MARKER-SKILL-BODY" in sk_read["skill"]["content"]

            sk = await call_tool_json(
                session, "skill.run", {"name": "example-skill-test", "args": "go"}
            )
            w_sk = await call_tool_json(
                session, "job.wait", {"job_ids": [sk["job_id"]], "timeout": 15}
            )
            assert w_sk["all_done"] and "MARKER-SKILL-BODY" in w_sk["jobs"][0]["result"]

            wf = await call_tool_json(
                session,
                "workflow.run",
                {
                    "script": "return await agent(args['msg'], target='echo')",
                    "args": {"msg": "wf-e2e"},
                    "wait_seconds": 15,
                },
            )
            assert wf["ok"] and wf["state"] == "completed" and wf["result"] == "wf-e2e"
            wf_st = await call_tool_json(
                session, "workflow.status", {"workflow_id": wf["workflow_id"]}
            )
            assert wf_st["steps_completed"] == 1

            long_j = await call_tool_json(session, "job.start", {"agent": "sleep", "prompt": "4"})
            long_id = long_j["job_id"]
        gw.proc.terminate()
        gw.proc.wait(10)

    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw2:
        async with mcp_session(gw2) as session:
            st = await call_tool_json(session, "job.status", {"job_id": long_id})
            assert st["state"] in ("running", "done")
            res = await call_tool_json(session, "job.wait", {"job_ids": [long_id], "timeout": 15})
            assert res["all_done"] and res["jobs"][0]["exit_code"] == 0


@pytest.mark.asyncio
async def test_mounts_annotations_and_crash_recovery_e2e(dg_home: Path, tmp_path: Path):
    pid_file = tmp_path / "fake.pid"
    cfg = {
        "mounts": {
            "fake": {
                "command": sys.executable,
                "args": [str(FAKE_MCP_SERVER)],
                "tools": ["alpha", "beta", "boom"],
                "readOnlyTools": ["beta"],
                "env": {"FAKE_PID_FILE": str(pid_file)},
            },
            "lazy": {
                "command": sys.executable,
                "args": [str(FAKE_MCP_SERVER)],
                "tools": ["alpha"],
            },
            "off": {"command": sys.executable, "args": [str(FAKE_MCP_SERVER)], "enabled": False},
            "broken": {"command": "dg-no-such-binary-xyz"},
        }
    }
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw:
        async with mcp_session(gw) as session:
            await wait_mount(session, "fake", "connected")
            await wait_mount(session, "lazy", "connected")
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert tools["fake.beta"].annotations.read_only_hint is True
            assert "lazy.beta" not in tools
            assert (await call_tool_json(session, "fake.alpha", {"text": "ok"}))["echo"] == "ok"

            mt = await call_tool_json(session, "mount.tools", {"mount": "lazy"})
            by_lazy = {item["name"]: item for item in mt["mounts"][0]["tools"]}
            assert by_lazy["lazy.alpha"]["pinned"] is True
            assert by_lazy["lazy.beta"]["pinned"] is False
            mc = await call_tool_json(
                session, "mount.call", {"tool": "lazy.beta", "arguments": {"x": 42}}
            )
            assert mc["tool"] == "beta" and mc["x"] == 42

            os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)
            saw_restart = False
            deadline = time.time() + 25
            while time.time() < deadline:
                res = await session.call_tool("fake.alpha", {"text": "back"})
                p = json.loads(res.content[0].text)
                if not p.get("ok"):
                    assert "restarting" in p["error"]
                    saw_restart = True
                else:
                    assert p["echo"] == "back"
                    break
            assert saw_restart
            assert (await wait_mount(session, "broken", "failed"))["toolCount"] == 0


@pytest.mark.asyncio
async def test_builtin_shell_job_and_tool_count_e2e(dg_home: Path, tmp_path: Path):
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}) as gw:
        async with mcp_session(gw) as session:
            tools = (await session.list_tools()).tools
            names = {t.name for t in tools}
            # 23 native (+ 3 GUI tools = 26 when mounted)
            native = [t for t in tools if not t.name.startswith("gui.")]
            assert len(native) == 23, len(native)
            assert len(tools) in (23, 25, 26), len(tools)
            assert {
                "shell.exec",
                "job.start",
                "fs.undo",
                "mount.tools",
                "mount.call",
                "rules.list",
                "rules.read",
            } <= names
            for t in native:
                dumped = json.dumps(t.input_schema)
                assert "anyOf" not in dumped and "additionalProperties" not in dumped, t.name
            by_name = {t.name: t for t in native}
            assert (
                by_name["job.start"].input_schema["properties"]["output_schema"]["type"]
                == "object"
            )
            assert by_name["workflow.run"].input_schema["properties"]["args"]["type"] == "object"

            j = await call_tool_json(
                session, "job.start", {"agent": "shell", "prompt": "echo e2e-shell"}
            )
            assert j["ok"] and j["agent"] == "shell"
            w = await call_tool_json(session, "job.wait", {"job_ids": [j["job_id"]], "timeout": 15})
            assert w["all_done"] and w["jobs"][0]["state"] == "done"
            assert "e2e-shell" in w["jobs"][0]["result"]

            denied = await call_tool_json(
                session, "job.start", {"agent": "shell", "prompt": "sudo ls"}
            )
            assert not denied["ok"] and denied["error_kind"] == "policy_denied"

            # tool count unchanged after starting a builtin shell job; native stays == 23
            tools_after = (await session.list_tools()).tools
            native_after = [t for t in tools_after if not t.name.startswith("gui.")]
            assert len(native_after) == 23
            assert len(tools_after) == len(tools)


@pytest.mark.asyncio
async def test_gui_task_lifecycle_over_stateless_http(dg_home: Path):
    cfg = {
        "mounts": {
            "gui": {
                "command": sys.executable,
                "args": [str(FAKE_MCP_SERVER)],
                "env": {"FAKE_GUI": "1"},
                "tools": ["js", "js_reset"],
                "resetTool": "js_reset",
                "idleResetSeconds": 2,
                "taskIdleResetSeconds": 2,
            }
        }
    }
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}, config_extra=cfg) as gw:
        async with mcp_session(gw) as first, mcp_session(gw) as second:
            await wait_mount(first, "gui", "connected")
            a = (await call_tool_json(first, "gui.session_begin", {}))["gui_session_id"]
            assert (await second.call_tool("gui.js_reset", {})).is_error
            assert (await call_tool_json(first, "gui.js", {"code": "test", "gui_session_id": a}))[
                "code"
            ] == "test"
            assert (await call_tool_json(first, "gui.js_reset", {"gui_session_id": a}))["reset"]
            b = (await call_tool_json(second, "gui.session_begin", {}))["gui_session_id"]
            assert b != a
            assert (await first.call_tool("gui.js_reset", {"gui_session_id": a})).is_error
            assert (await call_tool_json(second, "gui.js", {"code": "next", "gui_session_id": b}))[
                "code"
            ] == "next"
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                info = await call_tool_json(second, "device.info", {})
                if info["mounts"][0]["sessionState"] == "released":
                    break
                await asyncio.sleep(0.1)
            else:
                pytest.fail("idle session did not release")
            assert (
                await first.call_tool("gui.js", {"gui_session_id": b, "code": "stale"})
            ).is_error
            assert (await call_tool_json(first, "gui.js", {"code": "legacy"}))["code"] == "legacy"
            assert (await call_tool_json(first, "gui.js_reset", {}))["reset"]
