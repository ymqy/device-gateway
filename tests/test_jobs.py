"""M2-1/2/3/4 unit tests: job state machine, queueing, cancel, restart recovery.

Fake agents are plain shell templates (`sh -c 'sleep {prompt}'`, `echo`,
`/bin/false`) injected through Config.agents - no opencode/codex needed. The
worker thread is not started; tests call manager.tick() manually for
deterministic reaping/dispatch. DG_HOME is isolated by the autouse fixture.
"""

from __future__ import annotations

import os
import shutil
import signal
import time

import pytest

from device_gateway.config import Config, JobsConfig
from device_gateway.providers.jobs import JobManager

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
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} never reached {want} within {timeout}s: {st}")


def _pgid_gone(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False  # zombie members still hold the pgid until reaped (macOS)
    return False


def test_start_done_with_output_and_cursor(dg_home):
    m = make_manager(echo="echo {prompt}")
    r = m.start("echo", "hello world")
    assert r["ok"] and r["state"] == "running"
    assert os.path.isfile(r["log_path"])

    st = m.status(r["job_id"])
    assert st["state"] == "running" and st["next_check_seconds"] == 20

    st = wait_state(m, r["job_id"], "done")
    assert st["exit_code"] == 0 and st["next_check_seconds"] == 0
    assert "hello world" in st["new_output"]

    # cursor semantics: second call with next_cursor returns only the remainder
    st2 = m.status(r["job_id"], cursor=st["next_cursor"])
    assert st2["new_output"] == "" and st2["next_cursor"] == st["next_cursor"]
    st3 = m.status(r["job_id"], cursor=6)
    assert st3["new_output"] == "world\n"

    out = m.output(r["job_id"])
    assert out["ok"] and out["output"] == "hello world\n" and out["eof"] is True
    m.close()


def test_failed_nonzero_exit(dg_home):
    m = make_manager(falsy="false {prompt}")  # /usr/bin/false on macOS
    r = m.start("falsy", "x")
    st = wait_state(m, r["job_id"], "failed")
    assert st["exit_code"] == 1
    m.close()


def test_cancel_running_kills_process_group(dg_home):
    m = make_manager(sleep=SLEEPER)
    r = m.start("sleep", "30")
    pid = m._store.get(r["job_id"])["pid"]
    assert not _pgid_gone(pid)

    c = m.cancel(r["job_id"])
    assert c["ok"] and c["state"] == "cancelled"
    deadline = time.time() + 10
    while time.time() < deadline:
        m.tick()  # reaps the zombie, then the pgid probe answers ESRCH
        if _pgid_gone(pid):
            break
        time.sleep(0.1)
    assert _pgid_gone(pid), "process group still alive after cancel"

    st = m.status(r["job_id"])
    assert st["state"] == "cancelled" and "exit_code" not in st
    # cancelling a terminal job is a no-op, not an error
    assert m.cancel(r["job_id"])["state"] == "cancelled"
    m.close()


def test_concurrency_limit_queues_third(dg_home):
    m = make_manager(max_concurrent=2, sleep=SLEEPER)
    a = m.start("sleep", "0.3")
    b = m.start("sleep", "0.3")
    c = m.start("sleep", "0.3")
    assert a["state"] == b["state"] == "running"
    assert c["ok"] and c["state"] == "queued" and c["queued_behind"] == 2  # behind the 2 running
    assert "concurrency limit" in c["reason"]

    wait_state(m, c["job_id"], "running")  # dispatched once slots free
    for jid in (a["job_id"], b["job_id"], c["job_id"]):
        assert wait_state(m, jid, "done")["exit_code"] == 0
    m.close()


def test_cancel_queued_job(dg_home):
    m = make_manager(max_concurrent=1, sleep=SLEEPER)
    a = m.start("sleep", "0.5")
    b = m.start("sleep", "30")
    assert b["state"] == "queued"
    assert m.cancel(b["job_id"])["state"] == "cancelled"
    assert wait_state(m, a["job_id"], "done")["exit_code"] == 0
    assert m.status(b["job_id"])["state"] == "cancelled"
    m.close()


def test_restart_recovery_alive_finished_and_lost(dg_home):
    # (a) job finished while the gateway was down -> exit file recovers done/failed
    m1 = make_manager(sleep=SLEEPER, falsy="false {prompt}")
    a = m1.start("sleep", "0.2")
    b = m1.start("falsy", "x")
    m1.close()  # simulate gateway exit without reaping
    time.sleep(0.6)

    m2 = make_manager(sleep=SLEEPER, falsy="false {prompt}")
    counts = m2.recover()
    assert counts["finished"] == 2
    assert m2.status(a["job_id"])["state"] == "done"
    assert m2.status(a["job_id"])["exit_code"] == 0
    assert m2.status(b["job_id"])["state"] == "failed"
    assert m2.status(b["job_id"])["exit_code"] == 1

    # (b) process still alive -> stays running; killed without exit record -> failed
    c = m2.start("sleep", "30")
    assert m2.status(c["job_id"])["state"] == "running"
    pid = m2._store.get(c["job_id"])["pid"]
    proc = m2._procs[c["job_id"]]
    m2.close()  # gateway dies again while the job runs
    os.killpg(pid, signal.SIGKILL)  # something external kills it
    time.sleep(0.3)
    while proc.poll() is None:  # reap the zombie (a real gateway exit reparents+reaps)
        time.sleep(0.1)

    m3 = make_manager(sleep=SLEEPER, falsy="/bin/false {prompt}")
    counts = m3.recover()
    assert counts["lost"] == 1
    st = m3.status(c["job_id"])
    assert st["state"] == "failed" and "disappeared" in st["error"]
    m3.close()


def test_restart_requeues_queued_jobs(dg_home):
    m1 = make_manager(max_concurrent=1, sleep=SLEEPER)
    a = m1.start("sleep", "0.3")
    b = m1.start("sleep", "0.3")
    assert a["state"] == "running" and b["state"] == "queued"
    m1.close()

    m2 = make_manager(max_concurrent=1, sleep=SLEEPER)
    m2.recover()  # queued rows stay queued and are re-dispatched by the worker
    for jid in (a["job_id"], b["job_id"]):
        assert wait_state(m2, jid, "done")["exit_code"] == 0
    m2.close()


def test_status_output_unknown_job(dg_home):
    m = make_manager(echo="echo {prompt}")
    assert m.status("nope")["ok"] is False
    assert m.output("nope")["ok"] is False
    assert m.cancel("nope")["ok"] is False
    m.close()


def test_start_structured_errors(dg_home):
    m = make_manager(bad="echo no placeholder here", echo="echo {prompt}")
    r = m.start("nope", "x")
    assert not r["ok"] and "opencode" in r["available_agents"]

    r = m.start("bad", "x")
    assert not r["ok"] and "{prompt}" in r["error"]

    r = m.start("echo", "   ")
    assert not r["ok"]

    r = m.start("echo", "x", cwd="/nonexistent-dg-dir")
    assert not r["ok"] and "cwd" in r["error"]
    m.close()


@pytest.mark.skipif(shutil.which("claude") is not None, reason="claude is installed")
def test_missing_cli_structured_error(dg_home):
    m = make_manager()  # built-in defaults, incl. claude
    r = m.start("claude", "hi")
    assert not r["ok"] and "claude" in r["error"] and "not found" in r["error"]
    assert "agents.claude" in r["hint"]
    m.close()


def test_list_jobs(dg_home):
    m = make_manager(echo="echo {prompt}")
    r = m.start("echo", "list me")
    wait_state(m, r["job_id"], "done")
    lst = m.list(limit=5)
    assert lst["ok"] and lst["jobs"][0]["id"] == r["job_id"]
    assert lst["jobs"][0]["state"] == "done" and "list me" in lst["jobs"][0]["prompt_preview"]
    m.close()
