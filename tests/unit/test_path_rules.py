"""Directory ACL rules: GatewayDB CRUD, longest-prefix fs_guard, rm/jobs/workflows, & HTTP UI."""

from __future__ import annotations

import os
from pathlib import Path

import httpx2 as httpx
import pytest

from device_gateway.console.presenter import format_audit_entry
from device_gateway.core import config as paths
from device_gateway.core.config import Config
from device_gateway.core.db import GatewayDB
from device_gateway.guard import paths as fs_guard
from device_gateway.orchestration.jobs import JobManager
from device_gateway.orchestration.workflows import WorkflowManager
from device_gateway.tools import fs
from helpers import (
    PASSWORD,
    SECRET,
    full_oauth_flow,
    mcp_session,
    read_audit_lines,
    running_gateway,
)


def _setup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    for sub in ("Library/Keychains", "Documents/notes", "dev/proj/secret_sub", ".ssh"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    return home


def test_db_path_rules_crud(dg_home: Path):
    db = GatewayDB(paths.gateway_db())
    try:
        assert db.list_path_rules() == []
        db.upsert_path_rule("/tmp/a", "read", "ro note")
        db.upsert_path_rule("/tmp/b", "none", "")
        rows = db.list_path_rules()
        assert [(r["path"], r["access"], r["note"]) for r in rows] == [
            ("/tmp/a", "read", "ro note"),
            ("/tmp/b", "none", ""),
        ]
        db.upsert_path_rule("/tmp/a", "read_write", "updated")
        assert db.list_path_rules()[0]["access"] == "read_write"
        assert db.delete_path_rule("/tmp/a") is True
        assert db.delete_path_rule("/tmp/a") is False
        assert [r["path"] for r in db.list_path_rules()] == ["/tmp/b"]
    finally:
        db.close()


def test_validate_path_rule_rejects_secret_and_root_rw(dg_home: Path, tmp_path: Path, monkeypatch):
    home = _setup_home(tmp_path, monkeypatch)

    rule, err = fs_guard.validate_path_rule(str(home / ".ssh"), "read_write")
    assert rule is None and "protected" in (err or "")

    rule, err = fs_guard.validate_path_rule(str(dg_home), "read")
    assert rule is None and "protected" in (err or "")

    rule, err = fs_guard.validate_path_rule("/", "read_write")
    assert rule is None and "'/'" in (err or "")

    rule, err = fs_guard.validate_path_rule("/", "read")
    assert rule is not None and err is None and rule.access == fs_guard.AccessLevel.READ

    rule, err = fs_guard.validate_path_rule(str(home / "dev"), "bogus")
    assert rule is None and "invalid access" in (err or "")

    rule, err = fs_guard.validate_path_rule("~/Documents/notes", "read_write", "  work docs  ")
    assert rule is not None and err is None
    assert rule.path == str(Path(os.path.realpath(home / "Documents" / "notes")))
    assert rule.note == "work docs"


def test_longest_prefix_fs_tools_and_symlinks(dg_home: Path, tmp_path: Path, monkeypatch):
    home = _setup_home(tmp_path, monkeypatch)
    dev_proj = home / "dev" / "proj"
    ro_dir = dev_proj / "ro"
    no_dir = dev_proj / "secret_sub"
    ro_dir.mkdir(parents=True, exist_ok=True)
    (dev_proj / "ok.txt").write_text("hello ok\n", encoding="utf-8")
    (ro_dir / "ro.txt").write_text("readonly data\n", encoding="utf-8")
    (no_dir / "hidden.txt").write_text("topsecret_token_999\n", encoding="utf-8")
    (home / "Documents" / "notes" / "n.txt").write_text("doc", encoding="utf-8")

    # Symlink inside writable dev_proj pointing into denied/read-only dirs
    sym_to_no = dev_proj / "link_to_no"
    sym_to_no.symlink_to(no_dir / "hidden.txt")
    sym_to_ro = dev_proj / "link_to_ro"
    sym_to_ro.symlink_to(ro_dir / "ro.txt")

    db = GatewayDB(paths.gateway_db())
    try:
        db.upsert_path_rule(str(Path(os.path.realpath(dev_proj))), "read_write")
        db.upsert_path_rule(str(Path(os.path.realpath(ro_dir))), "read")
        db.upsert_path_rule(str(Path(os.path.realpath(no_dir))), "none")
        # Explicit read_write override inside default RED ~/Documents
        db.upsert_path_rule(str(Path(os.path.realpath(home / "Documents" / "notes"))), "read_write")
    finally:
        db.close()

    cfg = Config()
    # Read checks
    assert fs.fs_read(cfg, str(dev_proj / "ok.txt"))["ok"] is True
    assert fs.fs_read(cfg, str(ro_dir / "ro.txt"))["ok"] is True
    denied_read = fs.fs_read(cfg, str(no_dir / "hidden.txt"))
    assert denied_read["ok"] is False and "directory rule" in denied_read["error"]
    assert fs.fs_read(cfg, str(sym_to_no))["ok"] is False

    # Write & edit checks
    assert fs.fs_write(cfg, str(dev_proj / "new.txt"), "abc")["ok"] is True
    ro_write = fs.fs_write(cfg, str(ro_dir / "ro.txt"), "hijack")
    assert ro_write["ok"] is False and "read-only" in ro_write["hint"]
    assert fs.fs_edit(cfg, str(ro_dir / "ro.txt"), "readonly", "changed")["ok"] is False
    assert fs.fs_write(cfg, str(sym_to_ro), "via-symlink")["ok"] is False
    assert fs.fs_write(cfg, str(no_dir / "x.txt"), "nope")["ok"] is False

    # Explicit read_write inside default RED zone (~/Documents/notes) succeeds, sibling stays RED
    assert fs.fs_write(cfg, str(home / "Documents" / "notes" / "w.txt"), "allowed")["ok"] is True
    assert fs.fs_write(cfg, str(home / "Documents" / "other.txt"), "denied")["ok"] is False

    # fs.list hides `none` subdir, keeps `ro` subdir
    listed = fs.fs_list(cfg, str(dev_proj), depth=2)
    assert listed["ok"] is True
    names = {e["name"] for e in listed["entries"]}
    assert "ok.txt" in names and "ro" in names
    assert "secret_sub" not in names and "secret_sub/hidden.txt" not in names

    # fs.search excludes `none` subdir
    searched = fs.fs_search(cfg, "topsecret_token_999", path=str(dev_proj))
    assert searched["ok"] is True and searched["matches"] == []

    # Simulator output matches enforcement
    sim_ro = fs_guard.evaluate_path_access(cfg, str(ro_dir / "ro.txt"))
    assert sim_ro["ok"] and sim_ro["read"] is True and sim_ro["write"] is False
    assert sim_ro["delete"] is False and sim_ro["matched_rule"]["access"] == "read"


def test_delete_target_respects_directory_rules_and_child_protection(
    dg_home: Path, tmp_path: Path, monkeypatch
):
    home = _setup_home(tmp_path, monkeypatch)
    dev_proj = home / "dev" / "proj"
    ro_dir = dev_proj / "ro"
    no_dir = dev_proj / "secret_sub"
    ro_dir.mkdir(parents=True, exist_ok=True)
    (ro_dir / "a.txt").write_text("x", encoding="utf-8")
    (no_dir / "b.txt").write_text("y", encoding="utf-8")
    red_allowed = home / "Documents" / "notes" / "tmp.txt"
    red_allowed.write_text("ok", encoding="utf-8")

    db = GatewayDB(paths.gateway_db())
    try:
        db.upsert_path_rule(str(Path(os.path.realpath(dev_proj))), "read_write")
        db.upsert_path_rule(str(Path(os.path.realpath(ro_dir))), "read")
        db.upsert_path_rule(str(Path(os.path.realpath(no_dir))), "none")
        db.upsert_path_rule(str(Path(os.path.realpath(home / "Documents" / "notes"))), "read_write")
    finally:
        db.close()

    assert fs_guard.check_delete_target(str(ro_dir / "a.txt"))[0] == "directory rule"
    assert fs_guard.check_delete_target(str(no_dir / "b.txt"))[0] == "directory rule"
    # Parent directory containing a read/none child rule cannot be deleted wholesale
    parent_viol = fs_guard.check_delete_target(str(dev_proj))
    assert parent_viol is not None and parent_viol[0] == "directory rule"
    # Explicit read_write inside RED zone allows delete of non-anchor file
    assert fs_guard.check_delete_target(str(red_allowed)) is None


@pytest.mark.asyncio
async def test_jobs_and_workflows_enforce_directory_rules(
    dg_home: Path, tmp_path: Path, monkeypatch
):
    home = _setup_home(tmp_path, monkeypatch)
    ro_dir = home / "dev" / "ro_repo"
    no_dir = home / "dev" / "no_repo"
    ro_dir.mkdir(parents=True, exist_ok=True)
    no_dir.mkdir(parents=True, exist_ok=True)

    db = GatewayDB(paths.gateway_db())
    db.upsert_path_rule(str(Path(os.path.realpath(ro_dir))), "read")
    db.upsert_path_rule(str(Path(os.path.realpath(no_dir))), "none")

    cfg = Config()
    jm = JobManager(cfg, db=db)
    jm.start_worker()
    wm = WorkflowManager(cfg, db, jm)
    try:
        # Job in `none` dir denied in all modes
        r_none = jm.start("shell", "echo hi", cwd=str(no_dir), mode="workspace_write")
        assert not r_none["ok"] and r_none["error_kind"] == "policy_denied"

        # Job in `read` dir: workspace_write denied, read_only allowed
        r_ro_w = jm.start("shell", "echo hi", cwd=str(ro_dir), mode="workspace_write")
        assert not r_ro_w["ok"] and r_ro_w["error_kind"] == "policy_denied"

        r_ro_r = jm.start("opencode", "echo hi", cwd=str(ro_dir), mode="read_only")
        assert r_ro_r["ok"], r_ro_r
        jm.cancel(r_ro_r["job_id"])

        # Workflow in `read` dir: workspace_write denied, read_only allowed
        wf_ro_w = await wm.run(script="return 1", cwd=str(ro_dir), mode="workspace_write")
        assert not wf_ro_w["ok"] and "read" in wf_ro_w["error"]

        wf_no = await wm.run(script="return 1", cwd=str(no_dir), mode="read_only")
        assert not wf_no["ok"] and "none" in wf_no["error"]

        wf_ro_r = await wm.run(
            script="return {'ok': True}", cwd=str(ro_dir), mode="read_only", wait_seconds=5.0
        )
        assert wf_ro_r["ok"] and wf_ro_r["state"] == "completed"
    finally:
        await wm.close()
        jm.close()
        db.close()


def test_audit_format_renders_console_path_rules():
    e1 = format_audit_entry(
        {
            "ts": "2026-12-09T23:00:00+08:00",
            "tool": "console.path_rule_set",
            "args": {"path": "/Users/me/dev", "access": "read_write"},
            "ok": True,
        },
        lang="zh",
    )
    assert e1["category"] == "fs"
    assert e1["action_label"] == "设置目录权限"

    e2 = format_audit_entry(
        {
            "ts": "2026-12-09T23:00:01+08:00",
            "tool": "console.path_rule_delete",
            "args": {"path": "/Users/me/dev"},
            "ok": True,
        },
        lang="en",
    )
    assert e2["action_label"] == "Delete Path Rule"


@pytest.mark.asyncio
async def test_online_permissions_console_e2e(dg_home: Path, tmp_path: Path, monkeypatch):
    home = _setup_home(tmp_path, monkeypatch)
    target_dir = home / "Documents" / "online-managed"
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / "demo.txt"
    target_file.write_text("initial", encoding="utf-8")

    with running_gateway(dg_home) as gw, httpx.Client(base_url=gw.base) as c:
        # Unauthenticated check-path & rule mutation must fail with 401
        assert (
            c.get(f"/{SECRET}/audit/check-path", params={"path": str(target_file)}).status_code
            == 401
        )
        assert (
            c.post(
                f"/{SECRET}/audit",
                data={
                    "action": "upsert_path_rule",
                    "path": str(target_dir),
                    "access": "read_write",
                },
                follow_redirects=False,
            ).status_code
            == 401
        )

        # Unlock Owner console
        login = c.post(
            f"/{SECRET}/audit",
            data={"password": PASSWORD},
            follow_redirects=False,
        )
        assert login.status_code == 303

        # Grant read_write on ~/Documents/online-managed via HTTP console
        res_set = c.post(
            f"/{SECRET}/audit",
            data={
                "action": "upsert_path_rule",
                "view": "permissions",
                "path": str(target_dir),
                "access": "read_write",
                "note": "e2e managed",
            },
            follow_redirects=False,
        )
        assert res_set.status_code == 303
        assert "view=permissions" in res_set.headers["location"]

        # Dashboard HTML renders the rule and Permissions tab
        html = c.get(f"/{SECRET}/audit?view=permissions").text
        assert "data-view='permissions'" in html
        assert str(Path(os.path.realpath(target_dir))) in html
        assert "e2e managed" in html

        # Simulator endpoint reports read=True, write=True
        sim = c.get(f"/{SECRET}/audit/check-path", params={"path": str(target_file)})
        assert sim.status_code == 200
        sim_j = sim.json()
        assert sim_j["ok"] and sim_j["read"] is True and sim_j["write"] is True

        # Live MCP fs.write succeeds immediately without restarting gateway
        tokens, _ = full_oauth_flow(c)
        async with mcp_session(gw, tokens["access_token"]) as session:
            wr = await session.call_tool(
                "fs.write", {"path": str(target_file), "content": "from-online-acl"}
            )
            assert not wr.is_error and '"ok": true' in wr.content[0].text.lower()

        # Switch rule to `none` via console -> live MCP fs.read now fails
        res_none = c.post(
            f"/{SECRET}/audit",
            data={
                "action": "upsert_path_rule",
                "view": "permissions",
                "path": str(target_dir),
                "access": "none",
            },
            follow_redirects=False,
        )
        assert res_none.status_code == 303
        async with mcp_session(gw, tokens["access_token"]) as session:
            rd = await session.call_tool("fs.read", {"path": str(target_file)})
            assert '"ok": false' in rd.content[0].text.lower()

        # Delete rule -> simulator reverts to default RED zone (read=True, write=False)
        res_del = c.post(
            f"/{SECRET}/audit",
            data={
                "action": "delete_path_rule",
                "view": "permissions",
                "path": str(Path(os.path.realpath(target_dir))),
            },
            follow_redirects=False,
        )
        assert res_del.status_code == 303
        sim_after = c.get(f"/{SECRET}/audit/check-path", params={"path": str(target_file)}).json()
        assert sim_after["matched_rule"] is None
        assert sim_after["read"] is True and sim_after["write"] is False

        # Audit JSONL recorded console rule mutations
        audit_tools = [e["tool"] for e in read_audit_lines(dg_home / "audit")]
        assert "console.path_rule_set" in audit_tools
        assert "console.path_rule_delete" in audit_tools
