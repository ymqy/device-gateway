"""Unit tests for semantic audit formatting, telemetry summary, and dashboard rendering."""

from __future__ import annotations

from datetime import datetime

from device_gateway.console.presenter import (
    build_capability_domains,
    build_sessions,
    clean_prompt_preview,
    format_audit_entry,
    format_duration_ms,
    summarize_audit_day,
)
from device_gateway.console.renderer import render_audit_dashboard
from device_gateway.core.db import GatewayDB


def _sample_snapshot(entries: list[dict], *, audit_total: int | None = None) -> dict:
    snap: dict = {
        "version": "0.1.0",
        "device": {
            "deviceName": "TestMac",
            "uptimeSeconds": 3660,
            "os": {"platform": "macOS", "productVersion": "15.0", "arch": "arm64"},
            "disk": {"usedPercent": 42.5, "freeBytes": 200 * 1024**3},
        },
        "mounts": [{"name": "gui", "status": "connected", "toolCount": 12}],
        "adapters": [
            {"name": "opencode", "native": True, "binary": "opencode", "installed": True}
        ],
        "profiles": [],
        "skills": [],
        "efforts": ["high"],
        "worktrees": [],
        "saved_workflows": [],
        "jobs_max": 3,
        "jobs": [
            {
                "id": "job123",
                "agent": "opencode",
                "state": "done",
                "mode": "read_only",
                "prompt": (
                    "---\nname: example-skill\ndescription: >-\n"
                    "  Index project\n---\nBuild index now"
                ),
                "result": "Index completed successfully",
                "created_at": 1796097123.0,
                "started_at": 1796097123.5,
                "finished_at": 1796097130.0,
            }
        ],
        "job_counts": {"done": 1},
        "workflows": [],
        "workflow_counts": {},
        "audit_entries": entries,
        "available_days": ["2026-12-02", "2026-12-01"],
        "tools": [
            {"name": "device.info", "title": "Device info", "native": True, "read_only": True},
            {"name": "gui.click", "title": "Click", "native": False, "read_only": False},
        ],
    }
    if audit_total is not None:
        snap["audit_total"] = audit_total
    return snap


def test_format_duration_ms():
    assert format_duration_ms(None) == ("-", "", 0.0)
    assert format_duration_ms(42.4) == ("42ms", "", 42.4)
    assert format_duration_ms(1500) == ("1.5s", "warn", 1500.0)
    assert format_duration_ms(3200) == ("3.2s", "bad", 3200.0)


def test_format_audit_entry_semantic_shapes_zh_and_en():
    rs_nested = format_audit_entry(
        {
            "ts": "2026-12-02T14:49:02.429+08:00",
            "tool": "gui.run_steps",
            "args": {
                "pid": 22472,
                "session": "farscreen_test",
                "window_id": 36514,
                "steps": [{"tool": "click", "args": {"element_token": "s00000017:12"}}],
            },
            "ok": True,
            "duration_ms": 1114.0,
        },
        lang="zh",
    )
    assert rs_nested["category"] == "gui"
    assert rs_nested["action_label"] == "批量操作"
    assert "1 步: click(s00000017:12)" in rs_nested["summary"]
    assert ("session", "session:farscreen_test", "farscreen_test") in rs_nested["chips"]
    assert rs_nested["duration_label"] == "1.1s" and rs_nested["duration_tone"] == "warn"
    assert rs_nested["collapse_key"] == ""

    rs_direct = format_audit_entry(
        {
            "ts": "2026-12-02T14:49:28.696+08:00",
            "tool": "gui.run_steps",
            "args": {
                "steps": [{"click": {"name": "极简工位 720p", "role": "button"}}],
                "window_id": 36514,
            },
            "ok": False,
            "error": 'run_steps: step 1 failed\nnearest: [1] AXButton "连接"',
            "duration_ms": 3101.4,
        },
        lang="en",
    )
    assert rs_direct["action_label"] == "Run Steps"
    assert "1 step: click「极简工位 720p」(button)" in rs_direct["summary"]
    assert rs_direct["error_headline"] == "run_steps: step 1 failed"
    assert "AXButton" in rs_direct["error_full"]
    assert rs_direct["duration_tone"] == "bad"

    gws = format_audit_entry(
        {
            "ts": "2026-12-02T14:48:55+08:00",
            "tool": "gui.get_window_state",
            "args": {"window_id": 100, "include_screenshot": True, "session": "s1"},
            "ok": True,
            "duration_ms": 200,
        },
        lang="zh",
    )
    assert "窗口 #100" in gws["summary"] and "含截图" in gws["summary"]
    assert gws["collapse_key"].startswith("gui.get_window_state|s1|100")

    launch = format_audit_entry(
        {
            "ts": "2026-12-02T14:48:50+08:00",
            "tool": "gui.launch_app",
            "args": {"bundle_id": "com.apple.TextEdit", "urls": ["/tmp/a.txt"]},
            "ok": True,
        },
        lang="en",
    )
    assert launch["action_label"] == "Launch App"
    assert "com.apple.TextEdit" in launch["summary"] and "a.txt" in launch["summary"]

    lcu_js = format_audit_entry(
        {
            "ts": "2026-12-09T21:00:00+08:00",
            "tool": "gui.js",
            "args": {"title": "Inspect TextEdit", "code": "await cua.getState()"},
            "ok": True,
            "duration_ms": 120.0,
        },
        lang="zh",
    )
    assert lcu_js["category"] == "gui"
    assert lcu_js["action_label"] == "GUI 脚本"
    assert lcu_js["summary"] == "Inspect TextEdit"

    lcu_code_only = format_audit_entry(
        {
            "ts": "2026-12-09T21:00:01+08:00",
            "tool": "gui.js",
            "args": {"code": "// comment\nawait cua.getState()"},
            "ok": True,
        },
        lang="en",
    )
    assert lcu_code_only["action_label"] == "GUI Script"
    assert lcu_code_only["summary"] == "await cua.getState()"

    lcu_reset = format_audit_entry(
        {"ts": "2026-12-09T21:00:02+08:00", "tool": "gui.js_reset", "args": {}, "ok": True},
        lang="zh",
    )
    assert lcu_reset["action_label"] == "重置 GUI 会话"
    assert lcu_reset["summary"] == "清空 REPL 会话"

    sh_masked = format_audit_entry(
        {"ts": "2026-12-02T14:50:17+08:00", "tool": "shell.exec", "args": {"cmd": "<8 words>"}},
        lang="zh",
    )
    assert "已脱敏命令" in sh_masked["summary"]
    assert ("masked", "已脱敏", "") in sh_masked["chips"]

    sh_local = format_audit_entry(
        {
            "ts": "2026-12-02T14:50:17+08:00",
            "tool": "shell.exec",
            "args": {"cmd": "<4 words>", "cwd": "~/demo"},
            "cmd_local": "FOO_TOKEN=*** echo ok",
        },
        lang="zh",
    )
    assert sh_local["summary"] == "FOO_TOKEN=*** echo ok @ ~/demo"
    assert ("secret_masked", "本地·密钥脱敏", "") in sh_local["chips"]
    assert "FOO_TOKEN=*** echo ok" in sh_local["raw_args_json"]

    sh_plain = format_audit_entry(
        {
            "ts": "2026-12-02T14:50:17+08:00",
            "tool": "shell.exec",
            "args": {"cmd": "ls -la", "cwd": "~/demo"},
            "ok": True,
        },
        lang="en",
    )
    assert sh_plain["summary"] == "ls -la @ ~/demo"

    fs_r = format_audit_entry(
        {"tool": "fs.read", "args": {"path": "~/a.py", "offset": -20}, "ok": True},
        lang="en",
    )
    assert fs_r["summary"] == "~/a.py (offset=-20)"
    fs_s = format_audit_entry(
        {"tool": "fs.search", "args": {"query": "needle", "path": "~/src"}, "ok": True},
        lang="zh",
    )
    assert fs_s["summary"] == '"needle" in ~/src'

    job_s = format_audit_entry(
        {
            "tool": "job.start",
            "args": {"agent": "codex", "mode": "read_only", "prompt": "check tests"},
            "ok": True,
        },
        lang="zh",
    )
    assert job_s["summary"] == "codex [read_only]: check tests"

    job_st = format_audit_entry(
        {"tool": "job.status", "args": {"job_id": "j99"}, "ok": True},
        lang="zh",
    )
    assert job_st["summary"] == "#j99" and ("job", "#j99", "j99") in job_st["chips"]

    wf_r = format_audit_entry(
        {"tool": "workflow.run", "args": {"name": "nightly", "mode": "read_only"}, "ok": True},
        lang="zh",
    )
    assert wf_r["summary"] == "nightly [read_only]"

    sk_r = format_audit_entry(
        {"tool": "skill.run", "args": {"name": "example-skill", "prompt": "scan repo"}, "ok": True},
        lang="zh",
    )
    assert sk_r["summary"] == "example-skill: scan repo"

    dev = format_audit_entry({"tool": "device.info", "args": {}, "ok": True}, lang="en")
    assert dev["action_label"] == "Device Info" and dev["raw_args_json"] == ""

    unk = format_audit_entry(
        {"tool": "custom.do_thing", "args": {"foo": "bar"}, "ok": True}, lang="en"
    )
    assert unk["category"] == "other" and unk["action_label"] == "Do Thing"
    assert unk["summary"] == "foo=bar"


def test_summarize_audit_day_and_clean_prompt_preview():
    entries = [
        {
            "ts": "2026-12-02T14:10:00+08:00",
            "tool": "gui.get_window_state",
            "args": {"session": "alpha", "window_id": 1},
            "ok": True,
            "duration_ms": 100.0,
        },
        {
            "ts": "2026-12-02T14:11:00+08:00",
            "tool": "shell.exec",
            "args": {"cmd": "<3 words>"},
            "ok": False,
            "rule": "sudo",
            "error": "blocked sudo",
            "duration_ms": 50.0,
        },
        {
            "ts": "2026-12-02T15:00:00+08:00",
            "tool": "gui.get_window_state",
            "args": {"session": "alpha", "window_id": 1},
            "ok": True,
            "duration_ms": 2000.0,
        },
    ]
    summary = summarize_audit_day(entries, lang="zh")
    assert summary["total"] == 3
    assert summary["failed"] == 1
    assert summary["ok_rate"] == 67
    assert summary["categories"]["gui"] == 2
    assert summary["categories"]["shell"] == 1
    assert summary["top_tools"][0] == ("gui.get_window_state", 2, 0)
    assert summary["sessions"] == [("alpha", 2)]
    assert summary["p50_ms"] == 100.0
    assert summary["max_ms"] == 2000.0
    assert len(summary["failure_samples"]) == 1
    assert summary["failure_samples"][0]["rule"] == "sudo"

    cleaned = clean_prompt_preview("---\nname: example-skill\ndescription: x\n---\nRun audit now")
    assert cleaned == "[skill:example-skill] Run audit now"


def test_oauth_summary_counts_active_tokens_and_hides_secrets(tmp_path):
    db = GatewayDB(tmp_path / "gw.db")
    try:
        now = 1_700_000_000.0
        db.put_oauth("client", "c1", "c1", {"client_name": "Google"}, now=now - 10)
        db.put_oauth("client", "c2", "c2", {"client_name": "Claude"}, now=now - 5)
        db.issue_oauth_pair(
            access_token="secret-acc-token",
            refresh_token="secret-ref-token",
            client_id="c1",
            access_payload={"scope": "mcp"},
            refresh_payload={"scope": "mcp"},
            access_expires_at=now + 3600,
            refresh_expires_at=now + 7200,
            now=now,
        )
        db.issue_oauth_pair(
            access_token="expired-acc",
            refresh_token="expired-ref",
            client_id="c2",
            access_payload={},
            refresh_payload={},
            access_expires_at=now - 10,
            refresh_expires_at=now - 5,
            now=now - 20,
        )
        summary = db.oauth_summary(now=now)
        assert summary["active_access"] == 1
        assert summary["active_refresh"] == 1
        assert summary["clients"] == ["Google", "Claude"]
        assert "secret-acc-token" not in str(summary)
        assert "secret-ref-token" not in str(summary)
    finally:
        db.close()


def test_build_capability_domains_and_sessions():
    snap = _sample_snapshot([], audit_total=0)
    snap["protocol"] = {
        "transport": "MCP Streamable HTTP",
        "mcp_path_display": "/<pathSecret>/mcp",
        "public_base_url": "https://mac.example.com",
        "local_listen": "127.0.0.1:7788",
        "auth_enabled": True,
        "oauth": {"active_access": 1, "active_refresh": 2, "clients": ["Google"]},
        "roots": ["~/dev", "~/demo"],
        "deny_rules_count": 3,
        "rm_to_trash": True,
        "shell_commands_logged": False,
    }
    snap["mount_details"] = [
        {
            "name": "gui",
            "status": "connected",
            "toolCount": 12,
            "transport": "MCP stdio",
            "command": "cua-driver mcp",
            "enabled": True,
        }
    ]
    snap["tools"] = [
        {"name": "device.info", "title": "Info", "native": True, "read_only": True},
        {"name": "shell.exec", "title": "Shell", "native": True, "read_only": False},
        {"name": "fs.read", "title": "Read", "native": True, "read_only": True},
        {"name": "gui.click", "title": "Click", "native": False, "read_only": False},
        {"name": "job.start", "title": "Start", "native": True, "read_only": False},
    ]
    domains = build_capability_domains(snap, lang="zh")
    by_id = {d["id"]: d for d in domains}
    assert by_id["sys"]["protocol"] == "Native MCP"
    assert by_id["sys"]["read_only_count"] == 1 and by_id["sys"]["write_count"] == 1
    assert by_id["fs"]["status"] == "ready" and "2 个白名单根目录" in by_id["fs"]["highlights"][0]
    assert by_id["mount:gui"]["protocol"] == "MCP stdio"
    assert by_id["mount:gui"]["backend"] == "cua-driver mcp"
    assert by_id["orch"]["status"] == "ready"

    t_live = datetime.fromisoformat("2026-12-02T14:50:00+08:00").timestamp()
    entries = [
        # Newest first as read_audit_day returns
        {
            "ts": "2026-12-02T14:49:28+08:00",
            "tool": "gui.run_steps",
            "args": {
                "session": "farscreen_test",
                "window_id": 36514,
                "steps": [{"click": {"name": "OK"}}],
            },
            "ok": False,
            "error": "button not found",
            "duration_ms": 1200.0,
        },
        {
            "ts": "2026-12-02T14:48:50+08:00",
            "tool": "gui.launch_app",
            "args": {"session": "farscreen_test", "bundle_id": "dev.lankvm.LanKVM"},
            "ok": True,
            "duration_ms": 500.0,
        },
        {
            "ts": "2026-12-02T14:45:00+08:00",
            "tool": "shell.exec",
            "args": {"cmd": "<4 words>"},
            "ok": True,
            "duration_ms": 40.0,
        },
        {
            "ts": "2026-12-02T14:00:00+08:00",
            "tool": "device.info",
            "args": {},
            "ok": True,
            "duration_ms": 10.0,
        },
        {
            "ts": "2026-12-02T14:01:00+08:00",
            "tool": "job.status",
            "args": {"job_id": "job_child"},
            "ok": True,
            "duration_ms": 12.0,
        },
    ]
    jobs = [
        {
            "id": "job_root",
            "agent": "opencode",
            "state": "done",
            "mode": "read_only",
            "prompt": "step 1",
            "result": "ok 1",
            "created_at": t_live - 500,
            "finished_at": t_live - 450,
        },
        {
            "id": "job_child",
            "parent_job_id": "job_root",
            "agent": "opencode",
            "state": "done",
            "mode": "read_only",
            "prompt": "step 2",
            "result": "ok 2",
            "created_at": t_live - 400,
            "finished_at": t_live - 350,
        },
    ]
    workflows = [
        {
            "id": "wf1",
            "name": "daily",
            "state": "completed",
            "mode": "read_only",
            "created_at": t_live - 800,
            "finished_at": t_live - 750,
            "steps": [{"step_key": "ph:1:a", "kind": "phase", "status": "completed"}],
            "events": [],
            "script": "return 1",
        }
    ]
    sessions = build_sessions(
        entries, jobs, workflows, day="2026-12-02", lang="zh", now_epoch=t_live
    )
    kinds = [s["kind"] for s in sessions]
    assert "gui_session" in kinds and "job" in kinds and "workflow" in kinds
    assert kinds.count("direct_burst") == 2  # 14:45 and 14:00 split by >= 5 min gap

    gui_s = next(s for s in sessions if s["kind"] == "gui_session")
    assert gui_s["is_live"] is True and gui_s["status"] == "active"
    # Chronological order inside session: launch_app (#1) then run_steps (#2)
    assert gui_s["steps"][0]["tool"] == "gui.launch_app"
    assert gui_s["steps"][1]["tool"] == "gui.run_steps"
    assert "LanKVM" in gui_s["summary"]

    job_s = next(s for s in sessions if s["kind"] == "job")
    assert len(job_s["job_turns"]) == 2
    assert len(job_s["audit_steps"]) == 1 and job_s["audit_steps"][0]["tool"] == "job.status"


def test_render_audit_dashboard_three_layers_sessions_and_xss():
    xss = "<script>alert(1)</script>"
    entries = [
        {
            "ts": "2026-12-02T14:40:00+08:00",
            "tool": f"gui.{xss}",
            "args": {"session": xss, "note": xss},
            "ok": False,
            "rule": xss,
            "error": f"bad {xss}",
            "duration_ms": 3400.0,
        },
        {
            "ts": "2026-12-02T14:10:00+08:00",
            "tool": "device.info",
            "args": {},
            "ok": True,
            "duration_ms": 15.0,
        },
    ]
    snap = _sample_snapshot(entries, audit_total=650)
    snap["protocol"] = {
        "transport": "MCP Streamable HTTP",
        "mcp_path_display": "/<pathSecret>/mcp",
        "public_base_url": "https://mac.example.com",
        "local_listen": "127.0.0.1:7788",
        "auth_enabled": True,
        "oauth": {"active_access": 1, "active_refresh": 1, "clients": ["Google"]},
        "roots": ["~/dev"],
        "deny_rules_count": 2,
        "rm_to_trash": True,
        "shell_commands_logged": False,
    }
    snap["mount_details"] = [
        {
            "name": "gui",
            "status": "connected",
            "toolCount": 12,
            "transport": "MCP stdio",
            "command": "cua-driver mcp",
            "enabled": True,
        }
    ]
    snap["jobs"][0]["prompt"] = f"hello {xss}"
    html = render_audit_dashboard(snap, day="2026-12-02", show_logout=False, lang="zh")

    # Clean 3-tab layout: Fleet (with Capabilities) -> Activity (with Sessions) -> Access (Protocol)
    assert html.index("data-page-panel='fleet'") < html.index("data-page-panel='activity'")
    assert html.index("data-page-panel='activity'") < html.index("data-page-panel='access'")
    assert "id='layer-capabilities'" in html
    assert "id='layer-sessions'" in html
    assert "id='layer-protocol'" in html
    assert "data-nav-page='dispatch'" not in html
    assert "任务派发" not in html
    assert "L1–L4" not in html

    # Protocol & Capabilities details rendered cleanly without leaking secrets
    assert "MCP Streamable HTTP" in html
    assert "OAuth 2.1" in html
    assert "Google" in html
    assert "cua-driver mcp" in html
    assert "/&lt;pathSecret&gt;/mcp" in html

    # Session Master-Detail explorer + secondary views
    assert "session-workspace" in html
    assert "spotlight-box" in html
    assert "hour-bars" in html
    assert "alert-strip" in html
    assert "显示最近 2 / 650 条" in html
    assert "间隔 30 分钟" in html
    assert "Index completed successfully" in html

    # Strict XSS escaping
    assert xss not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html

    # Backwards compatibility when protocol / mount_details / audit_total are omitted
    snap_compat = _sample_snapshot(entries, audit_total=None)
    html_compat = render_audit_dashboard(
        snap_compat, day="2026-12-02", show_logout=False, lang="en"
    )
    assert "Gateway &amp; Protocol" in html_compat
    assert "Provided Capabilities" in html_compat
    assert "Audit Timeline" in html_compat
    assert "30 min gap" in html_compat

    # Remote view indicator pill vs Local view indicator pill
    snap["protocol"]["viewer_local"] = True
    snap["viewer_local"] = True
    assert "本地审查 · 密钥脱敏" in render_audit_dashboard(
        snap, day="2026-12-02", show_logout=False, lang="zh"
    )
    snap["protocol"]["viewer_local"] = False
    snap["viewer_local"] = False
    assert "远端视图 · Shell 命令已隐藏" in render_audit_dashboard(
        snap, day="2026-12-02", show_logout=False, lang="zh"
    )


def test_render_audit_dashboard_shows_tunnel_health_banner():
    snap = _sample_snapshot([], audit_total=0)
    snap["tunnel_health"] = {
        "enabled": True,
        "state": "unhealthy",
        "ok": False,
        "lastError": "http_530 <unsafe>",
        "restarts": 2,
        "lastRestartAt": "2026-12-31T03:44:33+08:00",
    }
    html = render_audit_dashboard(snap, day="2026-12-31", show_logout=False, lang="zh")
    assert "id='tunnel-health-banner'" in html
    assert "公网隧道异常" in html and "http_530" in html and "自动重启 2 次" in html
    assert "<unsafe>" not in html and "&lt;unsafe&gt;" in html
    assert "data-tunnel-state='unhealthy'" in html and "公网隧道不可达" in html

    snap["tunnel_health"] = {
        "enabled": True,
        "state": "healthy",
        "ok": True,
        "checkedAt": "2026-12-31T16:00:00+08:00",
        "lastError": None,
        "cfRay": "abc-LHR",
        "restarts": 0,
    }
    healthy_html = render_audit_dashboard(
        snap, day="2026-12-31", show_logout=False, lang="zh"
    )
    assert "tunnel-health-banner" not in healthy_html
    assert "data-tunnel-state='healthy'" in healthy_html
    assert "公网隧道正常" in healthy_html


def test_render_audit_dashboard_ux_enhancements():
    entries = [
        {
            "ts": "2026-12-02T14:40:00+08:00",
            "tool": "fs.write",
            "args": {"path": "~/demo.txt", "content": "hi"},
            "ok": True,
            "snapshot_id": "snap_live_1",
            "duration_ms": 120.0,
        },
        {
            "ts": "2026-12-02T14:39:00+08:00",
            "tool": "fs.edit",
            "args": {"path": "~/demo.txt"},
            "ok": False,
            "snapshot_id": "snap_done_2",
            "error": "conflict",
            "duration_ms": 420.0,
        },
        {
            "ts": "2026-12-02T14:38:00+08:00",
            "tool": "job.status",
            "args": {"job_id": "job_run_1"},
            "ok": True,
            "duration_ms": 18.0,
        },
    ]
    snap = _sample_snapshot(entries, audit_total=620)
    snap["restored_snapshots"] = ["snap_done_2"]
    snap["jobs"].append(
        {
            "id": "job_run_1",
            "agent": "codex",
            "state": "running",
            "mode": "workspace_write",
            "prompt": "refactor ui",
            "created_at": 1796097000.0,
            "started_at": 1796097001.0,
            "finished_at": None,
        }
    )
    html = render_audit_dashboard(
        snap,
        day="2026-12-02",
        show_logout=True,
        flash_ok="已还原快照",
        lang="zh",
    )

    # First-class Protocol & Capabilities sections (Tools page) + head theme init + closable flash
    assert "<section id='layer-protocol'>" in html
    assert "<section id='layer-capabilities'>" in html
    assert "data-page-panel='tools'" in html
    assert "class='status-strip'" in html
    assert "class='date-stepper'" in html
    assert "class='job-row'" in html
    assert "class='path-tester'" in html
    assert "class='rules-table'" in html
    assert html.index("localStorage.getItem('dg_theme')") < html.index("<style>")
    assert "flash-close" in html

    # Session workspace now renders snapshot undo form with confirmation & restored badge
    assert html.count("value='snap_live_1'") >= 2
    assert "data-confirm='确认将文件还原到此快照？当前文件内容将被覆盖。'" in html
    assert html.count("已还原") >= 2

    # Running job displays live elapsed duration instead of '-' & cancel has confirmation
    assert "class='live-dur' data-since='1796097001.0'" in html
    assert "data-confirm='确认取消此运行中的作业？'" in html

    # Audit table enhancements: sort by duration, empty filter row, load more link, job jump
    assert "id='sort-dur-btn'" in html
    assert "id='audit-empty-row'" in html
    assert "data-dur='420.0'" in html
    assert "?day=2026-12-02&limit=620" in html
    assert "data-open-sid='job:job_run_1'" in html
    assert "data-tl-fail='1'" in html


def test_render_audit_dashboard_date_nav_and_node_chips():
    entries = [
        {
            "ts": "2026-12-02T14:40:00+08:00",
            "tool": "device.info",
            "node": "macbook",
            "args": {"node": "macbook"},
            "ok": True,
            "duration_ms": 42.0,
        }
    ]
    snap = _sample_snapshot(entries, audit_total=1)
    snap["available_days"] = ["2026-12-26", "2026-12-02"]
    html = render_audit_dashboard(snap, day="2026-12-02", show_logout=False, lang="zh")
    assert "data-today='" in html
    assert "aria-label='有记录日期'" in html
    assert "?day=2026-12-02&amp;view=sessions" in html or "?day=2026-12-02&view=sessions" in html
    assert "<a class='btn btn-sm btn-primary' href='?view=sessions'>今天</a>" in html
    assert "macbook" in html
    # Non-activity forms must not carry ?day=2026-12-02
    assert "action='?day=2026-12-02'" not in html or html.count("action='?day=2026-12-02'") == 0

    # Empty historical day displays clear date + Back to Today link
    empty_snap = _sample_snapshot([], audit_total=0)
    empty_snap["jobs"] = []
    empty_snap["workflows"] = []
    empty_snap["available_days"] = ["2026-12-26"]
    empty_html = render_audit_dashboard(
        empty_snap, day="2026-12-14", show_logout=False, lang="zh"
    )
    assert "2026-12-14 · " in empty_html
    assert "回到今天" in empty_html
    assert "href='?view=sessions'" in empty_html


def test_agent_device_attribution_console_split_and_soft_hints(tmp_path):
    from device_gateway.core.db import GatewayDB, resolve_client_display_name

    # 1. Google custom-mcp auto-resolves to Gemini and supports custom alias override
    google_payload = {
        "client_name": "Google",
        "redirect_uris": [
            "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-abc"
        ],
    }
    assert resolve_client_display_name(google_payload, "cid-1") == "Gemini"
    db = GatewayDB(tmp_path / "gw.db")
    try:
        db.put_oauth("client", "cid-1", "cid-1", google_payload)
        assert db.resolve_oauth_client_name("cid-1") == "Gemini"
        assert db.set_oauth_client_label("cid-1", "Gemini Work") == "Gemini Work"
        assert db.resolve_oauth_client_name("cid-1") == "Gemini Work"
        assert db.set_oauth_client_label("cid-1", "") == "Gemini"
    finally:
        db.close()

    # 2. Agent calls and Owner console actions split into distinct sessions; ambiguous_target is
    # a soft hint (does not turn session red or increment failed_count)
    entries = [
        {
            "ts": "2026-12-26T20:40:42+08:00",
            "actor": "agent",
            "client": "Gemini",
            "node": "macmini",
            "tool": "device.info",
            "args": {},
            "ok": True,
            "duration_ms": 44.0,
        },
        {
            "ts": "2026-12-26T20:40:43+08:00",
            "actor": "agent",
            "client": "Gemini",
            "tool": "job.list",
            "args": {"limit": 10},
            "ok": False,
            "rule": "hub_node:ambiguous_target",
            "error": "multiple nodes are authorized for this token; specify `node` explicitly",
            "duration_ms": 0.4,
        },
        {
            "ts": "2026-12-26T20:40:55+08:00",
            "actor": "agent",
            "client": "Gemini",
            "node": "macbook",
            "tool": "device.info",
            "args": {"node": "macbook"},
            "ok": True,
            "duration_ms": 120.0,
        },
        {
            "ts": "2026-12-26T20:42:22+08:00",
            "actor": "console",
            "client": "控制台",
            "tool": "console.oauth_client_revoke",
            "args": {"client_name": "Google", "revoked": 2},
            "ok": True,
            "duration_ms": 0.0,
        },
    ]
    sessions = build_sessions(entries, [], [], day="2026-12-26", lang="zh", now_epoch=1798290000.0)
    assert len(sessions) == 2
    by_kind = {s["kind"]: s for s in sessions}
    assert "direct_burst" in by_kind and "console_admin" in by_kind

    agent_s = by_kind["direct_burst"]
    assert agent_s["title"] == "Gemini → macmini、macbook"
    assert agent_s["status"] == "done"
    assert agent_s["failed_count"] == 0
    assert agent_s["hint_count"] == 1
    assert agent_s["nodes"] == ["macmini", "macbook"]
    assert agent_s["clients"] == ["Gemini"]

    console_s = by_kind["console_admin"]
    assert console_s["title"].startswith("控制台操作")
    assert console_s["clients"] == ["控制台"]

    # 3. Rendered Hub dashboard uses unified fleet chrome (no macmini bias),
    # device/client filter bars, and soft hint pill
    snap = _sample_snapshot(entries, audit_total=len(entries))
    snap["device_label"] = "macmini"
    snap["hub_self_name"] = "macmini"
    snap["hub_tools_count"] = 21
    snap["hub_self_policy"] = {
        "hub_mode": "normal",
        "lease_mode": None,
        "lease_until": None,
        "lease_active": False,
        "lease_remaining_seconds": 0,
        "effective_mode": "normal",
    }
    snap["fleet_nodes"] = [
        {
            "name": "macbook",
            "online": True,
            "effective_mode": "normal",
            "hub_mode": "normal",
            "tool_count": 23,
            "uptime_seconds": 7200,
            "disk": {"freeBytes": 200 * 1024**3},
        }
    ]
    snap["tools"] = [
        {
            "name": "device.info",
            "title": "Device info",
            "native": True,
            "read_only": True,
            "nodes": ["macmini", "macbook"],
        },
        {
            "name": "fs.read",
            "title": "Read file",
            "native": True,
            "read_only": True,
            "nodes": ["macmini", "macbook"],
        },
        {
            "name": "gui.js",
            "title": "GUI JS",
            "native": False,
            "read_only": False,
            "nodes": ["macbook"],
        },
        {
            "name": "gui.js_reset",
            "title": "GUI Reset",
            "native": False,
            "read_only": False,
            "nodes": ["macbook"],
        },
    ]
    snap["capability_profiles"] = [
        {
            "name": "macmini",
            "role": "hub",
            "online": True,
            "tools": [t for t in snap["tools"] if "macmini" in t["nodes"]],
            "mount_details": [
                {
                    "name": "gui",
                    "status": "disabled",
                    "enabled": False,
                    "toolCount": 0,
                    "command": "~/.local/share/lcu/current/bin/lcu mcp",
                    "transport": "MCP stdio",
                }
            ],
            "installed_adapters": ["opencode", "shell"],
            "skills_count": 6,
            "profiles_count": 0,
            "jobs_max": 2,
            "roots": [],
        },
        {
            "name": "macbook",
            "role": "node",
            "online": True,
            "tools": snap["tools"],
            "mount_details": [
                {
                    "name": "gui",
                    "status": "connected",
                    "enabled": True,
                    "toolCount": 2,
                    "command": "~/.local/share/lcu/current/bin/lcu mcp",
                    "transport": "MCP stdio",
                }
            ],
            "installed_adapters": ["claude", "codex", "opencode", "shell"],
            "skills_count": 10,
            "profiles_count": 1,
            "jobs_max": 2,
            "roots": [],
        },
    ]
    html = render_audit_dashboard(snap, day="2026-12-26", show_logout=True, lang="zh")
    assert "<title>DeviceGateway 总控台</title>" in html
    assert "<h1>DeviceGateway</h1><span class='brand-ver'>v" in html
    assert "中枢: macmini" not in html
    assert "统一入口与多机网格" in html
    assert "Reverse WS Mesh" in html
    assert "data-cap-filter='all'" in html
    assert "data-cap-filter='macmini'" in html
    assert "data-cap-filter='macbook'" in html
    assert "已连接: macbook" in html
    assert "未启用: macmini" in html
    assert "<option value='*' selected>全部设备（对比试测）</option>" in html
    assert "name='node_name' value='macmini'" in html
    assert "200.0 GB 可用" in html
    assert "Gemini → macmini、macbook" in html
    assert "调用方: Gemini" in html
    assert "目标设备: macmini、macbook" in html
    assert "参数提示" in html
    assert "data-snode-filter='macbook'" in html
    assert "data-sclient-filter='Gemini'" in html
    assert "data-anode-filter='macmini'" in html
    assert "data-aclient-filter='控制台'" in html

    # Verify unified capability aggregation reports gui connected when macbook has it enabled
    fleet_doms = {d["id"]: d for d in build_capability_domains(snap, lang="zh")}
    assert fleet_doms["sys"]["backend"] == "macmini · macbook"
    assert fleet_doms["mount:gui"]["status"] == "connected"
    assert len(fleet_doms["mount:gui"]["tools"]) == 2
    assert "claude" in fleet_doms["orch"]["backend"]

    macmini_doms = {
        d["id"]: d for d in build_capability_domains(snap, lang="zh", node_filter="macmini")
    }
    assert macmini_doms["mount:gui"]["status"] == "disabled"
    macbook_doms = {
        d["id"]: d for d in build_capability_domains(snap, lang="zh", node_filter="macbook")
    }
    assert macbook_doms["mount:gui"]["status"] == "connected"

    # 4. Default 4-zone baseline table is always rendered without misleading (0) tab badge
    assert "内置默认基线规则（常驻生效）" in html
    assert "~/.ssh" in html
    assert "~/Documents" in html
    assert "永久锁定 · 不可覆盖" in html
    assert "data-prefill-rule='~/Documents'" in html
    assert "目录读写规则 (0)" not in html

    # When a node has local `roots`, a clear warning banner is rendered
    snap["scoped_roots_by_node"] = {"macmini": ["~/dev", "~/srv"]}
    html_roots = render_audit_dashboard(snap, day="2026-12-26", show_logout=True, lang="zh")
    assert "本地 roots 白名单限制生效中" in html_roots
    assert "macmini: ~/dev, ~/srv" in html_roots

    # 5. Empty roots reports healthy 4-zone baseline (never stale `limited`),
    # progress-bar blocks are collapsed, and `day_jobs` isolates daily sessions from old jobs
    snap_4z = _sample_snapshot([], audit_total=0)
    snap_4z["protocol"] = {"roots": []}
    snap_4z["tools"] = [{"name": "fs.read", "title": "Read", "native": True, "read_only": True}]
    doms_4z = {d["id"]: d for d in build_capability_domains(snap_4z, lang="zh")}
    assert doms_4z["fs"]["status"] == "ready"
    assert "四区安全基线" in doms_4z["fs"]["highlights"][0]
    assert clean_prompt_preview("mise ████████████████░░ 15/18") == "mise … 15/18"

    snap_4z["day_jobs"] = []
    snap_4z["day_workflows"] = []
    html_4z = render_audit_dashboard(snap_4z, day="2026-12-27", show_logout=True, lang="zh")
    assert "会话工作台 <span class='nav-count'>0</span>" in html_4z
    assert "后台作业 <span class='nav-count'>1</span>" in html_4z
    assert "四区安全基线" in html_4z
    assert "0 个文件根目录" not in html_4z
    assert "<div class='act-sum'>-</div>" not in html_4z


def test_fleet_gui_release_status_and_target():
    from device_gateway.console.renderer import _render_fleet_page

    snap = _sample_snapshot([])
    snap["mount_details"] = [{"name": "gui", "status": "disabled"}]
    snap["fleet_nodes"] = [
        {
            "name": "macbook",
            "online": True,
            "mount_details": [
                {
                    "name": "gui",
                    "status": "connected",
                    "sessionState": "idle",
                    "sessionRevision": "revision-1",
                    "releaseInSeconds": 42,
                    "lastActivityAt": 1796097123.0,
                }
            ],
        },
        {
            "name": "offline",
            "online": False,
            "mount_details": [{"name": "gui", "status": "connected", "sessionState": "idle"}],
        },
    ]
    html = _render_fleet_page(snap, "2026-12-02", "zh")
    assert "空闲待释放 · 42s" in html
    assert "释放 GUI" in html
    assert html.count("value='release_gui'") == 1
    assert "name='node_name' value='macbook'" in html
    snap["fleet_nodes"][0]["mount_details"][0]["sessionState"] = "busy"
    assert "value='release_gui'" not in _render_fleet_page(snap, "2026-12-02", "zh")


def test_operation_history_defaults_to_descending_with_original_numbers():
    entries = [
        {"ts": f"2026-12-02T14:00:0{i}+08:00", "tool": "gui.js",
         "args": {"code": f"step-{i}"}, "ok": True, "duration_ms": 10}
        for i in (3, 2, 1)
    ]
    snap = _sample_snapshot(entries)
    snap["jobs"] = []
    html = render_audit_dashboard(snap, day="2026-12-02", show_logout=False)
    assert "data-tl-order='1' data-order='desc'" in html
    assert html.index("class='tl-num'>#3") < html.index("class='tl-num'>#2")
    assert html.index("class='tl-num'>#2") < html.index("class='tl-num'>#1")
