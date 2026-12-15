"""AuditWriter, AuditMiddleware, and read_audit_entries unit tests."""

from __future__ import annotations

import json
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from device_gateway.server.audit import (
    AuditMiddleware,
    AuditWriter,
    inspect_tool_result,
    project_audit_entries,
    read_audit_day,
    read_audit_entries,
    redact_command_secrets,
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
    js_sum = summarize_args(
        "gui.js",
        {"title": "Type key", "code": 'await app.type("API_KEY=sk-abcdefghijklmnop")'},
        shell_full=False,
    )
    assert "sk-abcdefghijklmnop" not in js_sum["code"]
    assert "API_KEY=***" in js_sum["code"]


def test_inspect_tool_result_scans_mixed_image_and_text_content():
    mixed_err = {
        "isError": True,
        "content": [
            {"type": "image", "data": "AAAA", "mimeType": "image/png"},
            {"type": "text", "text": "Computer Use was not approved for Safari"},
        ],
    }
    ok, err, rule = inspect_tool_result(mixed_err)
    assert ok is False and rule is None
    assert "Computer Use was not approved for Safari" in (err or "")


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
    assert datetime.fromisoformat(lines[0]["ts"]).tzinfo is not None
    assert lines[0]["ok"] is True and lines[1]["args"] == {"cmd": "<2 words>"}
    assert lines[2]["ok"] is False and lines[2]["rule"] == "roots"
    assert lines[3]["error"] == "boom"

    recent = read_audit_entries(dg_home / "audit", limit=2)
    assert [e["tool"] for e in recent] == ["x.y", "fs.write"]


def test_read_audit_entries_bridges_utc_adjacent_day_into_local_day(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        # 2026-12-01T17:30:00+00:00 == 2026-12-02T01:30:00+08:00 (same local day)
        # 2026-12-01T15:30:00+00:00 == 2026-12-01T23:30:00+08:00 (previous local day)
        (tmp_path / "2026-12-01.jsonl").write_text(
            json.dumps({"ts": "2026-12-01T15:30:00+00:00", "tool": "old.day", "ok": True})
            + "\n"
            + json.dumps({"ts": "2026-12-01T17:30:00+00:00", "tool": "bridge.hit", "ok": True})
            + "\n",
            encoding="utf-8",
        )
        (tmp_path / "2026-12-02.jsonl").write_text(
            json.dumps({"ts": "2026-12-02T09:00:00+08:00", "tool": "local.hit", "ok": True})
            + "\n",
            encoding="utf-8",
        )
        items = read_audit_entries(tmp_path, day="2026-12-02")
        assert [i["tool"] for i in items] == ["local.hit", "bridge.hit"]
    finally:
        monkeypatch.undo()
        if hasattr(time, "tzset"):
            time.tzset()


def test_read_audit_day_returns_limited_entries_and_full_total(tmp_path):
    lines = [
        json.dumps({"ts": f"2026-12-02T10:00:{i:02d}+08:00", "tool": f"t.{i}", "ok": True})
        for i in range(7)
    ]
    (tmp_path / "2026-12-02.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    items, total = read_audit_day(tmp_path, day="2026-12-02", limit=3)
    assert total == 7
    assert [i["tool"] for i in items] == ["t.6", "t.5", "t.4"]


def test_redact_command_secrets_and_projection():
    # Benign flags/commands stay intact
    assert (
        redact_command_secrets("mkdir -p /tmp/demo && git status")
        == "mkdir -p /tmp/demo && git status"
    )
    # Auth header, env secrets, CLI flags, URL basic auth, known prefixes, JWTs are redacted
    cmd = (
        "curl -H 'Authorization: Bearer my-bearer-xyz' "
        "https://alice:hunter2@api.example.com/v1 "
        "--api-key=secret_cli --token tok_999 "
        "OPENAI_API_KEY=sk-abcdefghijklmnop ghp_1234567890abcdef1234 "
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart"
    )
    redacted = redact_command_secrets(cmd, max_chars=500)
    for leak in (
        "my-bearer-xyz",
        "hunter2",
        "secret_cli",
        "tok_999",
        "sk-abcdefghijklmnop",
        "ghp_1234567890abcdef1234",
        "signaturepart",
    ):
        assert leak not in redacted
    assert "https://alice:***@api.example.com/v1" in redacted
    assert "Authorization: Bearer ***" in redacted
    assert "OPENAI_API_KEY=***" in redacted

    entries = [{"tool": "shell.exec", "args": {"cmd": "<2 words>"}, "cmd_local": "echo hi"}]
    local_view = project_audit_entries(entries, is_local=True)
    remote_view = project_audit_entries(entries, is_local=False)
    assert local_view[0]["cmd_local"] == "echo hi"
    assert "cmd_local" not in remote_view[0]
    assert entries[0]["cmd_local"] == "echo hi"


async def test_middleware_records_redacted_cmd_local_for_shell_exec(dg_home):
    writer = AuditWriter(dg_home / "audit")
    mw = AuditMiddleware(writer, shell_full=False)
    await mw(
        _ctx(
            "tools/call",
            {
                "name": "shell.exec",
                "arguments": {"cmd": "FOO_TOKEN=supersecret123 echo hello"},
            },
        ),
        _ok_result,
    )
    lines = read_audit_lines(dg_home / "audit")
    assert len(lines) == 1
    assert lines[0]["args"] == {"cmd": "<3 words>"}
    assert lines[0]["cmd_local"] == "FOO_TOKEN=*** echo hello"
    assert "supersecret123" not in json.dumps(lines[0])
