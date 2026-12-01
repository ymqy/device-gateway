"""AuditWriter, AuditMiddleware, and read_audit_entries unit tests."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from device_gateway.server.audit import (
    AuditMiddleware,
    AuditWriter,
    read_audit_entries,
    summarize_args,
)
from helpers import read_audit_lines


def _ctx(method: str, params: dict | None) -> SimpleNamespace:
    return SimpleNamespace(method=method, params=params)


async def _ok_result(*_args):
    return SimpleNamespace(is_error=False)


async def _err_result(*_args):
    return SimpleNamespace(is_error=True)


async def _raise_result(*_args):
    raise RuntimeError("boom")


def test_summarize_args_and_truncation():
    assert summarize_args("shell.exec", {"cmd": "rm -rf /tmp/a b"}, shell_full=False) == {
        "cmd": "<4 words>"
    }
    assert summarize_args("shell.exec", {"cmd": "echo hi"}, shell_full=True) == {"cmd": "echo hi"}
    s = summarize_args("fs.write", {"path": "/tmp/a", "content": "x" * 500}, shell_full=False)
    assert "(500 chars)" in s["content"] and s["path"] == "/tmp/a"
    assert summarize_args("job.status", {"job_id": "j1", "cursor": 42}, False) == {
        "job_id": "j1",
        "cursor": 42,
    }


async def test_middleware_records_wire_dict_and_ok_false_and_reader(dg_home):
    writer = AuditWriter(dg_home / "audit")
    mw = AuditMiddleware(writer)

    ok_res = await mw(_ctx("tools/call", {"name": "device.info", "arguments": {}}), _ok_result)
    assert ok_res.is_error is False
    await mw(
        _ctx("tools/call", {"name": "shell.exec", "arguments": {"cmd": "sudo ls"}}),
        _err_result,
    )
    await mw(_ctx("tools/list", None), _ok_result)

    async def _wire_denied(*_args):
        return {
            "isError": False,
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({"ok": False, "error": "outside roots", "rule": "roots"}),
                }
            ],
        }

    await mw(
        _ctx("tools/call", {"name": "fs.write", "arguments": {"path": "/etc/x"}}), _wire_denied
    )
    with pytest.raises(RuntimeError, match="boom"):
        await mw(_ctx("tools/call", {"name": "x.y", "arguments": {}}), _raise_result)

    lines = read_audit_lines(dg_home / "audit")
    assert len(lines) == 4
    assert lines[0]["ok"] is True and lines[1]["args"] == {"cmd": "<2 words>"}
    assert lines[2]["ok"] is False and lines[2]["rule"] == "roots"
    assert lines[3]["error"] == "boom"

    recent = read_audit_entries(dg_home / "audit", limit=2)
    assert [e["tool"] for e in recent] == ["x.y", "fs.write"]
