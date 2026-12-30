"""M0-2 + v1.1: config.jsonc parsing, defaults, DG_CONFIG override, mount annotations."""

from __future__ import annotations

import pytest

from device_gateway.core.config import (
    ConfigError,
    default_init_config,
    load_config,
    parse_config,
)

FULL = """
{
  // comments are fine (JSONC)
  "host": "0.0.0.0",
  "port": 8123,
  "publicBaseUrl": "https://mac.example.test",
  "pathSecret": "s3cr3t_x-1",
  "deviceName": "studio-mac",
  "roots": ["~/dev"],
  "agents": {"opencode": "opencode run {prompt}"},
  "skillsDirs": ["~/.agents/skills"],
  "mounts": {
    "gui": {
      "command": "~/.local/share/lcu/current/bin/lcu",
      "args": ["mcp"],
      "resetTool": "js_reset",
      "idleResetSeconds": 300,
      "descriptionNote": "shared REPL"
    },
    "extra": {
      "command": "some-mcp", "args": ["serve", "--x"], "env": {"K": "V"},
      "tools": ["t1", "t2"], "readOnlyTools": ["t1"], "destructiveTools": ["t2"],
      "enabled": false
    },
  },
  "policy": {"deny": ["^shutdown"], "rewriteRmToTrash": false},
  "logging": {"shellCommands": true},
}
"""


def test_defaults_when_file_missing(dg_home):
    cfg = load_config()
    assert cfg.port == 7788
    assert cfg.host == "127.0.0.1"
    assert cfg.pathSecret == "dev"
    assert cfg.resolved_public_base_url() == "http://127.0.0.1:7788"
    assert cfg.deviceName == ""
    assert cfg.resolved_device_name() == "device-gateway"
    assert default_init_config("s3cr3t")["deviceName"] == ""
    assert cfg.roots == [] and cfg.agents == {} and cfg.skillsDirs == [] and cfg.mounts == {}
    assert cfg.policy.deny == [] and cfg.policy.rewriteRmToTrash is True
    assert cfg.logging.shellCommands is False


def test_full_file(dg_home):
    f = dg_home / "config.jsonc"
    f.write_text(FULL, encoding="utf-8")
    cfg = load_config()
    assert cfg.host == "0.0.0.0"
    assert cfg.port == 8123
    assert cfg.publicBaseUrl == "https://mac.example.test"
    assert cfg.pathSecret == "s3cr3t_x-1"
    assert cfg.deviceName == "studio-mac"
    assert cfg.roots == ["~/dev"]
    assert cfg.agents["opencode"] == "opencode run {prompt}"
    assert cfg.skillsDirs == ["~/.agents/skills"]
    assert cfg.mounts["gui"].command == "~/.local/share/lcu/current/bin/lcu"
    assert cfg.mounts["gui"].args == ["mcp"] and cfg.mounts["gui"].tools == []
    assert cfg.mounts["gui"].resetTool == "js_reset"
    assert cfg.mounts["gui"].idleResetSeconds == 300
    assert cfg.mounts["gui"].descriptionNote == "shared REPL"
    assert cfg.mounts["gui"].enabled is True and cfg.mounts["gui"].disclaim is True
    assert cfg.mounts["gui"].env == {}
    init_gui = default_init_config("s3cr3t")["mounts"]["gui"]
    assert init_gui["command"].endswith("/bin/lcu")
    assert init_gui["args"] == ["mcp"]
    assert init_gui["tools"] == ["js", "js_reset"]
    assert init_gui["resetTool"] == "js_reset"
    assert init_gui["idleResetSeconds"] == 30
    extra = cfg.mounts["extra"]
    assert extra.command == "some-mcp" and extra.args == ["serve", "--x"]
    assert extra.env == {"K": "V"} and extra.tools == ["t1", "t2"] and extra.enabled is False
    assert extra.readOnlyTools == ["t1"] and extra.destructiveTools == ["t2"]
    assert cfg.policy.deny == ["^shutdown"]
    assert cfg.policy.rewriteRmToTrash is False
    assert cfg.logging.shellCommands is True


def test_dg_config_env_override(tmp_path, monkeypatch):
    custom = tmp_path / "elsewhere" / "cfg.jsonc"
    custom.parent.mkdir()
    custom.write_text('{"port": 9999}', encoding="utf-8")
    monkeypatch.setenv("DG_CONFIG", str(custom))
    assert load_config().port == 9999


def test_explicit_public_base_url_wins_over_port():
    cfg = parse_config({"port": 1234, "publicBaseUrl": "https://edge.example/keep"})
    assert cfg.resolved_public_base_url() == "https://edge.example/keep"


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        ([], "must be a JSON object"),
        ({"port": "7788"}, "'port' must be an integer"),
        ({"port": 0}, "out of range"),
        ({"port": 70000}, "out of range"),
        ({"pathSecret": "a b"}, "pathSecret"),
        ({"pathSecret": "ab"}, "pathSecret"),
        ({"pathSecret": 42}, "must be a string"),
        ({"publicBaseUrl": "ftp://x"}, "must be an absolute"),
        ({"publicBaseUrl": "https://x/"}, "trailing slash"),
        ({"publicBaseUrl": "https://x?a=1"}, "query"),
        ({"deviceName": "  "}, "must not be empty"),
        ({"roots": "~/dev"}, "must be an array"),
        ({"agents": {"a": 1}}, "must be a string"),
        ({"mounts": []}, "'mounts' must be an object"),
        ({"mounts": {"gui": []}}, "'mounts.gui' must be an object"),
        ({"mounts": {"gui": {}}}, "either command or url"),
        ({"mounts": {"gui": {"command": "  "}}}, "either command or url"),
        (
            {"mounts": {"gui": {"command": "x", "url": "http://100.64.1.1:8765/mcp"}}},
            "both command and url",
        ),
        ({"mounts": {"gui": {"url": "ftp://100.64.1.1:8765/mcp"}}}, "absolute http"),
        (
            {"mounts": {"gui": {"command": "x", "headers": {"Authorization": "Bearer x"}}}},
            "headers are only valid",
        ),
        (
            {"mounts": {"gui": {"url": "http://100.64.1.1:8765/mcp", "args": ["-x"]}}},
            "args and env",
        ),
        ({"mounts": {"gui": {"command": 1}}}, "must be a string"),
        ({"mounts": {"gui": {"command": "x", "nope": 1}}}, "unknown mounts.gui keys"),
        ({"mounts": {"gui": {"command": "x", "args": "y"}}}, "must be an array"),
        ({"mounts": {"gui": {"command": "x", "env": {"K": 1}}}}, "must be a string"),
        ({"mounts": {"gui": {"command": "x", "tools": "t"}}}, "must be an array"),
        ({"mounts": {"gui": {"command": "x", "tools": ["t", ""]}}}, "must not be empty"),
        ({"mounts": {"gui": {"command": "x", "tools": ["t", "t"]}}}, "duplicates"),
        (
            {
                "mounts": {
                    "gui": {"command": "x", "readOnlyTools": ["t"], "destructiveTools": ["t"]}
                }
            },
            "overlap",
        ),
        ({"mounts": {"gui": {"command": "x", "enabled": "yes"}}}, "must be a boolean"),
        ({"mounts": {"gui": {"command": "x", "disclaim": "yes"}}}, "must be a boolean"),
        (
            {"mounts": {"gui": {"command": "x", "idleResetSeconds": 60}}},
            "idleResetSeconds requires resetTool",
        ),
        ({"mounts": {"gui": {"command": "x", "idleResetSeconds": -1}}}, "out of range"),
        ({"mounts": {"bad prefix": {"command": "x"}}}, "mount prefix"),
        ({"policy": {"nope": 1}}, "unknown policy keys"),
        ({"logging": {"shellCommands": "yes"}}, "must be a boolean"),
        ({"no_such_key": 1}, "unknown config keys"),
    ],
)
def test_invalid_values_raise(data, needle):
    with pytest.raises(ConfigError, match=needle):
        parse_config(data)


def test_broken_json_raises_with_path(dg_home):
    f = dg_home / "config.jsonc"
    f.write_text("{oops", encoding="utf-8")
    with pytest.raises(ConfigError) as ei:
        load_config()
    assert f.name in str(ei.value)
    assert "invalid JSONC" in str(ei.value)
