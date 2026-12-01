"""Shell policy engine (DESIGN.md section 6, layer 2): deny table + rm -> trash rewrite.

`evaluate(cmd, policy)` is a pure function of (command text, policy config,
trash availability) so the whole table is covered by table-driven unit tests.

Rules:
- The command is split into segments on `|`, `||`, `&&`, `;` and newlines; the
  FIRST command of every segment is matched against the deny table (leading
  `VAR=value` assignments are skipped, path prefixes reduce to the basename).
- Deny always wins over rewrite; `policy.deny` regexes are appended to the
  built-in table and fail closed (an invalid regex denies rather than allows).
- With `rewriteRmToTrash` (default), a segment starting with `rm` (also
  `/bin/rm` etc.) is rewritten to `trash`; flags trash does not support
  (-r/-R/-f/...; macOS /usr/bin/trash only knows -h/-s/-v) are dropped. If the
  `trash` CLI is missing, rm is denied with an install hint.
- `rm` targeting a root path (`/`, `/usr`, ...) is denied even with rewrite on.
- Overwrite redirects (`>`) are NOT intercepted: accepted in v1 by design.

Known v1 limits (documented deviations): segment splitting is not quote-aware
(a quoted `|`/`;` inside an argument splits the segment early - that can only
add segments, never hide a leading command), and rm reached through
`xargs`/`find -exec` is not rewritten.
"""

from __future__ import annotations

import re
import shlex
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from .config import PolicyConfig

Action = Literal["allow", "deny", "rewrite"]

# separators kept in the split output so the command can be reassembled verbatim
_SEPARATORS = re.compile(r"(\|\||&&|[;\n|])")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=[^\s]*$")
# leading rm token: optional leading whitespace + env assignments, optional path prefix
_RM_HEAD = re.compile(r"^([ \t]*(?:[A-Za-z_][A-Za-z0-9_]*=[^\s]*[ \t]+)*)(?:[^\s]*/)?rm(?=[ \t]|$)")
_SHORT_FLAG = re.compile(r"(?<=\s)-([A-Za-z]+)(?=[ \t]|$)")
_LONG_FLAG = re.compile(r"(?<=\s)--[A-Za-z][A-Za-z0-9-]*(?=[ \t]|$)")
_DASHDASH = re.compile(r"(?<=\s)--(?=[ \t]|$)")

# macOS /usr/bin/trash only understands these (see `man trash`)
_TRASH_SHORT = set("hsv")
_TRASH_LONG = {"--help", "--stopOnError", "--verbose"}

# depth-1 paths: "root paths" for rm and recursive chmod/chown (DESIGN.md section 6)
_ROOT_PATHS = {
    "/", "/bin", "/sbin", "/usr", "/etc", "/var", "/tmp", "/opt", "/Users",
    "/home", "/root", "/System", "/Library", "/Applications", "/private", "/Volumes",
}


@dataclass(frozen=True)
class Decision:
    """Outcome of policy evaluation. `cmd` is the command to execute (rewritten
    when action == "rewrite", otherwise the original text)."""

    action: Action
    cmd: str
    rule: str = ""
    reason: str = ""
    hint: str = ""
    note: str = ""


def _is_root_path(arg: str) -> bool:
    """True for `/`, `/*` and depth-1 system paths like `/usr` or `/Users/`."""
    if arg in ("/", "/*"):
        return True
    stripped = arg.rstrip("/")
    return stripped in _ROOT_PATHS and len(stripped) > 1


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()  # unbalanced quotes: best-effort for analysis


def _first_command(tokens: list[str]) -> tuple[str, list[str]]:
    """(basename of the first command, remaining args), skipping VAR=value prefixes."""
    i = 0
    while i < len(tokens) and _ENV_ASSIGN.match(tokens[i]):
        i += 1
    if i >= len(tokens):
        return "", []
    cmd = tokens[i]
    return cmd.rsplit("/", 1)[-1], tokens[i + 1 :]


def _has_flag(args: list[str], chars: str, long_names: tuple[str, ...] = ()) -> bool:
    for a in args:
        if a.startswith("--"):
            if a in long_names:
                return True
        elif a.startswith("-") and a != "-" and any(c in chars for c in a[1:]):
            return True
    return False


def _targets_root(args: list[str]) -> bool:
    return any(not a.startswith("-") and _is_root_path(a) for a in args)


# --- deny table (table-driven: name + matcher + reason + hint) -------------------

Rule = tuple[str, Callable[[str, list[str]], bool], str, str]

_DENY_TABLE: tuple[Rule, ...] = (
    (
        "sudo",
        lambda cmd, args: cmd == "sudo",
        "sudo escalates to root and bypasses the gateway's user-level controls",
        "Run the command without sudo (the gateway already executes as the logged-in user).",
    ),
    (
        "dd",
        lambda cmd, args: cmd == "dd",
        "dd writes raw blocks to devices and can destroy data instantly",
        "Use a file-level tool, or run dd locally on the Mac.",
    ),
    (
        "mkfs",
        lambda cmd, args: cmd == "mkfs" or cmd.startswith("mkfs."),
        "mkfs reformats a volume, destroying all data on it",
        "Use Disk Utility on the Mac for formatting.",
    ),
    (
        "diskutil",
        lambda cmd, args: cmd == "diskutil",
        "diskutil mutates disks/volumes (erase, mount, partition)",
        "Read disk info with `df`/`mount` instead, or run diskutil locally.",
    ),
    (
        "shutdown",
        lambda cmd, args: cmd == "shutdown",
        "shutdown powers the Mac off and takes the gateway offline",
        "Ask the owner to shut the machine down physically.",
    ),
    (
        "reboot",
        lambda cmd, args: cmd == "reboot",
        "reboot interrupts this session and every running job",
        "Ask the owner to restart the machine.",
    ),
    (
        "killall",
        lambda cmd, args: cmd == "killall",
        "killall can terminate arbitrary user processes (including the gateway)",
        "Kill a specific pid with `kill <pid>` after `ps`/`pgrep`.",
    ),
    (
        "launchctl",
        lambda cmd, args: cmd == "launchctl",
        "launchctl mutates system/user services",
        "Service management is owner-only in v1.",
    ),
    (
        "git clean -f",
        lambda cmd, args: cmd == "git" and "clean" in args and _has_flag(args, "f", ("--force",)),
        "git clean -f permanently deletes untracked files (bypasses the trash rewrite)",
        "Use `git clean -nd` to preview, then delete specific paths with rm (rewritten to trash).",
    ),
    (
        "brew uninstall",
        lambda cmd, args: cmd == "brew" and bool(set(args) & {"uninstall", "remove"}),
        "brew uninstall removes system-wide tooling",
        "Package management is owner-only in v1.",
    ),
    (
        "chmod -R root",
        lambda cmd, args: (
            cmd in ("chmod", "chown") and _has_flag(args, "R") and _targets_root(args)
        ),
        "recursive chmod/chown on a root path can break the whole system",
        "Restrict recursive chmod/chown to a project directory inside your home.",
    ),
    (
        "rm root path",
        lambda cmd, args: cmd == "rm" and _targets_root(args),
        "rm on a root path (e.g. `rm -rf /`) is catastrophic",
        "Delete a specific subtree instead, e.g. `rm -rf ~/dev/project/build`.",
    ),
)


def _deny_rule(segment: str) -> Rule | None:
    tokens = _tokens(segment)
    first, args = _first_command(tokens)
    if not first:
        return None
    for rule in _DENY_TABLE:
        if rule[1](first, args):
            return rule
    return None


def _deny_extra(cmd: str, policy: PolicyConfig) -> Rule | None:
    """User regexes match the whole command; an invalid regex fails closed."""
    for pattern in policy.deny:
        try:
            if re.search(pattern, cmd):
                return (
                    f"policy.deny: {pattern}",
                    lambda *_: True,
                    f"command matches the configured deny pattern {pattern!r}",
                    "Adjust the `policy.deny` list in config.jsonc if this is intentional.",
                )
        except re.error as exc:
            return (
                f"policy.deny: {pattern}",
                lambda *_: True,
                f"invalid deny regex {pattern!r}: {exc}",
                "Fix the pattern in `policy.deny` (Python `re` syntax).",
            )
    return None


# --- rm -> trash rewrite ----------------------------------------------------------


def _fix_short_flags(seg: str) -> str:
    def repl(m: re.Match[str]) -> str:
        keep = "".join(c for c in m.group(1) if c in _TRASH_SHORT)
        return f"-{keep}" if keep else ""

    return _SHORT_FLAG.sub(repl, seg)


def _drop_foreign_long_flags(seg: str) -> str:
    return _LONG_FLAG.sub(lambda m: m.group(0) if m.group(0) in _TRASH_LONG else "", seg)


def _rewrite_segment(seg: str) -> str | None:
    """Rewrite a segment whose first command is rm to trash; None if not rm."""
    tokens = _tokens(seg)
    first, _ = _first_command(tokens)
    if first != "rm":
        return None
    if not _RM_HEAD.match(seg):
        # rm reached via something the textual rewrite cannot anchor safely
        # (e.g. a quoted command name); leave it alone rather than guess.
        return None
    out = _RM_HEAD.sub(r"\1trash", seg, count=1)
    # `--` is not a trash option: drop it, and make following dash-named files
    # explicit paths so trash treats them as files, not flags.
    m = _DASHDASH.search(out)
    if m:
        out, tail = out[: m.start()], out[m.end() :]
        tail = re.sub(r"(?<=\s)-(?=\S)", "./-", tail)
    else:
        tail = ""
    head = _drop_foreign_long_flags(_fix_short_flags(out))
    return re.sub(r"[ \t]{2,}", " ", head + tail)


# --- entry point -------------------------------------------------------------------


def evaluate(
    cmd: str,
    policy: PolicyConfig,
    *,
    trash_available: bool | None = None,
) -> Decision:
    """Evaluate one shell command against the policy. Pure: `trash_available`
    defaults to a PATH lookup so tests can inject it."""
    parts = _SEPARATORS.split(cmd)  # even indices: segments; odd: separators
    segments = parts[::2]

    denied = _deny_extra(cmd, policy) or next(
        (r for seg in segments for r in [_deny_rule(seg)] if r), None
    )
    if denied is not None:
        name, _, reason, hint = denied
        return Decision(action="deny", cmd=cmd, rule=name, reason=reason, hint=hint)

    if not policy.rewriteRmToTrash:
        return Decision(action="allow", cmd=cmd)

    rewritten = [_rewrite_segment(seg) for seg in segments]
    if all(r is None for r in rewritten):
        return Decision(action="allow", cmd=cmd)

    if trash_available is None:
        trash_available = shutil.which("trash") is not None
    if not trash_available:
        return Decision(
            action="deny",
            cmd=cmd,
            rule="rm without trash",
            reason="rm would be rewritten to `trash`, but the trash CLI was not found on PATH",
            hint=(
                "Install it with `brew install trash`, "
                "or set policy.rewriteRmToTrash=false to allow raw rm."
            ),
        )

    new_segments = [r if r is not None else seg for seg, r in zip(segments, rewritten, strict=True)]
    separators = parts[1::2]
    rebuilt = "".join(
        seg + (separators[i] if i < len(separators) else "")
        for i, seg in enumerate(new_segments)
    )
    return Decision(
        action="rewrite",
        cmd=rebuilt,
        rule="rm -> trash",
        note="policy: rm rewritten to trash (items move to ~/.Trash instead of being deleted)",
    )
