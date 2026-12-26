"""Shell policy + fs_guard boundaries (roots, protected dirs, worktree carve-out)."""

from __future__ import annotations

import pytest

from device_gateway.core import config as paths
from device_gateway.core.config import Config, PolicyConfig
from device_gateway.guard import paths as fs_guard
from device_gateway.guard.shell import _filter_rm_args, evaluate

TABLE: list[tuple[str, str, str]] = [
    ("echo hi", "allow", ""),
    ("ls -la | wc -l", "allow", ""),
    ("git status && git log --oneline -5", "allow", ""),
    ("brew list", "allow", ""),
    ("git clean -d", "allow", ""),
    ("git clean -nd", "allow", ""),
    ("chmod -R 755 ./build", "allow", ""),
    ("chown -R example:staff app/dist", "allow", ""),
    ("chmod 644 notes.txt", "allow", ""),
    ("echo hello > out.txt", "allow", ""),
    ("cat /etc/passwd", "allow", ""),
    ("find . -name rm", "allow", ""),
    ("rmdir empty_dir", "allow", ""),
    ("echo 'use; sudo'", "allow", ""),
    ("echo '$(sudo ls)'", "allow", ""),
    ("command -v sudo", "allow", ""),
    ("df -h", "allow", ""),
    ("rm file.txt", "allow", "trash"),
    ("rm -rf build && echo ok", "allow", "trash"),
    ("ls 2>&1 && rm x", "allow", "trash"),
    ("sudo ls", "deny", "sudo"),
    ("sudo", "deny", "sudo"),
    ("dd if=/dev/zero of=/dev/rdisk4", "deny", "dd"),
    ("mkfs.ext4 /dev/disk2s1", "deny", "mkfs"),
    ("diskutil list", "deny", "diskutil"),
    ("shutdown -h now", "deny", "shutdown"),
    ("reboot", "deny", "reboot"),
    ("killall Finder", "deny", "killall"),
    ("launchctl list", "allow", ""),
    ("launchctl print gui/1000/io.local.devicegateway", "allow", ""),
    ("launchctl kickstart -k gui/1000/com.foo", "allow", ""),
    ("launchctl kickstart -k gui/1000/homebrew.mxcl.redis", "allow", ""),
    ("launchctl bootstrap gui/1000 ~/Library/LaunchAgents/com.foo.bar.plist", "allow", ""),
    ("launchctl bootout gui/1000/com.foo.bar", "allow", ""),
    ("launchctl enable gui/1000/com.foo.bar", "allow", ""),
    ("launchctl bootout gui/1000/io.local.devicegateway", "deny", "launchctl"),
    ("launchctl kickstart -k gui/1000/io.local.dg-tunnel", "deny", "launchctl"),
    (
        "launchctl bootout gui/1000 ~/Library/LaunchAgents/io.local.devicegateway.plist",
        "deny",
        "launchctl",
    ),
    ("launchctl bootout gui/1000 ~/Library/LaunchAgents/*.plist", "deny", "launchctl"),
    ("launchctl bootout gui/1000", "deny", "launchctl"),
    ("launchctl kickstart -k system/com.foo.bar", "deny", "launchctl"),
    ("launchctl bootout gui/1000/com.apple.Finder", "deny", "launchctl"),
    (
        "launchctl unload /System/Library/LaunchAgents/com.apple.Spotlight.plist",
        "deny",
        "launchctl",
    ),
    ("launchctl load /Library/LaunchDaemons/com.foo.plist", "deny", "launchctl"),
    ("launchctl reboot", "deny", "launchctl"),
    ("brew uninstall node", "deny", "brew uninstall"),
    ("brew remove node", "deny", "brew uninstall"),
    ("git clean -fdx", "deny", "git clean -f"),
    ("git clean -df", "deny", "git clean -f"),
    ("git clean --force -d", "deny", "git clean -f"),
    ("chmod -R 777 /", "deny", "chmod -R root"),
    ("chmod -Rf 755 /usr", "deny", "chmod -R root"),
    ("chown -R root:wheel /usr", "deny", "chmod -R root"),
    ("rm -rf /", "deny", "rm root path"),
    ("rm -rf /usr", "deny", "rm root path"),
    ("rm -rf /*", "deny", "rm root path"),
    ("/bin/rm -f x", "deny", "direct rm path"),
    ("command -p rm -f x", "deny", "direct rm path"),
    ("echo hi | sudo tee /etc/hosts", "deny", "sudo"),
    ("ls && sudo rm -rf x", "deny", "sudo"),
    ("ls; sudo ls", "deny", "sudo"),
    ("FOO=1 sudo ls", "deny", "sudo"),
    ("echo one\nsudo two", "deny", "sudo"),
    ("(sudo ls)", "deny", "sudo"),
    ("echo $(sudo ls)", "deny", "sudo"),
    ('echo "$(sudo ls)"', "deny", "sudo"),
    ("echo `sudo ls`", "deny", "sudo"),
    ("env -i FOO=1 sudo ls", "deny", "sudo"),
    ('bash -c "sudo ls"', "deny", "sudo"),
    ("rm -rf ~/.ssh/id_rsa", "deny", "protected path"),
    ("rm -rf ~/.ssh/*", "deny", "protected path"),
    ("chmod -R 777 ~/.ssh/*", "deny", "protected path"),
]


@pytest.mark.parametrize(("cmd", "action", "expect"), TABLE)
def test_policy_table(cmd: str, action: str, expect: str):
    d = evaluate(cmd, PolicyConfig(), trash_available=True)
    assert d.action == action, f"{cmd!r} -> {d.action} ({d.rule}): {d.reason}"
    assert d.cmd == cmd
    if action == "deny":
        assert expect in d.rule
        assert d.reason and d.hint
    elif expect:
        assert expect in d.note


@pytest.mark.parametrize(
    ("raw_args", "expected"),
    [
        (["-rf", "build"], ["build"]),
        (["--", "-weird"], ["./-weird"]),
        (["-rfv", "x"], ["-v", "x"]),
        (["my -rf file.txt"], ["my -rf file.txt"]),
    ],
)
def test_filter_rm_args(raw_args: list[str], expected: list[str]):
    assert _filter_rm_args(raw_args) == expected


def test_policy_extras_and_flags():
    assert evaluate("rm x && sudo ls", PolicyConfig(), trash_available=True).rule == "sudo"
    cfg = PolicyConfig(deny=[r"^docker\s", "npm publish"])
    assert evaluate("docker ps", cfg, trash_available=True).action == "deny"
    assert evaluate("podman ps", cfg, trash_available=True).action == "allow"
    assert "policy.deny" in evaluate("git push && npm publish", cfg, trash_available=True).rule
    bad_re = evaluate("ls", PolicyConfig(deny=["("]), trash_available=True)
    assert "invalid deny regex" in bad_re.reason

    no_trash = PolicyConfig(rewriteRmToTrash=False)
    assert evaluate("rm -rf build", no_trash, trash_available=True).action == "allow"
    assert evaluate("/bin/rm -f x", no_trash, trash_available=True).action == "allow"
    assert evaluate("rm -rf /", no_trash, trash_available=True).rule == "rm root path"

    missing = evaluate("rm x", PolicyConfig(), trash_available=False)
    assert missing.action == "deny" and "brew install trash" in missing.hint
    assert evaluate("ls", PolicyConfig(), trash_available=False).action == "allow"
    assert "trash" in evaluate("rm x", PolicyConfig()).note


def test_fs_guard_worktrees_allowed_but_traversal_to_auth_denied(dg_home, tmp_path):
    (dg_home / "auth.json").write_text("SECRET")
    wt = paths.worktrees_dir() / "job1"
    wt.mkdir(parents=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = Config(roots=[str(ws)])

    resolved, err = fs_guard.resolve_fs_path(cfg, str(wt / "file.py"), write=True)
    assert err is None and resolved is not None

    wd, err = fs_guard.resolve_workdir(cfg, str(wt))
    assert err is None and wd == str(wt.resolve())

    bad, err = fs_guard.resolve_fs_path(cfg, str(wt / ".." / ".." / "auth.json"), write=False)
    assert bad is None and err is not None and "protected" in err["error"]


def test_launchctl_inspects_plist_label_on_disk(tmp_path):
    import plistlib

    disguised_gw = tmp_path / "harmless.plist"
    disguised_gw.write_bytes(plistlib.dumps({"Label": "io.local.devicegateway"}))
    d1 = evaluate(f"launchctl bootstrap gui/1000 {disguised_gw}", PolicyConfig())
    assert d1.action == "deny" and d1.rule == "launchctl"

    disguised_apple = tmp_path / "apple_copy.plist"
    disguised_apple.write_bytes(plistlib.dumps({"Label": "com.apple.finder"}))
    d2 = evaluate(f"launchctl load {disguised_apple}", PolicyConfig())
    assert d2.action == "deny" and d2.rule == "launchctl"

    third_party = tmp_path / "com.example.worker.plist"
    third_party.write_bytes(plistlib.dumps({"Label": "com.example.worker"}))
    d3 = evaluate(f"launchctl bootstrap gui/1000 {third_party}", PolicyConfig())
    assert d3.action == "allow"
