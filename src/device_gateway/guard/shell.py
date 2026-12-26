"""Shell policy engine, bidirectional secret scrubber, and libexec/rm PATH shim."""

from __future__ import annotations

import contextlib
import os
import plistlib
import re
import secrets
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..core import config as paths
from ..core.config import PolicyConfig
from ..core.utils import atomic_write
from . import paths as fs_guard

Action = Literal["allow", "deny"]

# --- Bidirectional Secret Scrubber (Audit Inputs & Outbound Tool Results) ----------

_URL_CRED_RE = re.compile(
    r"\b(https?|ftp|ssh|postgres(?:ql)?|mysql|redis)://([^:/@\s\"'\\]+):([^@\s\"'\\]+)@"
)
_AUTH_HDR_RE = re.compile(
    r"((?:proxy-)?authorization\s*[:=]\s*(?:bearer|basic|token)\s+)([^\s\"',;)}\]\\]+)",
    re.IGNORECASE,
)
_SENSITIVE_ENV_RE = re.compile(
    r"(\b[A-Za-z_][A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|"
    r"ACCESS_KEY|PRIVATE_KEY|COOKIE|CREDENTIAL)\s*=\s*)"
    r"(?:\"[^\"\r\n\\]*\"|'[^'\r\n\\]*'|[^\s\"',;)}\]\\]+)",
    re.IGNORECASE,
)
_SENSITIVE_FLAG_RE = re.compile(
    r"(--(?:token|api-key|apikey|secret|password|passwd|auth-token|"
    r"access-token|bearer|client-secret)(?:=|\s+))"
    r"(?:\"[^\"\r\n\\]*\"|'[^'\r\n\\]*'|[^\s\"',;)}\]\\]+)",
    re.IGNORECASE,
)
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})\b"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_PEM_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)


def scrub_egress_text(text: str) -> str:
    """Mask private keys, tokens, JWTs, and sensitive credentials in outbound tool text."""
    if not text:
        return text
    redacted = _PEM_KEY_RE.sub("[REDACTED PRIVATE KEY]", text)
    redacted = _URL_CRED_RE.sub(r"\1://\2:***@", redacted)
    redacted = _AUTH_HDR_RE.sub(r"\1***", redacted)
    redacted = _SENSITIVE_ENV_RE.sub(r"\1***", redacted)
    redacted = _SENSITIVE_FLAG_RE.sub(r"\1***", redacted)
    redacted = _KNOWN_TOKEN_RE.sub("***", redacted)
    redacted = _JWT_RE.sub("***", redacted)
    return redacted


def redact_command_secrets(cmd: str, max_chars: int = 800) -> str:
    """Redact credentials/tokens from a shell command while keeping structure readable."""
    redacted = scrub_egress_text(cmd)
    if len(redacted) > max_chars:
        return redacted[:max_chars] + f"... ({len(redacted)} chars)"
    return redacted


# --- Shell Policy Engine -----------------------------------------------------------

_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_SUB_RE = re.compile(r"\$\(([^)]+)\)|`([^`]+)`")
_REDIR_TOKEN_RE = re.compile(r"^(?:\d*>>?|\d*>\|?|&>>?)(.*)$")
_SEP_CHARS = frozenset(";&|()\n`")
_TRASH_SHORT = set("hsv")
_TRASH_LONG = {"--help", "--stopOnError", "--verbose"}
_SHELL_RUNNERS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})

_LAUNCHCTL_READONLY = frozenset(
    {
        "list",
        "print",
        "print-disabled",
        "blame",
        "dumpstate",
        "managerpid",
        "manageruid",
        "managername",
        "version",
        "help",
    }
)
_LAUNCHCTL_USER_MUTATE = frozenset(
    {
        "bootstrap",
        "bootout",
        "kickstart",
        "enable",
        "disable",
        "kill",
        "load",
        "unload",
        "start",
        "stop",
        "remove",
        "submit",
    }
)
_PROTECTED_LAUNCHD_LABELS = frozenset(
    {
        "io.local.devicegateway",
        "io.local.dg-tunnel",
    }
)
_SYSTEM_LAUNCHD_PREFIXES = (
    "/system/",
    "/library/launchdaemons",
    "/library/launchagents",
)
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


def _normalize_candidate_path(raw: str, *, base: Path | None = None) -> Path | None:
    if not raw or raw.startswith("-") or "://" in raw or "\x00" in raw or "\n" in raw:
        return None
    if len(raw) > 1024:
        return None
    if raw.startswith(("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/fd/", "&")):
        return None
    looks_path = (
        raw.startswith(
            ("/", "~", "./", "../", ".ssh/", ".cloudflared/", ".aws/", ".gnupg/", ".config/")
        )
        or "/.ssh" in raw
        or "/.cloudflared" in raw
        or "/.config/device-gateway" in raw
        or "/.device-gateway" in raw
    )
    if not looks_path and base is None:
        return None
    try:
        p = Path(os.path.expanduser(raw))
        if not p.is_absolute():
            if not looks_path and base is None:
                return None
            p = (base or Path.cwd()) / p
        while any(c in p.name for c in "*?[") and p != p.parent:
            p = p.parent
        if any(c in str(p) for c in "*?["):
            return None
        return Path(os.path.realpath(p))
    except (OSError, ValueError):
        return None


def _targets_root(args: list[str]) -> bool:
    return any(_is_root_path(a) for a in _non_flag_args(args))


def _targets_protected(args: list[str]) -> bool:
    for a in _non_flag_args(args):
        resolved = _normalize_candidate_path(a)
        if resolved is not None and fs_guard.is_protected_path(resolved) is not None:
            return True
    return False


def _extract_redirection_targets(args: list[str]) -> list[str]:
    targets: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        m = _REDIR_TOKEN_RE.match(tok)
        if m is not None:
            rest = m.group(1).strip()
            if rest and not rest.startswith("&"):
                targets.append(rest)
            elif not rest and i + 1 < len(args) and not args[i + 1].startswith("&"):
                targets.append(args[i + 1])
                i += 1
        i += 1
    return targets


def _check_command_paths(
    first: str,
    args: list[str],
    *,
    cwd: Path | None = None,
    rules: list[fs_guard.PathRule] | None = None,
) -> Decision | None:
    """Enforce `Zone.SECRET` and `path_rules` across all shell arguments and output redirections."""
    active_rules = fs_guard.load_path_rules() if rules is None else rules

    # 1. Output redirections (> / >>) and `tee` targets require write permission
    write_candidates = _extract_redirection_targets(args)
    if first == "tee":
        write_candidates.extend(_non_flag_args(args))

    for raw in write_candidates:
        resolved = _normalize_candidate_path(raw, base=cwd or Path.cwd())
        if resolved is None:
            continue
        zone, detail = fs_guard.classify_path(resolved)
        if zone == fs_guard.Zone.SECRET:
            return Decision(
                action="deny",
                cmd="",
                rule="protected path",
                reason=f"writing to protected path is forbidden ({detail})",
                hint="Keep operations outside credential and gateway state directories.",
            )
        matched = (
            None
            if fs_guard._in_worktrees(resolved)
            else fs_guard.match_path_rule(resolved, active_rules)
        )
        if matched is not None and matched.access in (
            fs_guard.AccessLevel.NONE,
            fs_guard.AccessLevel.READ,
        ):
            return Decision(
                action="deny",
                cmd="",
                rule="directory rule",
                reason=(
                    f"shell write to {raw} denied by directory rule "
                    f"({matched.path} = {matched.access.value})"
                ),
                hint="Adjust directory permissions in the Console if write access is intended.",
            )
        if matched is None and zone == fs_guard.Zone.RED:
            return Decision(
                action="deny",
                cmd="",
                rule="red zone write",
                reason=f"shell redirection into protected red zone denied ({detail})",
                hint="Write inside ~/dev, ~/Desktop, ~/Downloads, or /tmp.",
            )

    # 2. Path-like operands on file-accessing commands cannot touch Zone.SECRET or `none` rules
    if first in ("echo", "printf"):
        return None
    for raw in args:
        clean = raw.split("=", 1)[1] if ("=" in raw and raw.startswith("-")) else raw
        resolved = _normalize_candidate_path(clean, base=cwd)
        if resolved is None:
            continue
        if reason := fs_guard.is_protected_path(resolved, allow_read_job_logs=True):
            return Decision(
                action="deny",
                cmd="",
                rule="protected path",
                reason=f"accessing protected path in shell is forbidden ({reason})",
                hint=(
                    "Credential and gateway state directories (~/.ssh, ~/.cloudflared) are locked."
                ),
            )
        if not fs_guard._in_worktrees(resolved) and fs_guard.is_denied_by_rule(
            resolved, active_rules
        ):
            matched = fs_guard.match_path_rule(resolved, active_rules)
            m_path = matched.path if matched else str(resolved)
            return Decision(
                action="deny",
                cmd="",
                rule="directory rule",
                reason=f"shell access denied by directory rule ({m_path} = none)",
                hint="Adjust directory permissions in the Console if access is intended.",
            )
    return None


def _targets_red_or_anchor(args: list[str]) -> bool:
    for a in _non_flag_args(args):
        if not a or (not a.startswith("/") and not a.startswith("~")):
            continue
        has_glob = any(c in a for c in "*?[")
        p = Path(os.path.expanduser(a))
        while any(c in p.name for c in "*?[") and p != p.parent:
            p = p.parent
        if any(c in str(p) for c in "*?["):
            continue
        if has_glob:
            resolved = fs_guard.resolve_target_path(str(p), follow_leaf=False)
            zone, _ = fs_guard.classify_path(resolved)
            if zone in (fs_guard.Zone.SECRET, fs_guard.Zone.RED):
                return True
        elif fs_guard.check_delete_target(str(p), check_disk_state=False) is not None:
            return True
    return False


def _is_protected_launchd_label(label: str) -> bool:
    clean = label.strip().lower()
    if clean.endswith(".plist"):
        clean = clean[:-6]
    return (
        clean in _PROTECTED_LAUNCHD_LABELS
        or clean.endswith((".devicegateway", ".dg-tunnel"))
        or clean.startswith("com.apple.")
    )


def _launchctl_denied(args: list[str]) -> bool:
    sub_idx: int | None = None
    sub = ""
    for i, tok in enumerate(args):
        if tok == "--":
            continue
        if not tok.startswith("-"):
            sub_idx = i
            sub = tok.lower()
            break
    if sub_idx is None:
        return False
    if sub in _LAUNCHCTL_READONLY:
        return False
    if sub not in _LAUNCHCTL_USER_MUTATE:
        return True

    targets = _non_flag_args(args[sub_idx + 1 :])
    if not targets:
        return True
    if (
        sub == "bootout"
        and len(targets) == 1
        and targets[0].lower().startswith(("gui/", "user/"))
        and targets[0].count("/") < 2
    ):
        return True

    for tok in targets:
        if any(c in tok for c in "*?["):
            return True
        low = tok.lower()
        if low == "system" or low.startswith(("system/", "pid/", "login/")):
            return True
        if low.startswith(_SYSTEM_LAUNCHD_PREFIXES):
            return True

        if tok.startswith(("/", "~")) or low.endswith(".plist"):
            resolved = Path(os.path.realpath(os.path.expanduser(tok)))
            if str(resolved).lower().startswith(_SYSTEM_LAUNCHD_PREFIXES):
                return True
            if _is_protected_launchd_label(resolved.name):
                return True
            if resolved.is_file():
                with contextlib.suppress(OSError, ValueError, plistlib.InvalidFileException):
                    plist = plistlib.loads(resolved.read_bytes())
                    if isinstance(plist, dict) and _is_protected_launchd_label(
                        str(plist.get("Label") or "")
                    ):
                        return True
            continue

        parts = tok.split("/")
        if len(parts) >= 3 and parts[0].lower() in ("gui", "user"):
            if _is_protected_launchd_label("/".join(parts[2:])):
                return True
        elif _is_protected_launchd_label(tok):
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
    ("launchctl", lambda c, a: c == "launchctl" and _launchctl_denied(a),
     "launchctl cannot mutate system/Apple services, system domains, or core gateway/tunnel agents",
     "Read-only queries and third-party user LaunchAgents are allowed; keep com.apple.*, "
     "system/, io.local.devicegateway, and io.local.dg-tunnel untouched."),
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
    ("hard delete", lambda c, _: c in ("unlink", "srm", "shred"),
     "unlink/srm/shred permanently deletes files and bypasses the Trash shim",
     "Use `rm <path>` so deleted items move safely to macOS Trash."),
    ("find -delete", lambda c, a: c == "find" and "-delete" in a,
     "find -delete permanently deletes files and bypasses the Trash shim",
     "Use `find ... -print0 | xargs -0 rm` so deleted items move safely to macOS Trash."),
    ("git reset --hard", lambda c, a: c == "git" and "reset" in a and "--hard" in a,
     "git reset --hard permanently discards uncommitted changes",
     "Use `git stash push -u` or `git switch` instead."),
    ("rm red zone", lambda c, a: c == "rm" and _targets_red_or_anchor(a),
     "deleting inside red zones, workspace anchors, or git repo roots is forbidden",
     "Delete specific files/subdirs inside ~/Desktop, ~/Downloads, ~/dev, or /tmp instead."),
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


def trash_or_vault_available() -> bool:
    """True when `trash` CLI exists (macOS) or platform uses snapshot trash vault (Linux)."""
    return shutil.which("trash") is not None or sys.platform.startswith("linux")


def shell_env(policy: PolicyConfig) -> dict[str, str]:
    """Environment for spawned shells: `os.environ` copy + rm-shim PATH prepend."""
    env = os.environ.copy()
    env["DG_RM_MAX_FILES"] = str(policy.maxRmBatchFiles)
    if policy.rewriteRmToTrash and trash_or_vault_available():
        shim_dir = str(ensure_rm_shim().parent)
        env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}" if env.get("PATH") else shim_dir
    return env


def ensure_rm_shim() -> Path:
    """Create or refresh the executable `<DG_HOME>/libexec/rm` shim (mode 0755)."""
    shim = paths.rm_shim_path()
    body = (
        f"#!{sys.executable}\n"
        "from device_gateway.guard.shell import rm_shim_main\n"
        "rm_shim_main()\n"
    )
    if not shim.exists() or shim.read_text(encoding="utf-8") != body:
        atomic_write(shim, body, mode=0o755)
    elif (shim.stat().st_mode & 0o755) != 0o755:
        os.chmod(shim, 0o755)
    return shim


def _count_yellow_files(target: Path, limit: int) -> int:
    if not os.path.lexists(target):
        return 0
    zone, _ = fs_guard.classify_path(target)
    if zone == fs_guard.Zone.GREEN:
        return 0
    if target.is_symlink() or not target.is_dir():
        return 1
    count = 0
    for _root, dirs, files in os.walk(target, followlinks=False):
        dirs[:] = [d for d in dirs if d not in fs_guard.CACHE_DIR_NAMES]
        count += len(files)
        if count > limit:
            return count
    return count


def _parse_rm_args(
    argv: list[str],
) -> tuple[bool, bool, bool, bool, bool, list[str], str | None]:
    """Parse standard POSIX `rm` flags: `(force, recursive, dir_only, verbose, help, ops, err)`."""
    force = recursive = dir_only = verbose = help_req = False
    operands: list[str] = []
    after_dd = False
    for arg in argv:
        if after_dd or arg == "-" or not arg.startswith("-"):
            operands.append(arg)
            continue
        if arg == "--":
            after_dd = True
            continue
        if arg.startswith("--"):
            if arg == "--force":
                force = True
            elif arg == "--recursive":
                recursive = True
            elif arg == "--dir":
                dir_only = True
            elif arg == "--verbose":
                verbose = True
            elif arg == "--help":
                help_req = True
            else:
                return (
                    force,
                    recursive,
                    dir_only,
                    verbose,
                    help_req,
                    operands,
                    f"rm: illegal option {arg}",
                )
            continue
        for ch in arg[1:]:
            if ch == "f":
                force = True
            elif ch in ("r", "R"):
                recursive = True
            elif ch == "d":
                dir_only = True
            elif ch == "v":
                verbose = True
            elif ch == "h":
                help_req = True
            elif ch in ("i", "I", "P", "W"):
                continue
            else:
                return (
                    force,
                    recursive,
                    dir_only,
                    verbose,
                    help_req,
                    operands,
                    f"rm: illegal option -- {ch}",
                )
    return force, recursive, dir_only, verbose, help_req, operands, None


def _move_to_vault(target: Path) -> Path:
    vault = paths.snapshot_trash_dir()
    vault.mkdir(parents=True, exist_ok=True)
    dest = vault / f"{secrets.token_hex(4)}_{target.name}"
    if target.is_symlink():
        try:
            os.rename(target, dest)
        except OSError:
            os.symlink(os.readlink(target), dest)
            target.unlink()
        return dest
    shutil.move(str(target), str(dest))
    return dest


def _move_one_recoverable(
    target: Path, *, trash_bin: str | None, trash_dir: Path, verbose: bool
) -> Path | None:
    if trash_bin:
        before: set[str] = set()
        with contextlib.suppress(OSError):
            if trash_dir.is_dir():
                before = set(os.listdir(trash_dir))
        args = [trash_bin, *(["-v"] if verbose else []), str(target)]
        res = subprocess.run(args, capture_output=not verbose, check=False)  # noqa: S603
        if res.returncode == 0:
            after: list[str] = []
            with contextlib.suppress(OSError):
                if trash_dir.is_dir():
                    after = sorted(set(os.listdir(trash_dir)) - before)
            match = next((n for n in after if n == target.name), None)
            if match is None:
                match = next((n for n in after if n.startswith(target.stem)), None)
            cand = (trash_dir / match) if match else (trash_dir / target.name)
            return cand if os.path.lexists(cand) else None

    dest = _move_to_vault(target)
    if verbose:
        sys.stdout.write(f"{dest}\n")
    return dest


def _record_trashed_moves(moves: list[tuple[Path, Path | None]]) -> None:
    if not moves or not paths.gateway_db().exists():
        return
    from ..core.db import GatewayDB
    from .snapshots import SnapshotStore

    with contextlib.suppress(Exception):
        db = GatewayDB(paths.gateway_db())
        try:
            store = SnapshotStore(db)
            for orig, dest in moves:
                store.record_trash_move(orig, dest)
        finally:
            db.close()


def rm_shim_main() -> None:
    """Runtime POSIX `rm` adapter: enforces 4-zone & batch guards with dual-tier Trash recovery."""
    force, recursive, dir_only, verbose, help_req, operands, flag_err = _parse_rm_args(sys.argv[1:])
    if help_req:
        sys.stdout.write("usage: rm [-f | -i] [-dPRrvW] file ...\n")
        sys.exit(0)
    if flag_err:
        sys.stderr.write(f"{flag_err}\n")
        sys.exit(2)
    if not operands:
        sys.exit(0 if force else 1)

    cwd = Path.cwd()
    active_rules = fs_guard.load_path_rules()
    validated: list[tuple[str, Path]] = []
    for raw in operands:
        if not raw:
            continue
        target = fs_guard.resolve_target_path(raw, base=cwd, follow_leaf=False)
        if (
            _is_root_path(raw)
            or _is_root_path(str(target))
            or fs_guard.is_protected_path(target) is not None
        ):
            sys.stderr.write("rm denied by policy on protected/root path\n")
            sys.exit(1)
        if violation := fs_guard.check_delete_target(
            raw, cwd=cwd, check_disk_state=True, rules=active_rules
        ):
            sys.stderr.write(f"rm denied ({violation[0]}): {violation[1]}\n")
            sys.exit(1)
        validated.append((raw, target))

    exit_code = 0
    to_move: list[Path] = []
    for raw, target in validated:
        if not os.path.lexists(target):
            if not force:
                sys.stderr.write(f"rm: {raw}: No such file or directory\n")
                exit_code = 1
            continue
        if target.is_dir() and not target.is_symlink() and not recursive:
            if dir_only:
                if os.listdir(target):
                    sys.stderr.write(f"rm: {raw}: Directory not empty\n")
                    exit_code = 1
                    continue
            else:
                sys.stderr.write(f"rm: {raw}: is a directory\n")
                exit_code = 1
                continue
        to_move.append(target)

    try:
        max_files = max(1, int(os.environ.get("DG_RM_MAX_FILES", "20")))
    except ValueError:
        max_files = 20
    total_files = 0
    for target in to_move:
        total_files += _count_yellow_files(target, max_files)
        if total_files > max_files:
            sys.stderr.write(
                f"rm blocked (batch limit): targets > {max_files} non-cache files; "
                "delete in smaller batches or raise policy.maxRmBatchFiles\n"
            )
            sys.exit(1)

    if not to_move:
        sys.exit(exit_code)

    shim_dir = str(paths.rm_shim_path().parent)
    search_path = os.pathsep.join(
        p for p in os.environ.get("PATH", "").split(os.pathsep) if p and p != shim_dir
    )
    trash_bin = shutil.which("trash", path=search_path)
    trash_dir = Path.home() / ".Trash"

    moves: list[tuple[Path, Path | None]] = []
    for target in to_move:
        dest = _move_one_recoverable(
            target, trash_bin=trash_bin, trash_dir=trash_dir, verbose=verbose
        )
        moves.append((target, dest))
    _record_trashed_moves(moves)
    sys.exit(exit_code)


def evaluate(
    cmd: str,
    policy: PolicyConfig,
    *,
    trash_available: bool | None = None,
    cwd: str | Path | None = None,
) -> Decision:
    """Evaluate one shell command against the policy and filesystem boundaries."""
    if extra := _deny_extra(cmd, policy):
        name, _, reason, hint = extra
        return Decision(action="deny", cmd=cmd, rule=name, reason=reason, hint=hint)

    commands = list(_iter_commands(cmd))
    base_cwd = Path(cwd) if cwd is not None else None
    active_rules = fs_guard.load_path_rules()

    for _, first, args, _ in commands:
        for rule in _DENY_TABLE:
            if rule[1](first, args):
                return Decision(
                    action="deny", cmd=cmd, rule=rule[0], reason=rule[2], hint=rule[3]
                )
        if path_deny := _check_command_paths(first, args, cwd=base_cwd, rules=active_rules):
            return Decision(
                action="deny",
                cmd=cmd,
                rule=path_deny.rule,
                reason=path_deny.reason,
                hint=path_deny.hint,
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
        trash_available = trash_or_vault_available()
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
