"""M1-2/M1-3: table-driven policy tests (deny table, rm->trash rewrite, config extras).

evaluate() is pure, so every row runs in-process; trash availability is injected
except in the "real machine" tests, which use the actual PATH.
"""

from __future__ import annotations

import pytest

from device_gateway.config import PolicyConfig
from device_gateway.policy import evaluate

# (cmd, expected action, expected substring: deny -> rule, rewrite -> resulting cmd)
TABLE: list[tuple[str, str, str]] = [
    # --- allow ------------------------------------------------------------------
    ("echo hi", "allow", ""),
    ("ls -la | wc -l", "allow", ""),
    ("git status && git log --oneline -5", "allow", ""),
    ("brew list", "allow", ""),
    ("git clean -d", "allow", ""),  # clean without -f only reports
    ("git clean -nd", "allow", ""),
    ("chmod -R 755 ./build", "allow", ""),  # recursive but not a root path
    ("chown -R example:staff app/dist", "allow", ""),
    ("chmod 644 notes.txt", "allow", ""),
    ("echo hello > out.txt", "allow", ""),  # overwrite redirect accepted in v1
    ("cat /etc/passwd", "allow", ""),  # shell is not roots-restricted (fs.* is)
    ("find . -name rm", "allow", ""),
    ("rmdir empty_dir", "allow", ""),
    ("echo 'use; sudo'", "allow", ""),  # quoted separator: extra segment, still allow
    ("df -h", "allow", ""),
    # --- deny -------------------------------------------------------------------
    ("sudo ls", "deny", "sudo"),
    ("sudo", "deny", "sudo"),
    ("dd if=/dev/zero of=/dev/rdisk4", "deny", "dd"),
    ("mkfs.ext4 /dev/disk2s1", "deny", "mkfs"),
    ("diskutil list", "deny", "diskutil"),
    ("shutdown -h now", "deny", "shutdown"),
    ("reboot", "deny", "reboot"),
    ("killall Finder", "deny", "killall"),
    ("launchctl kickstart -k gui/1000/com.foo", "deny", "launchctl"),
    ("brew uninstall node", "deny", "brew uninstall"),
    ("brew remove node", "deny", "brew uninstall"),
    ("git clean -fdx", "deny", "git clean -f"),
    ("git clean -df", "deny", "git clean -f"),
    ("git clean --force -d", "deny", "git clean -f"),
    ("chmod -R 777 /", "deny", "chmod -R root"),
    ("chmod -Rf 755 /usr", "deny", "chmod -R root"),
    ("chown -R root:wheel /usr", "deny", "chmod -R root"),
    ("rm -rf /", "deny", "rm root path"),  # must deny even with rewrite on
    ("rm -rf /usr", "deny", "rm root path"),
    ("rm -rf /*", "deny", "rm root path"),
    ("echo hi | sudo tee /etc/hosts", "deny", "sudo"),  # pipe segment
    ("ls && sudo rm -rf x", "deny", "sudo"),  # && segment
    ("ls; sudo ls", "deny", "sudo"),  # ; segment
    ("FOO=1 sudo ls", "deny", "sudo"),  # env prefix skipped
    ("echo one\nsudo two", "deny", "sudo"),  # newline segment
    # --- rewrite ------------------------------------------------------------------
    ("rm file.txt", "rewrite", "trash file.txt"),
    ("rm -rf build", "rewrite", "trash build"),
    ("rm -fr tmp/", "rewrite", "trash tmp/"),
    ("rm -r old", "rewrite", "trash old"),
    ("rm -f x", "rewrite", "trash x"),
    ("/bin/rm -f x", "rewrite", "trash x"),
    ("rm a.txt && rm b.txt", "rewrite", "trash a.txt && trash b.txt"),
    ("rm *.log", "rewrite", "trash *.log"),  # glob preserved
    ("rm 'a b.txt'", "rewrite", "trash 'a b.txt'"),  # quoting preserved
    ("rm -v x", "rewrite", "trash -v x"),  # -v is a trash option too
    ("rm x > /dev/null", "rewrite", "trash x > /dev/null"),  # redirect kept
    ("echo a | rm b", "rewrite", "echo a | trash b"),  # only the rm segment rewrites
    ("rm -- -weird", "rewrite", "trash ./-weird"),  # dash-named file stays a file
    ("FOO=1 rm x", "rewrite", "FOO=1 trash x"),
]


@pytest.mark.parametrize(("cmd", "action", "expect"), TABLE)
def test_policy_table(cmd: str, action: str, expect: str):
    d = evaluate(cmd, PolicyConfig(), trash_available=True)
    assert d.action == action, f"{cmd!r} -> {d.action} ({d.rule}): {d.reason}"
    if action == "deny":
        assert expect in d.rule
        assert d.reason and d.hint
        assert d.cmd == cmd  # denied commands are reported unchanged
    elif action == "rewrite":
        assert d.cmd == expect
        assert "trash" in d.note
    else:
        assert d.cmd == cmd  # allow never touches the text


def test_deny_wins_over_rewrite_in_any_segment():
    d = evaluate("rm x && sudo ls", PolicyConfig(), trash_available=True)
    assert d.action == "deny"
    assert d.rule == "sudo"


def test_config_deny_regex_appended():
    cfg = PolicyConfig(deny=[r"^docker\s"])
    assert evaluate("docker ps", cfg, trash_available=True).action == "deny"
    assert evaluate("podman ps", cfg, trash_available=True).action == "allow"


def test_config_deny_regex_matches_any_segment():
    cfg = PolicyConfig(deny=["npm publish"])
    d = evaluate("git push && npm publish", cfg, trash_available=True)
    assert d.action == "deny"
    assert "policy.deny" in d.rule


def test_invalid_deny_regex_fails_closed():
    d = evaluate("ls", PolicyConfig(deny=["("]), trash_available=True)
    assert d.action == "deny"
    assert "invalid deny regex" in d.reason


def test_rewrite_disabled_allows_raw_rm():
    d = evaluate("rm -rf build", PolicyConfig(rewriteRmToTrash=False), trash_available=True)
    assert d.action == "allow"
    assert d.cmd == "rm -rf build"


def test_rewrite_disabled_still_denies_rm_on_root():
    d = evaluate("rm -rf /", PolicyConfig(rewriteRmToTrash=False), trash_available=True)
    assert d.action == "deny"
    assert d.rule == "rm root path"


def test_missing_trash_denies_rm_with_install_hint():
    d = evaluate("rm x", PolicyConfig(), trash_available=False)
    assert d.action == "deny"
    assert "brew install trash" in d.hint
    assert "rewriteRmToTrash" in d.hint


def test_missing_trash_does_not_affect_non_rm():
    assert evaluate("ls", PolicyConfig(), trash_available=False).action == "allow"


def test_real_machine_trash_available():
    """This dev box (and every target Mac per DEVELOPMENT.md) has /usr/bin/trash."""
    d = evaluate("rm x", PolicyConfig())  # trash_available resolved from PATH
    assert d.action == "rewrite"
