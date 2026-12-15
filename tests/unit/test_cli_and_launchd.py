"""CLI (dg init / status / doctor) and launchd plist generation unit tests."""

from __future__ import annotations

import ctypes
import json
import os
import plistlib
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from device_gateway.auth.provider import verify_password
from device_gateway.cli import launchd
from device_gateway.cli.main import main
from device_gateway.core.config import load_config
from helpers import DEVICE, FAKE_MCP_SERVER, SECRET, free_port, running_gateway

FAKE_LAUNCHCTL = """#!/bin/sh
echo "launchctl $*" >> "$LAUNCHCTL_LOG"
exit 0
"""


@pytest.fixture
def fake_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("launchctl", FAKE_LAUNCHCTL), ("uv", "#!/bin/sh\nexit 0\n")):
        f = bin_dir / name
        f.write_text(body, encoding="utf-8")
        f.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("LAUNCHCTL_LOG", str(tmp_path / "launchctl.log"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "launchctl.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_init_creates_dirs_schema_and_scrypt_idempotently(dg_home, tmp_path, monkeypatch):
    res = CliRunner().invoke(main, ["init"])
    assert res.exit_code == 0, res.output
    for d in ("audit", "jobs/logs", "shots", "libexec", "agents", "workflows", "worktrees"):
        assert (dg_home / d).is_dir()
    cfg = load_config()
    assert re.fullmatch(r"[A-Za-z0-9_-]{4,64}", cfg.pathSecret)
    assert cfg.mounts["gui"].command.endswith("/bin/lcu")
    assert cfg.mounts["gui"].args == ["mcp"]
    assert cfg.mounts["gui"].resetTool == "js_reset"
    assert cfg.mounts["gui"].idleResetSeconds == 300
    auth_data = json.loads((dg_home / "auth.json").read_text(encoding="utf-8"))
    pw = re.search(r"Owner password:\s+(\S+)", res.output).group(1)
    assert verify_password(auth_data, pw)

    before_cfg = (dg_home / "config.jsonc").read_text()
    res2 = CliRunner().invoke(main, ["init"])
    assert res2.exit_code == 0 and (dg_home / "config.jsonc").read_text() == before_cfg
    assert "left untouched" in res2.output

    monkeypatch.delenv("DG_HOME", raising=False)
    monkeypatch.chdir(tmp_path)
    assert CliRunner().invoke(main, ["init", "--dev"]).exit_code == 0
    assert (tmp_path / ".dev" / "config.jsonc").exists()


def test_launchd_render_install_and_uninstall(dg_home, fake_env, monkeypatch):
    pl = launchd.render_plist(port=7799)
    assert pl["Label"] == launchd.LABEL
    assert pl["AssociatedBundleIdentifiers"] == [launchd.LABEL]
    assert pl["KeepAlive"] == {"SuccessfulExit": False}
    assert pl["WorkingDirectory"] == str(launchd.repo_root())
    assert (launchd.repo_root() / "pyproject.toml").is_file()
    assert pl["ProgramArguments"][0] == str(launchd.app_executable_path())
    assert pl["ProgramArguments"][2:] == ["serve", "--port", "7799"]
    assert plistlib.loads(launchd.render_plist_xml(port=7799)) == pl

    res = CliRunner().invoke(main, ["install-launchd", "--port", "7799"])
    assert res.exit_code == 0, res.output
    assert launchd.plist_path().exists()
    assert launchd.app_executable_path().is_file()
    info = plistlib.loads((launchd.app_bundle_path() / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleIdentifier"] == launchd.LABEL

    mtime_before = launchd.app_executable_path().stat().st_mtime_ns
    launchd.ensure_app_bundle()
    assert launchd.app_executable_path().stat().st_mtime_ns == mtime_before

    assert CliRunner().invoke(main, ["uninstall-launchd"]).exit_code == 0
    assert not launchd.plist_path().exists()
    assert launchd.app_bundle_path().exists()
    assert f"launchctl bootout gui/{os.getuid()}/{launchd.LABEL}" in _calls(fake_env)

    assert CliRunner().invoke(main, ["uninstall-launchd", "--remove-app"]).exit_code == 0
    assert not launchd.app_bundle_path().exists()

    monkeypatch.setenv("DG_BIN", str(fake_env / "missing-dg"))
    assert CliRunner().invoke(main, ["install-launchd"]).exit_code != 0


def test_ensure_app_bundle_preserves_signed_menubar_bundle(dg_home, fake_env, monkeypatch):
    monkeypatch.delenv("DG_BIN", raising=False)
    launchd.ensure_app_bundle()
    gw_dir = launchd.app_bundle_path() / "Contents" / "Resources" / "gateway"
    gw_dir.mkdir(parents=True, exist_ok=True)
    (gw_dir / "pyproject.toml").write_text('[project]\nname = "device-gateway"\n', encoding="utf-8")
    # Re-sign bundle cleanly after adding Contents/Resources/gateway/pyproject.toml
    subprocess.run(  # noqa: S603
        [
            "/usr/bin/codesign",
            "--force",
            "--sign",
            "-",
            "--identifier",
            launchd.LABEL,
            str(launchd.app_bundle_path()),
        ],
        check=True,
        capture_output=True,
    )
    mtime_before = launchd.app_executable_path().stat().st_mtime_ns
    launchd.ensure_app_bundle()
    assert launchd.app_executable_path().stat().st_mtime_ns == mtime_before
    pl = launchd.render_plist(port=7799)
    assert pl["ProgramArguments"] == [str(launchd.app_executable_path()), "--port", "7799"]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_app_wrapper_owns_child_tcc_responsibility_and_forwards_sigterm(dg_home, fake_env):
    launchd.ensure_app_bundle()
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.responsibility_get_pid_responsible_for_pid.argtypes = [ctypes.c_int]
    lib.responsibility_get_pid_responsible_for_pid.restype = ctypes.c_int

    proc = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-m",
            "device_gateway.mounts.disclaim",
            str(launchd.app_executable_path()),
            sys.executable,
            "-c",
            "import os, time; print(os.getpid(), flush=True); time.sleep(10)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        child_pid = int(proc.stdout.readline().strip())
        assert lib.responsibility_get_pid_responsible_for_pid(child_pid) == proc.pid
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_status_and_doctor(dg_home):
    port = free_port()
    (dg_home / "config.jsonc").write_text(json.dumps({"port": port}), encoding="utf-8")
    assert CliRunner().invoke(main, ["status"]).exit_code == 1

    extra = {"mounts": {"fake": {"command": sys.executable, "args": [str(FAKE_MCP_SERVER)]}}}
    with running_gateway(dg_home, config_extra=extra):
        deadline = time.time() + 20
        out = ""
        while time.time() < deadline:
            r = CliRunner().invoke(main, ["status"])
            out = r.output
            if r.exit_code == 0 and "connected" in out:
                break
            time.sleep(0.25)
        assert "gateway: RUNNING" in out and DEVICE in out and f"/{SECRET}/mcp" in out
        assert "jobs:" in out and "workflows:" in out and "fake" in out and "connected" in out

    CliRunner().invoke(main, ["init"])
    (dg_home / "agents" / "reviewer.md").write_text(
        "---\nagent: codex\nmode: read_only\n---\nCheck bugs.\n", encoding="utf-8"
    )
    (dg_home / "config.jsonc").write_text(
        json.dumps({"mounts": {"okm": {"command": sys.executable}}}), encoding="utf-8"
    )
    ok_res = CliRunner().invoke(main, ["doctor"])
    assert ok_res.exit_code == 0 and "[OK]   profiles: reviewer" in ok_res.output

    (dg_home / "config.jsonc").write_text(
        json.dumps({"mounts": {"missing": {"command": "dg-no-such-binary-xyz"}}}), encoding="utf-8"
    )
    assert CliRunner().invoke(main, ["doctor"]).exit_code == 1


def test_set_password_modes(dg_home: Path):
    runner = CliRunner()
    auth_file = dg_home / "auth.json"

    res_prompt = runner.invoke(main, ["set-password"], input="new-pass-1\nnew-pass-1\n")
    assert res_prompt.exit_code == 0, res_prompt.output
    assert "new-pass-1" not in res_prompt.output
    assert (auth_file.stat().st_mode & 0o777) == 0o600
    assert verify_password(json.loads(auth_file.read_text(encoding="utf-8")), "new-pass-1")

    res_stdin = runner.invoke(main, ["set-password", "--stdin"], input="stdin-pass\n")
    assert res_stdin.exit_code == 0, res_stdin.output
    assert verify_password(json.loads(auth_file.read_text(encoding="utf-8")), "stdin-pass")

    res_empty = runner.invoke(main, ["set-password", "--stdin"], input="\n")
    assert res_empty.exit_code != 0 and "must not be empty" in res_empty.output
    assert verify_password(json.loads(auth_file.read_text(encoding="utf-8")), "stdin-pass")

    assert runner.invoke(main, ["set-password", "--generate", "--stdin"]).exit_code != 0

    res_gen = runner.invoke(main, ["set-password", "--generate"])
    assert res_gen.exit_code == 0, res_gen.output
    pw = re.search(r"Owner password:\s+(\S+)", res_gen.output).group(1)
    assert verify_password(json.loads(auth_file.read_text(encoding="utf-8")), pw)
