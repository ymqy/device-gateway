"""JSONL audit of every tools/call, written to DG_HOME/audit/YYYY-MM-DD.jsonl.

Line fields (DEVELOPMENT.md convention 6): ts / tool / args (summary) / ok /
duration_ms / error?. Shell command text is NOT recorded by default (only a
word count); set logging.shellCommands=true to record it in full.

Implemented as a lowlevel ServerMiddleware (mcp 2.x), which sees every inbound
JSON-RPC message before dispatch; only tools/call is audited.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext

_MAX_VALUE_CHARS = 120


def summarize_args(tool: str, args: dict[str, Any], shell_full: bool) -> dict[str, Any]:
    """Summarize call arguments for the audit line.

    - shell.exec `cmd`: word count only, unless shell_full (logging.shellCommands).
    - long string values elsewhere: truncated with the original length.
    """
    summary: dict[str, Any] = {}
    for key, value in args.items():
        if tool == "shell.exec" and key == "cmd" and not shell_full:
            summary[key] = f"<{len(str(value).split())} words>"
        elif isinstance(value, str) and len(value) > _MAX_VALUE_CHARS:
            summary[key] = value[:_MAX_VALUE_CHARS] + f"... ({len(value)} chars)"
        else:
            summary[key] = value
    return summary


class AuditWriter:
    """Appends one JSON object per line to a date-partitioned file under audit_dir."""

    def __init__(self, audit_dir: Path):
        self._dir = audit_dir

    def record(self, entry: dict[str, Any]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        line = json.dumps(entry, ensure_ascii=False, default=str)
        with (self._dir / f"{day}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


class AuditMiddleware:
    """ServerMiddleware recording one audit line per tools/call (success or failure)."""

    def __init__(self, writer: AuditWriter, shell_full: bool = False):
        self._writer = writer
        self._shell_full = shell_full

    async def __call__(
        self,
        ctx: ServerRequestContext[Any, Any],
        call_next: CallNext,
    ) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)

        params = dict(ctx.params or {})
        tool = str(params.get("name") or "?")
        args = params.get("arguments") or {}
        entry: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "tool": tool,
            "args": summarize_args(tool, args, self._shell_full) if isinstance(args, dict) else {},
        }
        start = time.perf_counter()
        try:
            result = await call_next(ctx)
        except Exception as exc:
            entry["ok"] = False
            entry["error"] = str(exc)[:200]
            entry["duration_ms"] = round((time.perf_counter() - start) * 1000, 1)
            self._writer.record(entry)
            raise
        # CallToolResult.is_error marks a structured tool failure; other results pass through.
        entry["ok"] = not bool(getattr(result, "is_error", False))
        entry["duration_ms"] = round((time.perf_counter() - start) * 1000, 1)
        self._writer.record(entry)
        return result
