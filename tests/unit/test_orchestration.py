"""L1-L3 orchestration tests: state machine, recovery, structured CLIs, resume, worktree, wait."""

from __future__ import annotations

import json
import os
import shutil
import signal
import time
from pathlib import Path

import pytest

from device_gateway.core.config import Config, JobsConfig
from device_gateway.orchestration.jobs import JobManager
from helpers import git_init_repo

SLEEPER = "sh -c 'sleep {prompt}'"


def make_manager(*, max_concurrent: int = 2, **agents: str) -> JobManager:
    cfg = Config(agents=agents, jobs=JobsConfig(maxConcurrent=max_concurrent))
    return JobManager(cfg)


def wait_state(m: JobManager, job_id: str, *want: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    st: dict = {}
    while time.time() < deadline:
        m.tick()
        st = m.status(job_id)
        if st.get("state") in want:
            return st
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} never reached {want} within {timeout}s: {st}")


def _pgid_gone(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _install_fake_bin(bin_dir: Path, name: str, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / name
    exe.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    exe.chmod(0o755)
    return exe


def test_start_done_cursor_and_nonzero_exit(dg_home):
    m = make_manager(echo="echo {prompt}", falsy="false {prompt}")
    r = m.start("echo", "hello world")
    assert r["ok"] and r["state"] == "running" and os.path.isfile(r["log_path"])

    st = wait_state(m, r["job_id"], "done")
    assert st["exit_code"] == 0 and st["next_check_seconds"] == 0
    assert "hello world" in st["new_output"]
    assert m.status(r["job_id"], cursor=6)["new_output"] == "world\n"
    out = m.output(r["job_id"])
    assert out["ok"] and out["output"] == "hello world\n" and out["eof"] is True

    f = m.start("falsy", "x")
    assert wait_state(m, f["job_id"], "failed")["exit_code"] == 1
    m.close()


def test_cancel_concurrency_and_restart_recovery(dg_home):
    m = make_manager(max_concurrent=1, sleep=SLEEPER, echo="echo {prompt}")
    r = m.start("sleep", "30")
    q = m.start("echo", "after-cancel")
    assert q["state"] == "queued" and q["queued_behind"] == 1
    pid = m._db.get_job(r["job_id"])["pid"]
    assert not _pgid_gone(pid)

    assert m.cancel(r["job_id"])["state"] == "cancelled"
    assert _pgid_gone(pid)
    assert "after-cancel" in wait_state(m, q["job_id"], "done")["new_output"]
    m.close()

    m1 = make_manager(max_concurrent=1, sleep=SLEEPER)
    a = m1.start("sleep", "0.2")
    b = m1.start("sleep", "0.2")
    m1.close()
    time.sleep(0.35)

    m2 = make_manager(max_concurrent=1, sleep=SLEEPER)
    counts = m2.recover()
    assert counts["finished"] >= 1
    assert wait_state(m2, b["job_id"], "done")["exit_code"] == 0
    assert wait_state(m2, a["job_id"], "done")["exit_code"] == 0

    c = m2.start("sleep", "30")
    pid_c = m2._db.get_job(c["job_id"])["pid"]
    proc_c = m2._procs[c["job_id"]]
    m2.close()
    os.killpg(pid_c, signal.SIGKILL)
    while proc_c.poll() is None:
        time.sleep(0.05)

    m3 = make_manager(sleep=SLEEPER)
    assert m3.recover()["lost"] == 1
    assert "disappeared" in m3.status(c["job_id"])["error"]
    m3.close()


def test_start_structured_errors(dg_home):
    m = make_manager(bad="echo no placeholder", echo="echo {prompt}")
    assert not m.start("nope", "x")["ok"]
    assert "{prompt}" in m.start("bad", "x")["error"]
    assert not m.start("echo", "   ")["ok"]
    assert "cwd" in m.start("echo", "x", cwd="/nonexistent-dg-dir")["error"]
    assert not m.wait([])["ok"]
    assert not m.wait(["unknown-id"])["ok"]
    m.close()


@pytest.mark.parametrize(
    ("cli", "script_body", "expected_sid", "expected_result", "resume_flag"),
    [
        (
            "codex",
            """
import json, sys, pathlib
args = sys.argv[1:]
pathlib.Path(os.environ['ARG_LOG']).write_text(json.dumps(args)) if False else None
import os
p = os.environ['ARG_LOG']
prev = json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).exists() else []
prev.append(args)
pathlib.Path(p).write_text(json.dumps(prev))
out_idx = args.index('-o') + 1
is_res = 'resume' in args
print(json.dumps({'type': 'thread.started', 'thread_id': 'codex-th-1'}))
pathlib.Path(args[out_idx]).write_text('resumed codex' if is_res else 'clean codex')
""",
            "codex-th-1",
            "resumed codex",
            "resume",
        ),
        (
            "opencode",
            """
import json, os, pathlib, sys
args = sys.argv[1:]
p = os.environ['ARG_LOG']
prev = json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).exists() else []
prev.append(args)
pathlib.Path(p).write_text(json.dumps(prev))
is_res = '-s' in args
print(json.dumps({'type': 'step', 'sessionID': 'oc-s-9'}))
print(json.dumps({'type': 'text', 'part': {'text': 'resumed oc' if is_res else 'clean oc'}}))
""",
            "oc-s-9",
            "resumed oc",
            "-s",
        ),
        (
            "claude",
            """
import json, os, pathlib, sys
args = sys.argv[1:]
p = os.environ['ARG_LOG']
prev = json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).exists() else []
prev.append(args)
pathlib.Path(p).write_text(json.dumps(prev))
is_res = '--resume' in args
print(json.dumps({'session_id': 'cl-s-7', 'result': 'resumed cl' if is_res else 'clean cl'}))
""",
            "cl-s-7",
            "resumed cl",
            "--resume",
        ),
    ],
)
def test_native_cli_adapters_extract_session_and_resume(
    dg_home, tmp_path, monkeypatch, cli, script_body, expected_sid, expected_result, resume_flag
):
    fake_bin = tmp_path / "fakebin"
    _install_fake_bin(fake_bin, cli, script_body)
    arg_log = tmp_path / f"{cli}_argv.json"
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("ARG_LOG", str(arg_log))

    m = JobManager(Config())
    r1 = m.start(cli, "inspect bugs", mode="read_only")
    assert r1["ok"] and r1["mode"] == "read_only"
    w1 = m.wait([r1["job_id"]], timeout=10)
    assert w1["all_done"] and w1["jobs"][0]["session_id"] == expected_sid

    esc = m.start(prompt="now write", resume_job_id=r1["job_id"], mode="workspace_write")
    assert not esc["ok"] and "escalate" in esc["error"]

    r2 = m.start(prompt="say more", resume_job_id=r1["job_id"])
    assert r2["ok"] and r2["mode"] == "read_only"
    w2 = m.wait([r2["job_id"]], timeout=10)
    assert w2["all_done"] and w2["jobs"][0]["result"] == expected_result

    calls = json.loads(arg_log.read_text())
    assert len(calls) == 2 and resume_flag in calls[1]
    assert expected_sid in calls[1]
    m.close()


def test_profiles_idempotency_and_batch_wait(dg_home, tmp_path, monkeypatch):
    fake_bin = tmp_path / "fakebin"
    _install_fake_bin(
        fake_bin,
        "codex",
        """
import json, pathlib, sys, time
args = sys.argv[1:]
time.sleep(0.1)
out_idx = args.index('-o') + 1
print(json.dumps({'type': 'thread.started', 'thread_id': 'p-sid'}))
pathlib.Path(args[out_idx]).write_text('PROFILE:' + args[-1].splitlines()[0])
""",
    )
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    (dg_home / "agents").mkdir(parents=True, exist_ok=True)
    (dg_home / "agents" / "reviewer.md").write_text(
        "---\nname: reviewer\nagent: codex\nmode: read_only\nmodel: o3\n---\nGLOBAL RULE\n",
        encoding="utf-8",
    )
    proj = tmp_path / "proj"
    (proj / ".agents").mkdir(parents=True)
    (proj / ".agents" / "reviewer.md").write_text(
        "---\nname: reviewer\nagent: codex\nmode: read_only\n---\nLOCAL RULE\n",
        encoding="utf-8",
    )

    m = JobManager(Config())
    a = m.start("reviewer", "check auth.py", cwd=str(proj), request_id="req-1")
    dup = m.start("reviewer", "check auth.py", cwd=str(proj), request_id="req-1")
    assert dup["deduplicated"] is True and dup["job_id"] == a["job_id"]
    conflict = m.start("reviewer", "other prompt", cwd=str(proj), request_id="req-1")
    assert not conflict["ok"] and "conflicts" in conflict["error"]

    b = m.start("codex", "second task", cwd=str(proj))
    w = m.wait([a["job_id"], b["job_id"]], timeout=10)
    assert w["all_done"] and not w["timed_out"]
    by_id = {j["job_id"]: j for j in w["jobs"]}
    assert by_id[a["job_id"]]["profile"] == "reviewer"
    assert "LOCAL RULE" in by_id[a["job_id"]]["result"]
    assert by_id[b["job_id"]]["session_id"] == "p-sid"
    m.close()


def test_git_worktree_isolation_keeps_main_checkout_clean(dg_home, tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git required")
    repo = git_init_repo(tmp_path / "repo")

    m = make_manager(writer="sh -c 'printf wt >> app.txt && printf {prompt}'")
    ro_err = m.start("writer", "hi", cwd=str(repo), mode="read_only", worktree=True)
    assert not ro_err["ok"]

    r = m.start("writer", "done", cwd=str(repo), worktree=True)
    assert r["ok"] and r["branch"] == f"dg/{r['job_id']}"
    wt_dir = Path(r["worktree_path"])
    assert wt_dir.is_dir()

    w = m.wait([r["job_id"]], timeout=10)
    assert w["all_done"] and w["jobs"][0]["state"] == "done"
    assert (wt_dir / "app.txt").read_text() == "main\nwt"
    assert (repo / "app.txt").read_text() == "main\n"
    m.close()
