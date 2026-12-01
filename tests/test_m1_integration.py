"""M1-5 integration: real server (DG_HOME=tmp, DG_AUTH=disable) exposes shell/fs tools.

One server, all calls through the MCP client: tool registration + annotations,
policy deny/rewrite end-to-end, roots enforcement, and audit lines (401
protection itself is covered by the M0 OAuth tests on the same middleware).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_integration import _close_mcp, _mcp_session, running_gateway

M1_TOOLS = {"shell.exec", "fs.read", "fs.write", "fs.list", "fs.search"}


def _audit_lines(home: Path) -> list[dict]:
    return [
        json.loads(line)
        for f in sorted((home / "audit").glob("*.jsonl"))
        for line in f.read_text(encoding="utf-8").splitlines()
    ]


@pytest.mark.asyncio
async def test_m1_tools_end_to_end(dg_home: Path, tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with running_gateway(
        dg_home,
        env_extra={"DG_AUTH": "disable"},
        config_extra={"roots": [str(workspace)]},
    ) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert {"device.info"} | M1_TOOLS <= set(tools)
            assert tools["shell.exec"].annotations.destructive_hint is True
            assert tools["fs.write"].annotations.destructive_hint is True
            assert tools["fs.read"].annotations.read_only_hint is True
            assert tools["fs.search"].annotations.read_only_hint is True

            async def call(tool: str, args: dict) -> dict:
                result = await session.call_tool(tool, args)
                assert not result.is_error, result
                return json.loads(result.content[0].text)

            # shell.exec: normal run, timeout, deny, rewrite
            p = await call("shell.exec", {"cmd": "echo hi | tr a-z A-Z"})
            assert p["ok"] and p["stdout"] == "HI\n" and p["exit_code"] == 0

            p = await call("shell.exec", {"cmd": "sleep 5", "timeout": 1})
            assert p["ok"] and p["timed_out"] and p["exit_code"] is None

            p = await call("shell.exec", {"cmd": "sudo ls"})
            assert not p["ok"]
            assert p["error"] == "denied by policy"
            assert "sudo" in p["reason"] and p["hint"]

            victim = workspace / "victim.txt"
            victim.write_text("x")
            p = await call("shell.exec", {"cmd": f"rm {victim}"})
            assert p["ok"] and "trash" in p["policy_note"]
            assert not victim.exists()

            # fs round trip inside roots (write auto-creates parents)
            target = str(workspace / "sub/dir/a.txt")
            p = await call("fs.write", {"path": target, "content": "hello"})
            assert p["ok"] and p["bytes_written"] == 5
            assert (workspace / "sub/dir/a.txt").read_text() == "hello"

            p = await call("fs.read", {"path": target})
            assert p["ok"] and p["content"] == "hello"

            (workspace / "findme.txt").write_text("needle here\n")
            p = await call("fs.list", {"path": str(workspace)})
            names = {e["name"] for e in p["entries"]}
            assert {"sub", "findme.txt"} <= names and "victim.txt" not in names

            p = await call("fs.search", {"query": "needle", "path": str(workspace)})
            assert p["ok"] and p["count"] == 1

            # roots escape
            p = await call("fs.read", {"path": "/etc/passwd"})
            assert not p["ok"] and "outside allowed roots" in p["error"]
            p = await call("fs.write", {"path": "/tmp/dg-escape.txt", "content": "x"})
            assert not p["ok"] and "outside allowed roots" in p["error"]
            assert not Path("/tmp/dg-escape.txt").exists()
        finally:
            await _close_mcp(client, streams_cm, session)

    # M1-5: every call audited; shell.exec keeps the no-full-command default (S2-7)
    lines = _audit_lines(dg_home)
    audited = {e["tool"] for e in lines}
    assert {"shell.exec", "fs.write", "fs.read", "fs.list", "fs.search"} <= audited
    assert all(e["ok"] is True for e in lines if e["tool"] == "fs.write")
    shell_lines = [e for e in lines if e["tool"] == "shell.exec"]
    summarized = [str(e["args"]["cmd"]) for e in shell_lines]
    assert all(s.startswith("<") and s.endswith("words>") for s in summarized)
