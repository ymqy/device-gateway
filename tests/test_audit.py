"""M0-7: audit JSONL lines (fields, shell command summarization, failure paths)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from device_gateway.audit import AuditMiddleware, AuditWriter, summarize_args


def _lines(audit_dir: Path) -> list[dict]:
    files = sorted(audit_dir.glob("*.jsonl"))
    assert files, "no audit file written"
    return [json.loads(line) for f in files for line in f.read_text(encoding="utf-8").splitlines()]


def _ctx(method: str, params: dict | None) -> SimpleNamespace:
    return SimpleNamespace(method=method, params=params)


async def _ok_result(*_args):
    return SimpleNamespace(is_error=False)


async def _err_result(*_args):
    return SimpleNamespace(is_error=True)


async def _raise_result(*_args):
    raise RuntimeError("boom")


def test_summarize_shell_cmd_default_word_count():
    s = summarize_args("shell.exec", {"cmd": "rm -rf /tmp/a b c"}, shell_full=False)
    assert s == {"cmd": "<5 words>"}


def test_summarize_shell_cmd_full_when_enabled():
    cmd = "echo hello world this is secret"
    s = summarize_args("shell.exec", {"cmd": cmd}, shell_full=True)
    assert s == {"cmd": cmd}


def test_summarize_truncates_long_values():
    long = "x" * 500
    s = summarize_args("fs.write", {"path": "/tmp/a", "content": long}, shell_full=False)
    assert s["path"] == "/tmp/a"
    assert s["content"].startswith("xxx")
    assert "(500 chars)" in s["content"]
    assert len(s["content"]) < 200


def test_summarize_keeps_short_values_typed():
    s = summarize_args("job.status", {"job_id": "j1", "cursor": 42}, shell_full=False)
    assert s == {"job_id": "j1", "cursor": 42}


async def test_middleware_records_success(dg_home):
    mw = AuditMiddleware(AuditWriter(dg_home / "audit"))
    result = await mw(_ctx("tools/call", {"name": "device.info", "arguments": {}}), _ok_result)
    assert result.is_error is False
    (line,) = _lines(dg_home / "audit")
    assert line["tool"] == "device.info"
    assert line["args"] == {}
    assert line["ok"] is True
    assert isinstance(line["duration_ms"], (int, float)) and line["duration_ms"] >= 0
    assert "20" in line["ts"]  # ISO timestamp


async def test_middleware_records_structured_tool_failure(dg_home):
    mw = AuditMiddleware(AuditWriter(dg_home / "audit"))
    await mw(
        _ctx("tools/call", {"name": "shell.exec", "arguments": {"cmd": "sudo ls"}}),
        _err_result,
    )
    (line,) = _lines(dg_home / "audit")
    assert line["ok"] is False
    assert line["args"] == {"cmd": "<2 words>"}  # no full command text by default


async def test_middleware_records_exception_and_reraises(dg_home):
    mw = AuditMiddleware(AuditWriter(dg_home / "audit"))
    with pytest.raises(RuntimeError, match="boom"):
        await mw(_ctx("tools/call", {"name": "x.y", "arguments": {}}), _raise_result)
    (line,) = _lines(dg_home / "audit")
    assert line["ok"] is False
    assert "boom" in line["error"]


async def test_middleware_ignores_other_methods(dg_home):
    mw = AuditMiddleware(AuditWriter(dg_home / "audit"))
    await mw(_ctx("tools/list", None), _ok_result)
    await mw(_ctx("initialize", {}), _ok_result)
    assert not (dg_home / "audit").exists() or not _lines(dg_home / "audit")
