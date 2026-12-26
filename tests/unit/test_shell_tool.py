"""shell.exec unit tests: execution, timeout pg kill, PATH shim to trash, cwd guard."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from device_gateway.core.config import Config
from device_gateway.tools.system import MAX_OUTPUT_BYTES, run_shell

CFG = Config()


def test_echo_pipe_stderr_and_exit_code(tmp_path: Path):
    p = run_shell(CFG, "echo hi | tr a-z A-Z")
    assert p["ok"] and p["stdout"] == "HI\n" and p["exit_code"] == 0 and not p["timed_out"]

    p2 = run_shell(CFG, "echo oops >&2; exit 7")
    assert p2["ok"] and p2["stderr"] == "oops\n" and p2["exit_code"] == 7


def test_timeout_kills_process_group_and_caps_output(tmp_path: Path):
    marker = "sleep 4.13"
    start = time.monotonic()
    p = run_shell(CFG, marker, timeout=1)
    assert p["ok"] and p["timed_out"] and p["exit_code"] is None and time.monotonic() - start < 3.5

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if subprocess.run(["pgrep", "-f", marker], check=False).returncode != 0:
            break
        time.sleep(0.1)
    assert subprocess.run(["pgrep", "-f", marker], check=False).returncode != 0

    big = run_shell(CFG, "python3 -c \"print('x' * 100000)\"")
    assert big["stdout_truncated"] and len(big["stdout"].encode()) == MAX_OUTPUT_BYTES


def test_policy_deny_and_rm_shim(tmp_path: Path):
    sentinel = tmp_path / "sentinel"
    p = run_shell(CFG, f"sudo touch {sentinel}")
    assert not p["ok"] and p["rule"] == "sudo" and not sentinel.exists()

    if shutil.which("trash") is None:
        pytest.skip("trash CLI not installed")
    victim = tmp_path / f"dg space-{os.getpid()}.txt"
    victim.write_text("quoted data")
    p2 = run_shell(CFG, f"ls 2>&1 >/dev/null && rm -rf '{victim}'")
    assert p2["ok"] and p2["exit_code"] == 0 and not victim.exists()
    assert (Path.home() / ".Trash" / victim.name).exists()

    victim2 = tmp_path / f"dg-xargs-{os.getpid()}.txt"
    victim2.write_text("xargs data")
    p3 = run_shell(CFG, f"printf '%s\\n' {victim2} | xargs rm -f")
    assert p3["ok"] and p3["exit_code"] == 0 and not victim2.exists()


def test_cwd_validation_and_protected_guards(tmp_path: Path, monkeypatch, dg_home):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    ws = tmp_path / "ws"
    ws.mkdir()

    assert run_shell(CFG, "pwd", cwd=str(ws))["stdout"].strip() == os.path.realpath(str(ws))
    assert "cwd does not exist" in run_shell(CFG, "pwd", cwd=str(tmp_path / "nope"))["error"]
    assert "protected" in run_shell(Config(), "pwd", cwd=str(home / ".ssh"))["error"]
    assert "protected" in run_shell(Config(), "pwd", cwd=str(dg_home))["error"]

    other = tmp_path / "other"
    other.mkdir()
    res_other = run_shell(Config(roots=[str(ws)]), "pwd", cwd=str(other))
    assert "outside allowed roots" in res_other["error"]

    if shutil.which("trash") is not None:
        key = home / ".ssh" / "id_ed25519"
        key.write_text("SECRET")
        p = run_shell(Config(), "printf '.ssh/id_ed25519\\n' | xargs rm -f", cwd=str(home))
        assert p["ok"] and p["exit_code"] != 0 and key.exists()


@pytest.mark.parametrize("timeout", [0, -1, 10_000, "fast"])
def test_invalid_timeout(timeout):
    assert "timeout" in run_shell(CFG, "echo hi", timeout=timeout)["error"]


@pytest.mark.parametrize("cmd", ["", "   "])
def test_empty_cmd(cmd):
    assert "non-empty" in run_shell(CFG, cmd)["error"]
