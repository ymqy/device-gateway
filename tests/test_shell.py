"""M1-1/M1-3: shell.exec unit tests - real execution in tmp dirs (DG_HOME isolated)."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from device_gateway.config import Config
from device_gateway.providers.shell import MAX_OUTPUT_BYTES, run_shell

CFG = Config()


def test_echo_and_pipe(tmp_path: Path):
    p = run_shell(CFG, "echo hi | tr a-z A-Z")
    assert p["ok"] is True
    assert p["stdout"] == "HI\n"
    assert p["stderr"] == ""
    assert p["exit_code"] == 0
    assert p["timed_out"] is False
    assert "policy_note" not in p


def test_stderr_and_exit_code(tmp_path: Path):
    p = run_shell(CFG, "echo oops >&2; exit 7")
    assert p["ok"] is True
    assert p["stderr"] == "oops\n"
    assert p["exit_code"] == 7


def test_timeout_kills_process_group(tmp_path: Path):
    marker = "sleep 4.13"  # unique enough for pgrep
    start = time.monotonic()
    p = run_shell(CFG, marker, timeout=1)
    assert p["ok"] is True
    assert p["timed_out"] is True
    assert p["exit_code"] is None
    assert "process group" in p["hint"]
    assert time.monotonic() - start < 3.5  # returned promptly, not after 4s

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:  # child dies right after SIGKILL
        if subprocess.run(["pgrep", "-f", marker], check=False).returncode != 0:
            break
        time.sleep(0.1)
    assert subprocess.run(["pgrep", "-f", marker], check=False).returncode != 0, "child survived"


def test_large_output_truncated(tmp_path: Path):
    p = run_shell(CFG, "python3 -c \"print('x' * 100000)\"")
    assert p["ok"] is True
    assert p["stdout_truncated"] is True
    assert len(p["stdout"].encode()) == MAX_OUTPUT_BYTES
    assert p["stderr_truncated"] is False


def test_policy_deny_does_not_execute(tmp_path: Path):
    sentinel = tmp_path / "sentinel"
    p = run_shell(CFG, f"sudo touch {sentinel}")
    assert p["ok"] is False
    assert p["error"] == "denied by policy"
    assert p["rule"] == "sudo"
    assert "sudo" in p["reason"] and p["hint"]
    assert not sentinel.exists()  # never ran


def test_rm_rewritten_to_trash_real(tmp_path: Path):
    if shutil.which("trash") is None:
        pytest.skip("trash CLI not installed")
    victim = tmp_path / f"dg-victim-{os.getpid()}.txt"
    victim.write_text("data")
    p = run_shell(CFG, f"rm {victim}")
    assert p["ok"] is True
    assert "policy_note" in p and "trash" in p["policy_note"]
    assert p["effective_cmd"] == f"trash {victim}"
    assert not victim.exists()  # really moved out of the way
    assert (Path.home() / ".Trash" / victim.name).exists()  # really in the Trash


def test_cwd_and_bad_cwd(tmp_path: Path):
    workdir = tmp_path / "wd"
    workdir.mkdir()
    p = run_shell(CFG, "pwd", cwd=str(workdir))
    assert p["ok"] is True
    assert p["stdout"].strip() == os.path.realpath(str(workdir))

    p = run_shell(CFG, "pwd", cwd=str(tmp_path / "nope"))
    assert p["ok"] is False
    assert "cwd does not exist" in p["error"]


@pytest.mark.parametrize("timeout", [0, -1, 10_000, "fast"])
def test_invalid_timeout(timeout):
    p = run_shell(CFG, "echo hi", timeout=timeout)
    assert p["ok"] is False
    assert "timeout" in p["error"]


@pytest.mark.parametrize("cmd", ["", "   "])
def test_empty_cmd(cmd):
    p = run_shell(CFG, cmd)
    assert p["ok"] is False
    assert "non-empty" in p["error"]
