"""M4 deploy: launchd plist generation + install/uninstall (fake launchctl) + dg status.

Isolation rules (DEVELOPMENT.md convention 4): DG_HOME is the conftest tmp dir,
HOME is redirected to a tmp dir (plist lands in tmp HOME/Library/LaunchAgents),
and PATH points at a fake `launchctl` that only records its invocations - the
real user launchd domain and the real ~/.device-gateway are never touched.
"""

from __future__ import annotations

import json
import os
import plistlib
import sys
import time
from pathlib import Path

import httpx2 as httpx
import pytest
from click.testing import CliRunner

from device_gateway import launchd
from device_gateway.__main__ import main
from test_integration import DEVICE, SECRET, _full_flow, running_gateway

FAKE_LAUNCHCTL = """#!/bin/sh
echo "launchctl $*" >> "$LAUNCHCTL_LOG"
exit 0
"""


@pytest.fixture
def fake_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """PATH -> fake launchctl + fake uv; HOME -> tmp; calls logged to LAUNCHCTL_LOG."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ctl = bin_dir / "launchctl"
    ctl.write_text(FAKE_LAUNCHCTL, encoding="utf-8")
    ctl.chmod(0o755)
    uv = bin_dir / "uv"
    uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("LAUNCHCTL_LOG", str(tmp_path / "launchctl.log"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "launchctl.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


# -- plist generation (golden key fields) ----------------------------------------


def test_render_plist_golden(dg_home, fake_env):
    pl = launchd.render_plist()
    assert pl["Label"] == "io.local.devicegateway" == launchd.LABEL
    assert pl["KeepAlive"] is True
    assert pl["RunAtLoad"] is True
    assert pl["ThrottleInterval"] == 10
    assert pl["WorkingDirectory"] == str(launchd.repo_root())
    assert pl["ProgramArguments"] == [str(fake_env / "bin" / "uv"), "run", "dg", "serve"]
    assert pl["StandardOutPath"] == str(dg_home / "logs" / "dg-server.out.log")
    assert pl["StandardErrorPath"] == str(dg_home / "logs" / "dg-server.err.log")
    assert pl["EnvironmentVariables"]["DG_HOME"] == str(dg_home)
    assert "PATH" in pl["EnvironmentVariables"]

    # XML round-trip: what install() writes must parse back to the same dict
    assert plistlib.loads(launchd.render_plist_xml()) == pl


def test_render_plist_port_override(dg_home, fake_env):
    pl = launchd.render_plist(port=7799)
    assert pl["ProgramArguments"][-2:] == ["--port", "7799"]


def test_install_fails_without_uv(fake_env, monkeypatch):
    (fake_env / "bin" / "uv").unlink()
    result = CliRunner().invoke(main, ["install-launchd"])
    assert result.exit_code != 0
    assert "uv" in result.output
    assert _calls(fake_env) == []  # failed before touching launchctl


# -- install / uninstall round trip (fake launchctl) ------------------------------


def test_install_writes_plist_and_bootstraps(dg_home, fake_env):
    result = CliRunner().invoke(main, ["install-launchd", "--port", "7799"])
    assert result.exit_code == 0, result.output

    plist = fake_env / "home" / "Library" / "LaunchAgents" / "io.local.devicegateway.plist"
    assert plist == launchd.plist_path() and plist.exists()
    pl = plistlib.loads(plist.read_bytes())
    assert pl["ProgramArguments"][-2:] == ["--port", "7799"]
    assert (dg_home / "logs").is_dir()  # log targets' parent exists before launchd starts us

    calls = _calls(fake_env)
    domain = f"gui/{os.getuid()}"
    assert calls == [
        f"launchctl bootout {domain}/{launchd.LABEL}",  # idempotency cleanup first
        f"launchctl bootstrap {domain} {plist}",
    ]


def test_install_idempotent_repeat(dg_home, fake_env):
    for _ in range(2):
        result = CliRunner().invoke(main, ["install-launchd"])
        assert result.exit_code == 0, result.output
    calls = _calls(fake_env)
    assert len(calls) == 4  # bootout+bootstrap each time
    assert calls[0].startswith("launchctl bootout") and calls[1].startswith("launchctl bootstrap")
    plist = launchd.plist_path()
    assert plistlib.loads(plist.read_bytes())["Label"] == launchd.LABEL


def test_uninstall_round_trip(dg_home, fake_env):
    assert CliRunner().invoke(main, ["install-launchd"]).exit_code == 0
    assert launchd.plist_path().exists()

    result = CliRunner().invoke(main, ["uninstall-launchd"])
    assert result.exit_code == 0, result.output
    assert not launchd.plist_path().exists()
    assert _calls(fake_env)[-1] == f"launchctl bootout gui/{os.getuid()}/{launchd.LABEL}"

    # uninstall again: still fine (idempotent), no plist to delete
    result = CliRunner().invoke(main, ["uninstall-launchd"])
    assert result.exit_code == 0, result.output
    assert "not present" in result.output


# -- dg status ---------------------------------------------------------------------


def test_status_not_running(dg_home, monkeypatch):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (dg_home / "config.jsonc").write_text(json.dumps({"port": port}), encoding="utf-8")

    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 1
    assert "NOT RUNNING" in result.output
    assert "dg install-launchd" in result.output


def test_status_running_without_token(dg_home):
    """Server up but no OAuth token yet -> healthz lines + explicit mounts n/a note."""
    with running_gateway(dg_home):
        result = CliRunner().invoke(main, ["status"])
        assert result.exit_code == 0, result.output
        assert "gateway: RUNNING" in result.output
        assert DEVICE in result.output
        assert f"/{SECRET}/mcp" in result.output
        assert "mounts:  n/a" in result.output


def test_status_with_token_and_mount(dg_home):
    """After a full OAuth flow the live access token lets status call device.info."""
    fixture = Path(__file__).resolve().parent / "fixtures" / "fake_mcp_server.py"
    extra = {"mounts": {"fake": {"command": sys.executable, "args": [str(fixture)]}}}
    with running_gateway(dg_home, config_extra=extra) as gw, httpx.Client(base_url=gw.base) as c:
        _full_flow(c)  # leaves an unexpired access token in oauth.json

        # the mount child needs a moment to spawn + connect; poll `dg status`
        deadline = time.time() + 20
        while time.time() < deadline:
            result = CliRunner().invoke(main, ["status"])
            assert result.exit_code == 0, result.output
            if "connected" in result.output:
                break
            time.sleep(0.5)
        assert "uptime:" in result.output
        assert "fake" in result.output and "connected" in result.output
