"""M0-3: `dg init` creates config/auth/dirs and is idempotent."""

from __future__ import annotations

import json
import re

from click.testing import CliRunner

from device_gateway.__main__ import main
from device_gateway.config import load_config


def test_init_creates_everything(dg_home):
    result = CliRunner().invoke(main, ["init"])
    assert result.exit_code == 0, result.output
    assert dg_home.is_dir()
    assert (dg_home / "audit").is_dir()
    assert (dg_home / "jobs" / "logs").is_dir()

    cfg = load_config()  # the generated config must parse
    assert re.fullmatch(r"[A-Za-z0-9_-]{4,64}", cfg.pathSecret)
    assert cfg.port == 7788

    # M3 default mount: gui = cua-driver mcp with the 12-tool core whitelist
    gui = cfg.mounts["gui"]
    assert gui.command == "cua-driver" and gui.args == ["mcp"] and gui.enabled is True
    assert gui.tools == [
        "list_apps", "list_windows", "launch_app", "get_window_state",
        "get_desktop_state", "click", "type_text", "press_key", "scroll",
        "set_value", "run_steps", "kill_app",
    ]

    auth = dg_home / "auth.json"
    assert auth.stat().st_mode & 0o777 == 0o600
    password = json.loads(auth.read_text())["owner_password"]
    assert len(password) >= 12
    assert "Owner password" in result.output  # shown once at creation


def test_init_idempotent(dg_home):
    CliRunner().invoke(main, ["init"])
    config_before = (dg_home / "config.jsonc").read_text()
    auth_before = (dg_home / "auth.json").read_text()

    result = CliRunner().invoke(main, ["init"])
    assert result.exit_code == 0
    assert (dg_home / "config.jsonc").read_text() == config_before
    assert (dg_home / "auth.json").read_text() == auth_before
    assert "left untouched" in result.output
    assert "password unchanged" in result.output


def test_init_dev_uses_cwd_dot_dev(tmp_path, monkeypatch):
    monkeypatch.delenv("DG_HOME", raising=False)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["init", "--dev"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / ".dev" / "config.jsonc").exists()
    assert (tmp_path / ".dev" / "auth.json").exists()


def test_init_respects_dg_config(tmp_path, monkeypatch):
    target = tmp_path / "custom" / "config.jsonc"
    monkeypatch.setenv("DG_CONFIG", str(target))
    result = CliRunner().invoke(main, ["init"])
    assert result.exit_code == 0, result.output
    assert target.exists()
