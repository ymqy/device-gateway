"""Shell policy engine (DESIGN.md §6): shlex deny check + libexec/rm PATH shim."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..core import paths
from ..core.config import PolicyConfig
from ..core.markdown import atomic_write
from . import fs_guard

Action = Literal["allow", "deny"]

_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_SUB_RE = re.compile(r"\$\(([^)]+)\)|`([^`]+)`")
_SEP_CHARS = frozenset(";&|()\n`")
_TRASH_SHORT = set("hsv")
_TRASH_LONG = {"--help", "--stopOnError", "--verbose"}
_SHELL_RUNNERS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_ROOT_PATHS = {
    "/", "/bin", "/sbin", "/usr", "/etc", "/var", "/tmp", "/opt", "/Users",
    "/home", "/root", "/System", "/Library", "/Applications", "/private", "/Volumes",
}


@dataclass(frozen=True)
class Decision:
    action: Action
    cmd: str
    rule: str = ""
    reason: str = ""
    hint: str = ""
    note: str = ""


def _lex_raw(cmd: str) -> list[str]:
    lex = shlex.shlex(cmd, posix=False, punctuation_chars=";&|()\n`")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    try:
        return list(lex)
    except ValueError:
        return cmd.split()


def _unquote(tok: str) -> str:
    try:
        parts = shlex.split(tok, posix=True)
        return parts[0] if parts else ""
    except ValueError:
        return tok.strip("\"'")


def _segments(cmd: str) -> list[list[str]]:
    out: list[list[str]] = []
    cur: list[str] = []
    for tok in _lex_raw(cmd):
        if tok and set(tok) <= _SEP_CHARS:
            if cur:
                out.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        out.append(cur)
    return out


def _unwrap_command(tokens: list[str]) -> tuple[str, str, list[str], bool]:
    """Strip wrappers (`VAR=val`, `env`, `command`, `exec`, `nohup`, `builtin`)."""
    i = 0
    bypass_path = False
    while i < len(tokens):
        base = tokens[i].rsplit("/", 1)[-1]
        if _ENV_ASSIGN.match(tokens[i]) or base in ("nohup", "builtin"):
            i += 1
        elif base == "env":
            i += 1
            while i < len(tokens) and (tokens[i].startswith("-") or _ENV_ASSIGN.match(tokens[i])):
                i += 2 if tokens[i] in ("-u", "-C", "--unset", "--chdir") else 1
        elif base == "exec":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                i += 2 if tokens[i] == "-a" else 1
        elif base == "command":
            j = i + 1
            while j < len(tokens) and tokens[j].startswith("-"):
                flags = tokens[j][1:]
                if "v" in flags or "V" in flags:
                    return tokens[i], "command", tokens[i + 1 :], False
                if "p" in flags:
                    bypass_path = True
                j += 1
            i = j
        else:
            break
    if i >= len(tokens):
        return "", "", [], False
    raw_first = tokens[i]
    bypass = bypass_path or ("/" in raw_first)
    return raw_first, raw_first.rsplit("/", 1)[-1], tokens[i + 1 :], bypass


def _is_root_path(arg: str) -> bool:
    if arg in ("/", "/*"):
        return True
    stripped = arg.rstrip("/")
    return stripped in _ROOT_PATHS and len(stripped) > 1


def _has_flag(args: list[str], chars: str, long_names: tuple[str, ...] = ()) -> bool:
    for a in args:
        if a == "--":
            break
        if a.startswith("--") and a in long_names:
            return True
        if (
            a.startswith("-")
            and not a.startswith("--")
            and a != "-"
            and any(c in chars for c in a[1:])
        ):
            return True
    return False


def _non_flag_args(args: list[str]) -> list[str]:
    out: list[str] = []
    after_dd = False
    for a in args:
        if a == "--" and not after_dd:
            after_dd = True
        elif after_dd or not a.startswith("-"):
            out.append(a)
    return out


def _targets_root(args: list[str]) -> bool:
    return any(_is_root_path(a) for a in _non_flag_args(args))


def _targets_protected(args: list[str]) -> bool:
    for a in _non_flag_args(args):
        if not a:
            continue
        p = Path(os.path.expanduser(a))
        while any(c in p.name for c in "*?[") and p != p.parent:
            p = p.parent
        if any(c in str(p) for c in "*?["):
            continue
        if p.is_absolute() and fs_guard.is_protected_path(Path(os.path.realpath(p))) is not None:
            return True
    return False


Rule = tuple[str, Callable[[str, list[str]], bool], str, str]

_DENY_TABLE: tuple[Rule, ...] = (
    ("sudo", lambda c, _: c == "sudo",
     "sudo escalates to root and bypasses the gateway's user-level controls",
     "Run the command without sudo (the gateway already executes as the logged-in user)."),
    ("dd", lambda c, _: c == "dd",
     "dd writes raw blocks to devices and can destroy data instantly",
     "Use a file-level tool, or run dd locally on the Mac."),
    ("mkfs", lambda c, _: c == "mkfs" or c.startswith("mkfs."),
     "mkfs reformats a volume, destroying all data on it",
     "Use Disk Utility on the Mac for formatting."),
    ("diskutil", lambda c, _: c == "diskutil",
     "diskutil mutates disks/volumes (erase, mount, partition)",
     "Read disk info with `df`/`mount` instead, or run diskutil locally."),
    ("shutdown", lambda c, _: c == "shutdown",
     "shutdown powers the Mac off and takes the gateway offline",
     "Ask the owner to shut the machine down physically."),
    ("reboot", lambda c, _: c == "reboot",
     "reboot interrupts this session and every running job",
     "Ask the owner to restart the machine."),
    ("killall", lambda c, _: c == "killall",
     "killall can terminate arbitrary user processes (including the gateway)",
     "Kill a specific pid with `kill <pid>` after `ps`/`pgrep`."),
    ("launchctl", lambda c, _: c == "launchctl",
     "launchctl mutates system/user services",
     "Service management is owner-only in v1."),
    ("git clean -f", lambda c, a: c == "git" and "clean" in a and _has_flag(a, "f", ("--force",)),
     "git clean -f permanently deletes untracked files (bypasses the trash shim)",
     "Use `git clean -nd` to preview, then delete specific paths with rm (routed to trash)."),
    ("brew uninstall", lambda c, a: c == "brew" and bool(set(a) & {"uninstall", "remove"}),
     "brew uninstall removes system-wide tooling",
     "Package management is owner-only in v1."),
    ("chmod -R root",
     lambda c, a: c in ("chmod", "chown") and _has_flag(a, "R") and _targets_root(a),
     "recursive chmod/chown on a root path can break the whole system",
     "Restrict recursive chmod/chown to a project directory inside your home."),
    ("rm root path", lambda c, a: c == "rm" and _targets_root(a),
     "rm on a root path (e.g. `rm -rf /`) is catastrophic",
     "Delete a specific subtree instead, e.g. `rm -rf ~/dev/project/build`."),
    ("protected path", lambda c, a: c in ("rm", "chmod", "chown") and _targets_protected(a),
     "mutating gateway state or credential directories (~/.ssh, ~/.cloudflared) is forbidden",
     "Keep operations outside credential and gateway state directories."),
)


def _nested_commands(raw_seg: list[str], first: str, args: list[str]) -> list[str]:
    nested: list[str] = []
    if first in _SHELL_RUNNERS:
        for idx, arg in enumerate(args):
            if arg == "--":
                break
            if arg.startswith("-") and "c" in arg[1:] and idx + 1 < len(args):
                nested.append(args[idx + 1])
                break
    for tok in raw_seg:
        if not tok.startswith("'"):
            for m in _SUB_RE.finditer(tok):
                nested.append(m.group(1) if m.group(1) is not None else m.group(2))
    return nested


def _iter_commands(cmd: str, depth: int = 0) -> Iterator[tuple[str, str, list[str], bool]]:
    for seg in _segments(cmd):
        raw_first, first, args, bypass = _unwrap_command([_unquote(t) for t in seg])
        if not first:
            continue
        yield raw_first, first, args, bypass
        if depth < 3:
            for sub in _nested_commands(seg, first, args):
                yield from _iter_commands(sub, depth + 1)


def _extra_rule(pattern: str, reason: str, hint: str) -> Rule:
    return (f"policy.deny: {pattern}", lambda *_: True, reason, hint)


def _deny_extra(cmd: str, policy: PolicyConfig) -> Rule | None:
    for pattern in policy.deny:
        try:
            if re.search(pattern, cmd):
                return _extra_rule(
                    pattern,
                    f"command matches the configured deny pattern {pattern!r}",
                    "Adjust the `policy.deny` list in config.jsonc if this is intentional.",
                )
        except re.error as exc:
            return _extra_rule(
                pattern,
                f"invalid deny regex {pattern!r}: {exc}",
                "Fix the pattern in `policy.deny` (Python `re` syntax).",
            )
    return None


def _filter_rm_args(args: list[str]) -> list[str]:
    """Strip unsupported `rm` flags and guard `--` dash-prefixed filenames for `trash`."""
    out: list[str] = []
    after_dd = False
    for arg in args:
        if after_dd:
            out.append("./" + arg if arg.startswith("-") and arg != "-" else arg)
        elif arg == "--":
            after_dd = True
        elif arg.startswith("-") and arg != "-":
            if arg.startswith("--"):
                if arg in _TRASH_LONG:
                    out.append(arg)
            elif kept := "".join(c for c in arg[1:] if c in _TRASH_SHORT):
                out.append(f"-{kept}")
        else:
            out.append(arg)
    return out


def shell_env(policy: PolicyConfig) -> dict[str, str]:
    """Environment for spawned shells: `os.environ` copy + rm-shim PATH prepend."""
    env = os.environ.copy()
    if policy.rewriteRmToTrash and shutil.which("trash") is not None:
        shim_dir = str(ensure_rm_shim().parent)
        env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}" if env.get("PATH") else shim_dir
    return env


def ensure_rm_shim() -> Path:
    """Create or refresh the executable `<DG_HOME>/libexec/rm` shim (mode 0755)."""
    shim = paths.rm_shim_path()
    body = (
        f"#!{sys.executable}\n"
        "from device_gateway.guard.shell_policy import rm_shim_main\n"
        "rm_shim_main()\n"
    )
    if not shim.exists() or shim.read_text(encoding="utf-8") != body:
        atomic_write(shim, body, mode=0o755)
    elif (shim.stat().st_mode & 0o755) != 0o755:
        os.chmod(shim, 0o755)
    return shim


def rm_shim_main() -> None:
    """Runtime `PATH`-prepended `rm` entrypoint: enforces deny table, runs `trash`."""
    shim_dir = str(paths.rm_shim_path().parent)
    search_path = os.pathsep.join(
        p for p in os.environ.get("PATH", "").split(os.pathsep) if p and p != shim_dir
    )
    trash_bin = shutil.which("trash", path=search_path)
    if not trash_bin:
        sys.stderr.write("rm blocked: trash CLI not found on PATH\n")
        sys.exit(127)
    args = sys.argv[1:]
    for a in _non_flag_args(args):
        if not a:
            continue
        resolved = Path(os.path.realpath(os.path.expanduser(a)))
        if (
            _is_root_path(a)
            or _is_root_path(str(resolved))
            or fs_guard.is_protected_path(resolved) is not None
        ):
            sys.stderr.write("rm denied by policy on protected/root path\n")
            sys.exit(1)
    if any(rule[1]("rm", args) for rule in _DENY_TABLE):
        sys.stderr.write("rm denied by policy on protected/root path\n")
        sys.exit(1)
    clean = _filter_rm_args(args)
    if not clean:
        sys.exit(0)
    os.execv(trash_bin, [trash_bin, *clean])


def evaluate(
    cmd: str,
    policy: PolicyConfig,
    *,
    trash_available: bool | None = None,
) -> Decision:
    """Evaluate one shell command against the policy."""
    if extra := _deny_extra(cmd, policy):
        name, _, reason, hint = extra
        return Decision(action="deny", cmd=cmd, rule=name, reason=reason, hint=hint)

    commands = list(_iter_commands(cmd))
    for _, first, args, _ in commands:
        for rule in _DENY_TABLE:
            if rule[1](first, args):
                return Decision(
                    action="deny", cmd=cmd, rule=rule[0], reason=rule[2], hint=rule[3]
                )

    if not policy.rewriteRmToTrash:
        return Decision(action="allow", cmd=cmd)

    rm_cmds = [(raw, bypass) for raw, first, _, bypass in commands if first == "rm"]
    if any(bypass for _, bypass in rm_cmds):
        bad = next(raw for raw, bypass in rm_cmds if bypass)
        label = bad if "/" in bad else f"command -p {bad}"
        return Decision(
            action="deny",
            cmd=cmd,
            rule="direct rm path",
            reason=f"{label} bypasses the Trash PATH shim",
            hint=(
                "Use bare `rm` (without a directory path or `command -p`) "
                "so deleted items move to macOS Trash."
            ),
        )
    if not rm_cmds:
        return Decision(action="allow", cmd=cmd)

    if trash_available is None:
        trash_available = shutil.which("trash") is not None
    if not trash_available:
        return Decision(
            action="deny",
            cmd=cmd,
            rule="rm without trash",
            reason="rm is routed to `trash`, but the trash CLI was not found on PATH",
            hint="Install it with `brew install trash`, or set policy.rewriteRmToTrash=false.",
        )

    return Decision(
        action="allow",
        cmd=cmd,
        note="policy: rm routed to trash via PATH shim (items move to ~/.Trash)",
    )
