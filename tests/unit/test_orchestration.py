"""L1-L3 orchestration tests: state machine, recovery, structured CLIs, resume, worktree, wait."""

from __future__ import annotations

import json
import os
import shlex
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

# --- Enhancement 1: built-in policy-gated async shell (agent='shell') ---------------

def test_builtin_shell_async_success_and_wait(dg_home):
    m = make_manager()  # no 'shell' in agents -> builtin
    r = m.start("shell", "echo hello-shell && echo second")
    assert r["ok"] and r["agent"] == "shell" and r["mode"] == "workspace_write"
    w = m.wait([r["job_id"]], timeout=10)
    assert w["all_done"]
    job = w["jobs"][0]
    assert job["state"] == "done" and job["exit_code"] == 0
    assert job["result"] == "hello-shell\nsecond"
    m.close()


def test_builtin_shell_sudo_policy_denied(dg_home):
    m = make_manager()
    r = m.start("shell", "sudo rm -rf /tmp/whatever")
    assert not r["ok"] and r["error"] == "denied by policy"
    assert r["error_kind"] == "policy_denied"
    assert r["rule"] == "sudo" and r["reason"] and r["hint"]
    assert m.list()["jobs"] == []  # nothing persisted
    m.close()


def test_builtin_shell_read_only_rejected(dg_home):
    m = make_manager()
    r = m.start("shell", "echo hi", mode="read_only")
    assert not r["ok"] and r["error"] == "agent='shell' cannot run in read_only mode"
    assert r["error_kind"] == "invalid_request"
    assert r["hint"] == "omit mode or use mode='workspace_write'."
    assert m.list()["jobs"] == []
    m.close()


def test_builtin_shell_rm_routed_via_shim_to_trash(dg_home, tmp_path, monkeypatch):
    fake_bin = tmp_path / "fakebin"
    trash_log = tmp_path / "trash_called.log"
    body = (
        "import pathlib,sys\n"
        f"pathlib.Path({str(trash_log)!r}).open('a').write(' '.join(sys.argv[1:])+'\\n')\n"
    )
    _install_fake_bin(fake_bin, "trash", body)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    ws = tmp_path / "ws"
    ws.mkdir()
    victim = ws / "victim.txt"
    victim.write_text("x", encoding="utf-8")
    home_trash = Path.home() / ".Trash"
    before = sorted(home_trash.glob("*")) if home_trash.is_dir() else []

    m = make_manager()
    r = m.start("shell", f"rm {victim}", cwd=str(ws))
    w = m.wait([r["job_id"]], timeout=10)
    assert w["all_done"] and w["jobs"][0]["state"] == "done"
    # routed to fake trash on PATH; file not deleted; user ~/.Trash untouched
    assert trash_log.exists() and str(victim) in trash_log.read_text()
    assert victim.exists()
    after = sorted(home_trash.glob("*")) if home_trash.is_dir() else []
    assert before == after
    m.close()


# --- Enhancement 2: model-native reasoning effort passthrough + profile args ----------

def test_effort_invalid_value_rejected(dg_home, tmp_path, monkeypatch):
    fake_bin = tmp_path / "fakebin"
    _install_fake_bin(
        fake_bin,
        "opencode",
        "import json\nprint(json.dumps({'type':'text','sessionID':'oc-1','part':{'text':'ok'}}))\n",
    )
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    m = make_manager(echo="echo {prompt}")
    for bad in ("", "bad value!", "a#b", "x" * 40):
        r = m.start("echo", "x", effort=bad)
        assert not r["ok"] and r["error_kind"] == "invalid_request", bad

    # Arbitrary model-native effort/variant/budget values are accepted
    ok_ids = []
    for native in ("ultra", "max", "persistent", "thinking", "minimal", "16000"):
        r = m.start("echo", "x", effort=native)
        assert r["ok"] and r["effort"] == native, (native, r)
        ok_ids.append(r["job_id"])
    m.wait(ok_ids, timeout=10)

    # Built-in shell rejects effort upfront
    sh_err = m.start("shell", "echo hi", effort="high")
    assert not sh_err["ok"] and sh_err["error_kind"] == "invalid_request"

    # Native opencode requires explicit `model` when `effort` is passed
    oc_err = m.start("opencode", "x", effort="high")
    assert not oc_err["ok"] and oc_err["error_kind"] == "invalid_request"
    assert "model" in oc_err["hint"]

    oc_ok = m.start("opencode", "x", model="openai/gpt-6-luna", effort="max")
    assert oc_ok["ok"] and oc_ok["model"] == "openai/gpt-6-luna" and oc_ok["effort"] == "max"
    m.wait([oc_ok["job_id"]], timeout=10)
    m.close()


def test_effort_profile_parsing_and_resume_inheritance(dg_home, tmp_path, monkeypatch):
    from device_gateway.orchestration import adapters as profiles

    proj = tmp_path / "proj"
    (proj / ".agents").mkdir(parents=True)
    (proj / ".agents" / "rev.md").write_text(
        "---\nname: rev\nagent: codex\nmodel: gpt-6-luna\neffort: max\n"
        "args: -c 'model_reasoning_effort=\"persistent\"' -c 'model_verbosity=\"high\"'\n"
        "---\nRULE\n",
        encoding="utf-8",
    )
    (proj / ".agents" / "bad.md").write_text(
        "---\nname: bad\nagent: codex\neffort: bad value!\n---\nX\n", encoding="utf-8"
    )
    (proj / ".agents" / "unsafe.md").write_text(
        "---\nname: unsafe\nagent: codex\n"
        "args: --dangerously-bypass-approvals-and-sandbox\n---\nX\n",
        encoding="utf-8",
    )
    cfg = Config()
    scanned = {p.name: p for p in profiles.scan_profiles(cfg, str(proj))}
    assert scanned["rev"].effort == "max" and scanned["rev"].model == "gpt-6-luna"
    assert scanned["rev"].args == (
        "-c",
        'model_reasoning_effort="persistent"',
        "-c",
        'model_verbosity="high"',
    )
    assert scanned["rev"].args_error is None
    assert scanned["bad"].effort is None
    assert scanned["unsafe"].args_error is not None

    # `model`, `effort`, `args` surfaced in skill.list profiles payload (scans DG_HOME/agents)
    (dg_home / "agents").mkdir(parents=True, exist_ok=True)
    (dg_home / "agents" / "global_rev.md").write_text(
        "---\nname: global_rev\nagent: codex\nmodel: gpt-6-luna\neffort: max\n"
        "args: -c 'model_verbosity=\"high\"'\n---\nRULE\n",
        encoding="utf-8",
    )
    listed = {p["name"]: p for p in profiles.list_skills(cfg)["profiles"]}
    assert "effort" in listed["global_rev"] and listed["global_rev"]["model"] == "gpt-6-luna"
    assert listed["global_rev"]["args"] == ["-c", 'model_verbosity="high"']

    arg_log = tmp_path / "argv.json"
    fake_bin = tmp_path / "fakebin"
    _install_fake_bin(
        fake_bin,
        "codex",
        f"""import json, pathlib, sys
p = {str(arg_log)!r}
prev = json.loads(pathlib.Path(p).read_text()) if pathlib.Path(p).exists() else []
prev.append(sys.argv[1:])
pathlib.Path(p).write_text(json.dumps(prev))
print(json.dumps({{'type': 'thread.started', 'thread_id': 't-9'}}))
""",
    )
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    m = JobManager(cfg)
    unsafe_res = m.start("unsafe", "hi", cwd=str(proj))
    assert not unsafe_res["ok"] and unsafe_res["error_kind"] == "policy_denied"

    r1 = m.start("rev", "first", cwd=str(proj))
    assert r1["effort"] == "max" and r1["model"] == "gpt-6-luna"
    w1 = m.wait([r1["job_id"]], timeout=10)
    assert w1["jobs"][0]["effort"] == "max" and w1["jobs"][0]["model"] == "gpt-6-luna"
    assert m.status(r1["job_id"])["effort"] == "max"
    assert any(j["effort"] == "max" for j in m.list()["jobs"])
    # resume_job_id inherits parent effort, model, and extra_args; explicit effort overrides
    r2 = m.start(prompt="again", resume_job_id=r1["job_id"])
    assert r2["effort"] == "max" and r2["model"] == "gpt-6-luna"
    m.wait([r2["job_id"]], timeout=10)
    r3 = m.start(prompt="again", resume_job_id=r1["job_id"], effort="ultra")
    assert r3["effort"] == "ultra"
    m.wait([r3["job_id"]], timeout=10)
    calls = json.loads(arg_log.read_text())
    assert len(calls) == 3
    for argv in calls:
        assert 'model_reasoning_effort="persistent"' in argv
        assert 'model_verbosity="high"' in argv
    m.close()


def test_effort_request_id_conflict(dg_home, tmp_path, monkeypatch):
    fake_bin = tmp_path / "fakebin"
    _install_fake_bin(
        fake_bin,
        "codex",
        "import json,sys\nprint(json.dumps({'type':'thread.started','thread_id':'t'}))\n",
    )
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    m = JobManager(Config())
    m.start("codex", "p", effort="max", request_id="rid")
    assert m.start("codex", "p", effort="max", request_id="rid")["deduplicated"] is True
    conflict = m.start("codex", "p", effort="ultra", request_id="rid")
    assert not conflict["ok"] and "conflicts" in conflict["error"]
    m.close()


def test_effort_exact_argv_env_codex_claude_opencode(dg_home, tmp_path):
    from device_gateway.orchestration import adapters

    cfg = Config()
    base = {
        "id": "j",
        "prompt": "p",
        "mode": "workspace_write",
        "model": None,
        "output_schema": None,
    }

    cmd, _ = adapters.build_agent_command(
        cfg,
        {**base, "agent": "codex", "effort": "max", "extra_args": ["--fast"]},
    )
    argv = shlex.split(cmd)
    assert "-c" in argv and 'model_reasoning_effort="max"' in argv and "--fast" in argv

    # Claude receives model-native effort verbatim (no xhigh -> max silent rewrite)
    cmd, _ = adapters.build_agent_command(
        cfg, {**base, "agent": "claude", "effort": "xhigh", "extra_args": ["--bare"]}
    )
    argv = shlex.split(cmd)
    assert argv[argv.index("--effort") + 1] == "xhigh" and "--bare" in argv
    cmd, _ = adapters.build_agent_command(cfg, {**base, "agent": "claude", "effort": "max"})
    argv = shlex.split(cmd)
    assert argv[argv.index("--effort") + 1] == "max"

    cmd, env = adapters.build_agent_command(
        cfg,
        {
            **base,
            "agent": "opencode",
            "effort": "thinking",
            "model": "anthropic/claude",
            "extra_args": ["--thinking"],
        },
    )
    argv = shlex.split(cmd)
    assert argv[argv.index("-m") + 1] == "anthropic/claude#thinking"
    assert "--thinking" in argv
    assert env == {"DG_EFFORT": "thinking"}
    # model already has '#' -> left alone
    cmd, _ = adapters.build_agent_command(
        cfg, {**base, "agent": "opencode", "effort": "high", "model": "m#x"}
    )
    argv = shlex.split(cmd)
    assert argv[argv.index("-m") + 1] == "m#x"
    # custom template with and without {args} placeholder
    cmd, env = adapters.build_agent_command(
        Config(agents={"c": "echo {args} {prompt}"}),
        {**base, "agent": "c", "effort": "ultra", "extra_args": ["-v", "a b"]},
    )
    assert cmd == "echo -v 'a b' p"
    assert env["DG_EFFORT"] == "ultra" and env["DG_EXTRA_ARGS"] == "-v 'a b'"
    cmd, _ = adapters.build_agent_command(
        Config(agents={"c": "echo {prompt}"}),
        {**base, "agent": "c", "extra_args": ["--tail"]},
    )
    assert cmd == "echo p --tail"


# --- Enhancement 3: progress + error_kind -------------------------------------------

def test_in_flight_status_returns_distilled_progress(dg_home):
    m = make_manager(w="sh -c 'echo starting; sleep 1; echo done-line; sleep 0.3 # {prompt}'")
    m.start_worker()
    r = m.start("w", "x")
    deadline = time.time() + 10
    prog = None
    while time.time() < deadline:
        m.tick()
        st = m.status(r["job_id"])
        if st["state"] == "running" and st.get("progress"):
            prog = st["progress"]
            break
        time.sleep(0.05)
    assert prog and any("starting" in p for p in prog) and all(len(p) <= 80 for p in prog)
    m.wait([r["job_id"]], timeout=10)
    m.close()


def test_extract_job_progress_jsonl_and_text(dg_home, tmp_path):
    from device_gateway.orchestration import adapters

    cfg = Config()
    log = tmp_path / "j.log"
    events = [
        {"type": "item.completed", "item": {"type": "command_execution", "command": "ls -la"}},
        {"type": "item.completed", "item": {"type": "file_change", "path": "a.py"}},
        {"type": "item.completed", "item": {"type": "reasoning"}},
        {"type": "item.completed", "item": {"type": "mcp_tool_call", "name": "read"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "all done"}},
    ]
    log.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    row = {"agent": "codex", "log_path": str(log)}
    prog = adapters.extract_job_progress(cfg, row, max_items=10)
    assert "cmd: ls -la" in prog and "file_change" in prog and "reasoning" in prog
    assert "tool: read" in prog and "msg: all done" in prog
    # consecutive duplicates collapsed; stripped non-empty text lines; trailing max_items
    log.write_text("hello\nhello\nworld\n\n  spaced   line  \n", encoding="utf-8")
    prog = adapters.extract_job_progress(cfg, {"agent": "shell", "log_path": str(log)})
    assert prog == ["hello", "world", "spaced   line"]
    assert adapters.extract_job_progress(
        cfg, {"agent": "shell", "log_path": str(log)}, max_items=2
    ) == prog[-2:]


def test_error_kind_auth_required(dg_home, tmp_path):
    m = make_manager(echo="sh -c 'echo 401 Unauthorized - not logged in >&2; exit 1 # {prompt}'")
    r = m.start("echo", "x")
    st = wait_state(m, r["job_id"], "failed")
    assert st["error_kind"] == "auth_required"
    assert st["hint"].endswith(
        "authentication required on this Mac; re-login or try another agent."
    )
    assert st["error"]
    listed = m.list()["jobs"][0]
    assert listed["error_kind"] == "auth_required" and listed["hint"]
    m.close()


def test_error_kind_quota_exceeded(dg_home):
    m = make_manager(echo="sh -c 'echo 429 rate_limit exceeded >&2; exit 1 # {prompt}'")
    r = m.start("echo", "x")
    st = wait_state(m, r["job_id"], "failed")
    assert st["error_kind"] == "quota_exceeded"
    assert st["hint"] == "echo hit rate/quota limit; retry later or switch agent."
    m.close()


def test_error_kind_runtime_error(dg_home):
    m = make_manager(bad="sh -c 'echo boom >&2; exit 3 # {prompt}'")
    r = m.start("bad", "x")
    st = wait_state(m, r["job_id"], "failed")
    assert st["error_kind"] == "runtime_error" and st["exit_code"] == 3
    assert "3" in st["error"] and st["hint"] == "inspect job.output for full logs."
    m.close()


def test_classify_job_failure_indicators(dg_home, tmp_path):
    from device_gateway.orchestration import adapters

    cfg = Config()
    log = tmp_path / "j.log"
    auth = (
        "not logged in", "login required", "authentication failed", "unauthorized",
        "invalid api key", "invalid_api_key", "token expired", "HTTP 401", "please login",
    )
    for indicator in auth:
        log.write_text(f"prefix\n{indicator}\n", encoding="utf-8")
        kind, _, hint = adapters.classify_job_failure(
            cfg, {"agent": "claude", "log_path": str(log)}, 1
        )
        assert kind == "auth_required", indicator
        assert hint == "claude authentication required on this Mac; re-login or try another agent."
    quota = (
        "rate limit", "rate_limit", "insufficient_quota", "quota exceeded", "usage limit",
        "status: 429",
    )
    for indicator in quota:
        log.write_text(f"prefix\n{indicator}\n", encoding="utf-8")
        kind, _, hint = adapters.classify_job_failure(
            cfg, {"agent": "codex", "log_path": str(log)}, 1
        )
        assert kind == "quota_exceeded", indicator
        assert hint == "codex hit rate/quota limit; retry later or switch agent."
    # bare digits "401"/"429" in timestamps/tokens/source lines are NOT status codes
    noise = '{"timestamp": 1796136401, "tokens": 2429}\nSyntaxError: bad syntax at line 401\n'
    log.write_text(noise, encoding="utf-8")
    kind, _, _ = adapters.classify_job_failure(cfg, {"agent": "codex", "log_path": str(log)}, 1)
    assert kind == "runtime_error"


def test_error_kind_unsupported_effort_hint(dg_home, tmp_path):
    from device_gateway.orchestration import adapters

    cfg = Config()
    log = tmp_path / "eff.log"
    log.write_text(
        'Variant "low" is not available for "anthropic/claude-sonnet-4.5". Available: high, max\n',
        encoding="utf-8",
    )
    kind, _, hint = adapters.classify_job_failure(
        cfg, {"agent": "opencode", "log_path": str(log)}, 1
    )
    assert kind == "invalid_request" and "Available: high, max" in hint

    log.write_text(
        'Model "openai/gpt-4.1" has no variants. Omit the variant.\n',
        encoding="utf-8",
    )
    kind, _, hint = adapters.classify_job_failure(
        cfg, {"agent": "opencode", "log_path": str(log)}, 1
    )
    assert kind == "invalid_request" and "does not support reasoning variants" in hint

    log.write_text(
        "error: unknown variant `nope`, expected one of `low`, `medium`, `high` "
        "for model_reasoning_effort\n",
        encoding="utf-8",
    )
    kind, _, hint = adapters.classify_job_failure(
        cfg, {"agent": "codex", "log_path": str(log)}, 1
    )
    assert kind == "invalid_request" and "expected one of" in hint


def test_progress_read_tail_drops_truncated_leading_line(dg_home, tmp_path):
    from device_gateway.orchestration import adapters

    cfg = Config()
    log = tmp_path / "big.log"
    # one enormous first line, then short lines; total > 32 KB tail window
    huge = "X" * (40 * 1024)
    log.write_text(f"{huge}\nalpha\nbravo\ncharlie\n", encoding="utf-8")
    prog = adapters.extract_job_progress(
        cfg, {"agent": "shell", "log_path": str(log)}, max_items=10
    )
    # no severed half-line at the start of the window; trailing items intact
    assert prog == ["alpha", "bravo", "charlie"], prog
    assert all(len(p) <= 80 for p in prog)


def test_progress_claude_blocks_preserve_order(dg_home, tmp_path):
    from device_gateway.orchestration import adapters

    cfg = Config()
    log = tmp_path / "claude.log"
    ev = {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "name": "Read"},
                {"type": "text", "text": "reading"},
            ]
        },
    }
    log.write_text(json.dumps(ev), encoding="utf-8")
    prog = adapters.extract_job_progress(
        cfg, {"agent": "claude", "log_path": str(log)}, max_items=10
    )
    assert prog == ["tool: Read", "msg: reading"], prog


# --- Enhancement 4: `--` end-of-options contract for native CLIs & skill.run ---------

@pytest.mark.parametrize("prompt", ["---\nname: demo\n---\nBody", "--help inspect"])
def test_native_cli_end_of_options_separator_contract(dg_home, prompt):
    from device_gateway.orchestration import adapters

    cfg = Config()
    for raw_bad in ("--", "-v -- --tail"):
        toks, err = adapters.parse_profile_args(raw_bad)
        assert toks == () and err is not None and "'--'" in err

    # 1. codex (normal + session_id resume)
    row_codex = {
        "id": "job-cx",
        "agent": "codex",
        "prompt": prompt,
        "mode": "read_only",
        "model": "gpt-5",
        "effort": "high",
        "extra_args": ["--fast"],
        "output_schema": '{"type":"object"}',
    }
    argv_cx = shlex.split(adapters.build_agent_command(cfg, row_codex)[0])
    dd_cx = argv_cx.index("--")
    assert argv_cx.count("--") == 1
    assert argv_cx.index("--fast") < dd_cx
    assert argv_cx[dd_cx:] == ["--", prompt]

    argv_cx_res = shlex.split(
        adapters.build_agent_command(cfg, row_codex, session_id="-sid-dash")[0]
    )
    dd_cx_res = argv_cx_res.index("--")
    assert argv_cx_res.count("--") == 1
    assert argv_cx_res.index("--fast") < dd_cx_res
    assert argv_cx_res[dd_cx_res:] == ["--", "-sid-dash", prompt]

    # 2. opencode (normal + session_id resume)
    row_oc = {
        "id": "job-oc",
        "agent": "opencode",
        "prompt": prompt,
        "mode": "read_only",
        "model": "anthropic/claude-sonnet-4-5",
        "effort": "high",
        "extra_args": ["--thinking"],
        "output_schema": None,
    }
    argv_oc = shlex.split(adapters.build_agent_command(cfg, row_oc)[0])
    dd_oc = argv_oc.index("--")
    assert argv_oc.count("--") == 1
    assert argv_oc.index("--thinking") < dd_oc
    assert argv_oc[dd_oc:] == ["--", prompt]

    argv_oc_res = shlex.split(
        adapters.build_agent_command(cfg, row_oc, session_id="oc-sid-1")[0]
    )
    dd_oc_res = argv_oc_res.index("--")
    assert argv_oc_res.count("--") == 1
    assert argv_oc_res.index("oc-sid-1") < dd_oc_res
    assert argv_oc_res.index("--thinking") < dd_oc_res
    assert argv_oc_res[dd_oc_res:] == ["--", prompt]

    # 3. claude (normal + session_id resume)
    row_cl = {
        "id": "job-cl",
        "agent": "claude",
        "prompt": prompt,
        "mode": "read_only",
        "model": "claude-sonnet-4-5",
        "effort": "high",
        "extra_args": ["--bare"],
        "output_schema": None,
    }
    argv_cl = shlex.split(adapters.build_agent_command(cfg, row_cl)[0])
    dd_cl = argv_cl.index("--")
    assert argv_cl.count("--") == 1
    assert argv_cl.index("--bare") < dd_cl
    assert argv_cl[dd_cl:] == ["--", prompt]

    argv_cl_res = shlex.split(
        adapters.build_agent_command(cfg, row_cl, session_id="cl-sid-1")[0]
    )
    dd_cl_res = argv_cl_res.index("--")
    assert argv_cl_res.count("--") == 1
    assert argv_cl_res.index("cl-sid-1") < dd_cl_res
    assert argv_cl_res.index("--bare") < dd_cl_res
    assert argv_cl_res[dd_cl_res:] == ["--", prompt]


@pytest.mark.parametrize("cli", ["opencode", "codex"])
def test_run_skill_frontmatter_with_strict_flag_parsing_native_cli(
    dg_home, tmp_path, monkeypatch, cli
):
    from device_gateway.orchestration import adapters as profiles

    skill_md = (
        "---\n"
        "name: demo\n"
        "description: Demo frontmatter skill\n"
        "---\n\n"
        "# Demo Skill Body\n"
        "Execute strict check."
    )
    skills_dir = tmp_path / "skills"
    (skills_dir / "demo").mkdir(parents=True)
    (skills_dir / "demo" / "SKILL.md").write_text(skill_md, encoding="utf-8")

    captured_prompt = tmp_path / f"{cli}_prompt.txt"
    fake_bin = tmp_path / "strict_bin"

    if cli == "opencode":
        strict_body = f"""
import json, pathlib, sys

args = sys.argv[1:]
if not args or args[0] != "run":
    sys.stderr.write("expected subcommand 'run'\\n")
    sys.exit(2)
i = 1
pos = []
while i < len(args):
    tok = args[i]
    if tok == "--":
        pos.extend(args[i + 1 :])
        break
    if tok in ("--format", "-s", "--session", "-m", "--model", "--agent"):
        i += 2
        continue
    if tok in ("--thinking", "--fork", "-c", "--continue"):
        i += 1
        continue
    if tok.startswith("-"):
        sys.stderr.write(f"ERROR: Unrecognized flag: {{tok}}\\n")
        sys.exit(1)
    pos.append(tok)
    i += 1

if len(pos) != 1:
    sys.stderr.write(f"expected 1 positional message, got {{len(pos)}}\\n")
    sys.exit(2)
pathlib.Path({str(captured_prompt)!r}).write_text(pos[0], encoding="utf-8")
print(json.dumps({{"type": "step", "sessionID": "oc-strict-1"}}))
print(json.dumps({{"type": "text", "part": {{"text": "SKILL_OK:" + pos[0].splitlines()[0]}}}}))
"""
    else:
        strict_body = f"""
import json, pathlib, sys

args = sys.argv[1:]
if not args or args[0] != "exec":
    sys.stderr.write("expected subcommand 'exec'\\n")
    sys.exit(2)
i = 1
if i < len(args) and args[i] == "resume":
    i += 1
out_file = None
pos = []
while i < len(args):
    tok = args[i]
    if tok == "--":
        pos.extend(args[i + 1 :])
        break
    if tok == "-o":
        out_file = args[i + 1]
        i += 2
        continue
    if tok in ("-s", "-m", "-c", "--output-schema"):
        i += 2
        continue
    if tok in ("--skip-git-repo-check", "--json"):
        i += 1
        continue
    if tok.startswith("-"):
        sys.stderr.write(f"error: unexpected argument '{{tok}}' found\\n")
        sys.exit(1)
    pos.append(tok)
    i += 1

if len(pos) != 1 or not out_file:
    sys.stderr.write(f"bad codex invocation: pos={{len(pos)}} out={{out_file}}\\n")
    sys.exit(2)
pathlib.Path({str(captured_prompt)!r}).write_text(pos[0], encoding="utf-8")
print(json.dumps({{"type": "thread.started", "thread_id": "cx-strict-1"}}))
pathlib.Path(out_file).write_text("SKILL_OK:" + pos[0].splitlines()[0], encoding="utf-8")
"""

    _install_fake_bin(fake_bin, cli, strict_body)
    # Isolate PATH so `_default_agent()` deterministically picks the fake CLI under test
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}/usr/bin:/bin")

    cfg = Config(skillsDirs=[str(skills_dir)])
    m = JobManager(cfg)
    try:
        started = profiles.run_skill(cfg, m, "demo", args="--check-flag target")
        assert started["ok"] and started["agent"] == cli and started["skill"] == "demo"
        waited = m.wait([started["job_id"]], timeout=10)
        assert waited["all_done"]
        job = waited["jobs"][0]
        assert job["state"] == "done" and job["exit_code"] == 0
        assert job["result"] == "SKILL_OK:---"

        received = captured_prompt.read_text(encoding="utf-8")
        assert received.startswith("---\nname: demo\n")
        assert "# Demo Skill Body" in received
        assert received.endswith("## User request\n--check-flag target")
    finally:
        m.close()

