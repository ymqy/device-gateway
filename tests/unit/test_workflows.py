"""L4 deterministic workflow engine: AST sandbox, parallel/pipeline, schema repair, resume."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from device_gateway.core.config import Config
from device_gateway.core.db import GatewayDB
from device_gateway.orchestration.jobs import JobManager
from device_gateway.orchestration.workflows import WorkflowManager
from helpers import git_init_repo


def _fake_codex(bin_dir: Path, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "codex"
    exe.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    exe.chmod(0o755)


@pytest.fixture
def wf_env(dg_home):
    db = GatewayDB(dg_home / "gateway.db")
    cfg = Config(agents={"echo": "sh -c 'printf %s {prompt}'"})
    jm = JobManager(cfg, db=db)
    jm.start_worker()
    wm = WorkflowManager(cfg, db, jm)
    yield cfg, db, jm, wm
    jm.close()
    db.close()


@pytest.mark.parametrize(
    "bad_script",
    [
        "import os\nreturn 1",
        "from pathlib import Path\nreturn 1",
        "open('/etc/passwd')",
        "return args.__class__",
        "x = 1\ndef _secret(): return x\nreturn 1",
        "class Hack:\n  pass\nreturn 1",
    ],
)
async def test_ast_sandbox_rejects_unsafe_constructs(wf_env, bad_script):
    _, _, _, wm = wf_env
    res = await wm.run(script=bad_script)
    assert res["ok"] is False and "invalid workflow script" in res["error"]


async def test_readonly_blocks_shell_and_workspace_write(wf_env):
    _, _, _, wm = wf_env
    r1 = await wm.run(script="return await shell('echo hi')", mode="read_only", wait_seconds=10)
    assert r1["state"] == "failed" and "workspace_write" in r1["error"]

    r2 = await wm.run(
        script="return await agent('hi', target='echo', mode='workspace_write')",
        mode="read_only",
        wait_seconds=10,
    )
    assert r2["state"] == "failed" and "read_only workflow" in r2["error"]


async def test_parallel_pipeline_phase_and_named_file(wf_env, dg_home):
    _, _, _, wm = wf_env
    wf_file = dg_home / "workflows" / "fanout.py"
    wf_file.parent.mkdir(parents=True, exist_ok=True)
    wf_file.write_text(
        """
async def step_one(item, idx):
    return await agent(f"S1:{item}:{idx}", target="echo")

async def step_two(val):
    return val + "->S2"

res = await phase("main", lambda: pipeline(args["items"], step_one, step_two, concurrency=2))
log("finished", len(res))
return [r["value"] for r in res]
""",
        encoding="utf-8",
    )

    out = await wm.run(name="fanout", args={"items": ["a", "b"]}, wait_seconds=15)
    assert out["ok"] and out["state"] == "completed"
    assert out["result"] == ["S1:a:0->S2", "S1:b:1->S2"]
    kinds = [e["kind"] for e in out["events"]]
    assert "phase_start" in kinds and "phase_end" in kinds and "log" in kinds


async def test_schema_self_repair_via_readonly_resume(dg_home, tmp_path, monkeypatch):
    fake_bin = tmp_path / "fakebin"
    _fake_codex(
        fake_bin,
        """
import json, os, pathlib, sys
args = sys.argv[1:]
out_idx = args.index('-o') + 1
is_res = 'resume' in args
print(json.dumps({'type': 'thread.started', 'thread_id': 'rep-1'}))
pathlib.Path(args[out_idx]).write_text('{"n": 7}' if is_res else 'not valid json')
""",
    )
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    db = GatewayDB(dg_home / "gateway.db")
    cfg = Config()
    jm = JobManager(cfg, db=db)
    jm.start_worker()
    wm = WorkflowManager(cfg, db, jm)
    try:
        script = """
data = await agent(
    "give json",
    target="codex",
    mode="read_only",
    schema={"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}},
)
return data
"""
        res = await wm.run(script=script, mode="read_only", wait_seconds=15)
        assert res["ok"] and res["state"] == "completed" and res["result"] == {"n": 7}
    finally:
        await wm.close()
        jm.close()
        db.close()


async def test_resume_skips_completed_steps_and_cancel(dg_home, tmp_path):
    counter = tmp_path / "count.txt"
    db = GatewayDB(dg_home / "gateway.db")
    cfg = Config(agents={"rec": f"sh -c 'printf 1 >> {counter}; printf %s {{prompt}}'"})
    jm = JobManager(cfg, db=db)
    jm.start_worker()
    wm = WorkflowManager(cfg, db, jm)
    try:
        script = """
first = await agent("step0", target="rec")
if not args.get("fixed"):
    raise RuntimeError("transient step1 boom")
second = await agent("step1:" + first, target="echo")
return second
"""
        cfg.agents["echo"] = "sh -c 'printf %s {prompt}'"
        r1 = await wm.run(script=script, args={"fixed": False}, wait_seconds=15)
        assert r1["state"] == "failed" and counter.read_text() == "1"

        db.update_workflow_run(r1["workflow_id"], args_json=json.dumps({"fixed": True}))
        r2 = await wm.run(resume_id=r1["workflow_id"], wait_seconds=15)
        assert r2["ok"] and r2["state"] == "completed"
        assert r2["result"] == "step1:step0"
        assert counter.read_text() == "1"  # step0 loaded from cache, never re-ran!

        cfg.agents["sleeper"] = "sh -c 'sleep 30 # {prompt}'"
        r3 = await wm.run(script="return await agent('x', target='sleeper')", wait_seconds=0.1)
        assert r3["state"] == "running"
        await asyncio.sleep(0.1)
        c = await wm.cancel(r3["workflow_id"])
        assert c["state"] == "cancelled"
        listed = await wm.status()
        assert any(w["id"] == r3["workflow_id"] for w in listed["workflows"])
    finally:
        await wm.close()
        jm.close()
        db.close()


async def test_named_workspace_worktree_reused_across_steps(dg_home, tmp_path):
    repo = git_init_repo(tmp_path / "repo", filename="f.txt", content="v0\n")

    db = GatewayDB(dg_home / "gateway.db")
    cfg = Config(agents={"a": "sh -c 'printf + >> f.txt && cat f.txt # {prompt}'"})
    jm = JobManager(cfg, db=db)
    jm.start_worker()
    wm = WorkflowManager(cfg, db, jm)
    try:
        script = """
r1 = await agent("p1", target="a", workspace="shared")
r2 = await shell("cat f.txt", workspace="shared")
return {"r1": r1, "r2": r2["stdout"]}
"""
        res = await wm.run(script=script, cwd=str(repo), mode="workspace_write", wait_seconds=15)
        assert res["state"] == "completed"
        assert res["result"]["r1"] == "v0\n+" and res["result"]["r2"] == "v0\n+"
        assert (repo / "f.txt").read_text() == "v0\n"
    finally:
        await wm.close()
        jm.close()
        db.close()


# --- Enhancement 2: reasoning effort forwarding -------------------------------------

async def test_workflow_agent_effort_high_forwarded(dg_home, tmp_path, monkeypatch):
    arg_log = tmp_path / "argv.json"
    _fake_codex(
        tmp_path / "fakebin",
        f"""
import json, os, pathlib, sys
p = {str(arg_log)!r}
prev = json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).exists() else []
prev.append(sys.argv[1:])
pathlib.Path(p).write_text(json.dumps(prev))
out_idx = sys.argv[1:].index('-o') + 1
pathlib.Path(sys.argv[1:][out_idx]).write_text('ok')
print(json.dumps({{'type': 'thread.started', 'thread_id': 'wf-t'}}))
""",
    )
    monkeypatch.setenv("PATH", f"{tmp_path / 'fakebin'}{os.pathsep}{os.environ.get('PATH', '')}")
    db = GatewayDB(dg_home / "gateway.db")
    cfg = Config()
    jm = JobManager(cfg, db=db)
    jm.start_worker()
    wm = WorkflowManager(cfg, db, jm)
    try:
        script = """
res = await agent("hi", target="codex", effort="max")
return res
"""
        out = await wm.run(script=script, mode="read_only", wait_seconds=15)
        assert out["ok"] and out["state"] == "completed"
        calls = json.loads(arg_log.read_text())
        argv = calls[0]
        assert "-c" in argv and 'model_reasoning_effort="max"' in argv
    finally:
        await wm.close()
        jm.close()
        db.close()


async def test_workflow_agent_invalid_effort_rejected(dg_home, wf_env):
    _, _, _, wm = wf_env
    res = await wm.run(
        script="return await agent('hi', target='echo', effort='bad value!')", wait_seconds=10
    )
    assert res["state"] == "failed" and "effort" in res["error"]
