"""JSONL audit of every tools/call, written to DG_HOME/audit/YYYY-MM-DD.jsonl."""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext

_MAX_VALUE_CHARS = 120
AUDIT_RETENTION_DAYS = 30

_URL_CRED_RE = re.compile(
    r"\b(https?|ftp|ssh|postgres(?:ql)?|mysql|redis)://([^:/@\s]+):([^@\s]+)@"
)
_AUTH_HDR_RE = re.compile(
    r"((?:proxy-)?authorization\s*[:=]\s*(?:bearer|basic|token)\s+)(\S+)",
    re.IGNORECASE,
)
_SENSITIVE_ENV_RE = re.compile(
    r"(\b[A-Za-z_][A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|"
    r"ACCESS_KEY|PRIVATE_KEY|COOKIE|CREDENTIAL)\s*=\s*)(?:\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)
_SENSITIVE_FLAG_RE = re.compile(
    r"(--(?:token|api-key|apikey|secret|password|passwd|auth-token|"
    r"access-token|bearer|client-secret)(?:=|\s+))(?:\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})\b"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")


def redact_command_secrets(cmd: str, max_chars: int = 800) -> str:
    """Redact credentials/tokens from a shell command while keeping structure readable."""
    redacted = _URL_CRED_RE.sub(r"\1://\2:***@", cmd)
    redacted = _AUTH_HDR_RE.sub(r"\1***", redacted)
    redacted = _SENSITIVE_ENV_RE.sub(r"\1***", redacted)
    redacted = _SENSITIVE_FLAG_RE.sub(r"\1***", redacted)
    redacted = _KNOWN_TOKEN_RE.sub("***", redacted)
    redacted = _JWT_RE.sub("***", redacted)
    if len(redacted) > max_chars:
        return redacted[:max_chars] + f"... ({len(redacted)} chars)"
    return redacted


def project_audit_entries(
    entries: list[dict[str, Any]], *, is_local: bool
) -> list[dict[str, Any]]:
    """Return view-safe shallow copies; strip `cmd_local` for remote viewers."""
    projected: list[dict[str, Any]] = []
    for entry in entries:
        copy = dict(entry)
        if not is_local:
            copy.pop("cmd_local", None)
        projected.append(copy)
    return projected


def _get(obj: Any, *keys: str) -> Any:
    for key in keys:
        val = obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)
        if val is not None:
            return val
    return None


def summarize_args(tool: str, args: dict[str, Any], shell_full: bool) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for k, v in args.items():
        if tool == "shell.exec" and k == "cmd":
            summary[k] = (
                redact_command_secrets(str(v), max_chars=2000)
                if shell_full
                else f"<{len(str(v).split())} words>"
            )
        elif tool == "gui.js" and k == "code":
            summary[k] = redact_command_secrets(str(v), max_chars=240)
        elif isinstance(v, str) and len(v) > _MAX_VALUE_CHARS:
            summary[k] = v[:_MAX_VALUE_CHARS] + f"... ({len(v)} chars)"
        else:
            summary[k] = v
    return summary


def _iter_text_blocks(result: Any) -> list[str]:
    content = _get(result, "content") or ()
    texts: list[str] = []
    for item in content:
        txt = _get(item, "text")
        if isinstance(txt, str) and txt.strip():
            texts.append(txt)
    return texts


def _extract_snapshot_id(result: Any) -> str | None:
    for text in _iter_text_blocks(result):
        if text.lstrip().startswith("{"):
            with contextlib.suppress(ValueError):
                obj = json.loads(text)
                if isinstance(obj, dict) and isinstance(obj.get("snapshot_id"), str):
                    return str(obj["snapshot_id"])
    return None


def inspect_tool_result(result: Any) -> tuple[bool, str | None, str | None]:
    """Return `(ok, error, rule)` from serialized wire dicts or CallToolResult objects."""
    is_err = bool(_get(result, "isError", "is_error"))
    texts = _iter_text_blocks(result)

    parsed: dict[str, Any] | None = None
    for text in texts:
        if text.lstrip().startswith("{"):
            with contextlib.suppress(ValueError):
                obj = json.loads(text)
                if isinstance(obj, dict):
                    parsed = obj
                    break

    if is_err or (parsed is not None and parsed.get("ok") is False):
        if parsed is not None:
            err = str(parsed["error"])[:200] if parsed.get("error") else None
            rule = parsed["rule"] if isinstance(parsed.get("rule"), str) else None
            return False, err, rule
        first_text = texts[0].strip()[:200] if texts else None
        return False, first_text, None
    return True, None, None


def local_now() -> datetime:
    """Return the current timezone-aware local datetime."""
    return datetime.now().astimezone()


def _entry_local_day(entry: dict[str, Any], fallback_day: str) -> str:
    raw = entry.get("ts")
    if isinstance(raw, str) and raw:
        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(raw).astimezone().strftime("%Y-%m-%d")
    return fallback_day


def read_audit_day(
    audit_dir: Path, day: str | None = None, limit: int = 500
) -> tuple[list[dict[str, Any]], int]:
    """Read recent JSONL audit records for one local calendar day and total count."""
    target = day or local_now().strftime("%Y-%m-%d")
    try:
        dt = datetime.strptime(target, "%Y-%m-%d")
        stems = [
            (dt - timedelta(days=1)).strftime("%Y-%m-%d"),
            target,
            (dt + timedelta(days=1)).strftime("%Y-%m-%d"),
        ]
    except ValueError:
        stems = [target]

    matched: list[dict[str, Any]] = []
    for stem in stems:
        file = audit_dir / f"{stem}.jsonl"
        if not file.is_file():
            continue
        with contextlib.suppress(OSError):
            for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                with contextlib.suppress(ValueError):
                    obj = json.loads(line)
                    if isinstance(obj, dict) and _entry_local_day(obj, stem) == target:
                        matched.append(obj)
    return list(reversed(matched))[:limit], len(matched)


def read_audit_entries(
    audit_dir: Path, day: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    """Read recent JSONL audit records for one local calendar day, newest first."""
    entries, _ = read_audit_day(audit_dir, day=day, limit=limit)
    return entries


class AuditWriter:
    def __init__(self, audit_dir: Path, retention_days: int = AUDIT_RETENTION_DAYS):
        self._dir = audit_dir
        self._retention_days = retention_days
        self._last_prune_day: str | None = None

    def record(self, entry: dict[str, Any]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        now = local_now()
        day = now.strftime("%Y-%m-%d")
        with (self._dir / f"{day}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        if self._last_prune_day != day:
            self._last_prune_day = day
            cutoff = (now - timedelta(days=self._retention_days)).strftime("%Y-%m-%d")
            with contextlib.suppress(OSError):
                for f in self._dir.glob("*.jsonl"):
                    if f.stem < cutoff and len(f.stem) == 10:
                        f.unlink(missing_ok=True)


class AuditMiddleware:
    def __init__(self, writer: AuditWriter, shell_full: bool = False):
        self._writer = writer
        self._shell_full = shell_full

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)
        params = dict(ctx.params or {})
        tool = str(params.get("name") or "?")
        args = params.get("arguments") or {}
        entry: dict[str, Any] = {
            "ts": local_now().isoformat(timespec="milliseconds"),
            "tool": tool,
            "args": summarize_args(tool, args, self._shell_full) if isinstance(args, dict) else {},
        }
        if (
            tool == "shell.exec"
            and not self._shell_full
            and isinstance(args, dict)
            and isinstance(args.get("cmd"), str)
            and args["cmd"].strip()
        ):
            entry["cmd_local"] = redact_command_secrets(args["cmd"])
        elif (
            tool == "job.start"
            and not self._shell_full
            and isinstance(args, dict)
            and args.get("agent") == "shell"
            and isinstance(args.get("prompt"), str)
            and args["prompt"].strip()
        ):
            entry["cmd_local"] = redact_command_secrets(args["prompt"])
        start = time.perf_counter()
        try:
            result = await call_next(ctx)
        except Exception as exc:
            entry["ok"] = False
            entry["error"] = str(exc)[:200]
            raise
        else:
            ok, err, rule = inspect_tool_result(result)
            entry["ok"] = ok
            if err:
                entry["error"] = err
            if rule:
                entry["rule"] = rule
            if sid := _extract_snapshot_id(result):
                entry["snapshot_id"] = sid
            return result
        finally:
            entry["duration_ms"] = round((time.perf_counter() - start) * 1000, 1)
            await anyio.to_thread.run_sync(self._writer.record, entry)
