"""JSONL audit of every tools/call, written to DG_HOME/audit/YYYY-MM-DD.jsonl."""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext

_MAX_VALUE_CHARS = 120
AUDIT_RETENTION_DAYS = 30


def _get(obj: Any, *keys: str) -> Any:
    for key in keys:
        val = obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)
        if val is not None:
            return val
    return None


def summarize_args(tool: str, args: dict[str, Any], shell_full: bool) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for k, v in args.items():
        if tool == "shell.exec" and k == "cmd" and not shell_full:
            summary[k] = f"<{len(str(v).split())} words>"
        elif isinstance(v, str) and len(v) > _MAX_VALUE_CHARS:
            summary[k] = v[:_MAX_VALUE_CHARS] + f"... ({len(v)} chars)"
        else:
            summary[k] = v
    return summary


def inspect_tool_result(result: Any) -> tuple[bool, str | None, str | None]:
    """Return `(ok, error, rule)` from serialized wire dicts or CallToolResult objects."""
    is_err = bool(_get(result, "isError", "is_error"))
    content = _get(result, "content") or ()
    text = _get(content[0], "text") if content else None

    parsed: dict[str, Any] | None = None
    if isinstance(text, str) and text.lstrip().startswith("{"):
        with contextlib.suppress(ValueError):
            obj = json.loads(text)
            if isinstance(obj, dict):
                parsed = obj

    if is_err or (parsed is not None and parsed.get("ok") is False):
        if parsed is not None:
            err = str(parsed["error"])[:200] if parsed.get("error") else None
            rule = parsed["rule"] if isinstance(parsed.get("rule"), str) else None
            return False, err, rule
        err = text.strip()[:200] if isinstance(text, str) and text.strip() else None
        return False, err, None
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


def read_audit_entries(
    audit_dir: Path, day: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    """Read recent JSONL audit records for one local calendar day, newest first."""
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
    return list(reversed(matched))[:limit]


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
            return result
        finally:
            entry["duration_ms"] = round((time.perf_counter() - start) * 1000, 1)
            await anyio.to_thread.run_sync(self._writer.record, entry)
