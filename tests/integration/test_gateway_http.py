"""HTTP integration: /healthz, /status, OAuth DCR/refresh/revoke, /approve, /audit, /shots."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

import httpx2 as httpx
import pytest

from device_gateway import __version__
from helpers import (
    DEVICE,
    PASSWORD,
    SECRET,
    call_tool_json,
    full_oauth_flow,
    mcp_session,
    oauth_approve,
    oauth_authorize,
    oauth_register,
    read_audit_lines,
    running_gateway,
)

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63fcffffff7f030007060802fe8c48330000000049454e44ae426082"
)


def test_healthz_status_and_discovery(dg_home):
    with running_gateway(dg_home) as gw, httpx.Client(base_url=gw.base) as c:
        assert c.get("/healthz").json() == {
            "ok": True,
            "deviceName": DEVICE,
            "version": __version__,
        }

        st = c.get(f"/{SECRET}/status")
        assert st.status_code == 200
        assert st.json()["jobs"] == {"running": 0, "queued": 0}
        assert st.json()["workflows"] == {"running": 0, "completed": 0}
        assert (
            c.get(f"/{SECRET}/status", headers={"CF-Connecting-IP": "1.2.3.4"}).status_code == 403
        )

        prm_url = f"{gw.base}/.well-known/oauth-protected-resource/{SECRET}/mcp"
        r = c.post(
            f"/{SECRET}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert r.status_code == 401
        assert f'resource_metadata="{prm_url}"' in r.headers["www-authenticate"]
        assert c.get(prm_url).json()["resource"] == f"{gw.base}/{SECRET}/mcp"
        asm = c.get(f"{gw.base}/.well-known/oauth-authorization-server").json()
        assert asm["revocation_endpoint"] == f"{gw.base}/revoke"


def test_approve_security_guards_and_audit_web_ui(dg_home):
    with running_gateway(dg_home) as gw, httpx.Client(base_url=gw.base) as c:
        client_id = oauth_register(c)
        ticket, _ = oauth_authorize(c, client_id)

        approve_html = c.get(f"/{SECRET}/approve", params={"ticket": ticket}).text
        assert "lang='zh-CN'" in approve_html and "批准授权" in approve_html
        assert "请输入 Owner 密码" in approve_html
        assert (
            c.post(
                f"/{SECRET}/approve",
                data={"ticket": ticket, "password": PASSWORD},
                headers={"Origin": "https://evil.example"},
                follow_redirects=False,
            ).status_code
            == 403
        )
        audit_login_zh = c.get(f"/{SECRET}/audit").text
        assert "lang='zh-CN'" in audit_login_zh and "请输入 Owner 密码" in audit_login_zh
        assert "Enter the Owner password" in c.get(f"/{SECRET}/audit?lang=en").text
        assert (
            c.post(
                f"/{SECRET}/audit",
                data={"password": PASSWORD},
                headers={"Origin": "https://evil.example"},
                follow_redirects=False,
            ).status_code
            == 403
        )

        # Share per-IP rate limiter across /approve and /audit
        for _ in range(5):
            assert oauth_approve(c, ticket, "wrong").status_code == 401
        assert oauth_approve(c, ticket, "wrong").status_code == 429
        assert c.post(f"/{SECRET}/audit", data={"password": PASSWORD}).status_code == 429

    # Fresh gateway with separate rate-limit window: verify Owner login + audit rendering
    with (
        running_gateway(dg_home / "gw2", env_extra={"DG_AUTH": "on"}) as gw2,
        httpx.Client(base_url=gw2.base) as c2,
    ):
        tok, _ = full_oauth_flow(c2)
        c2.post(
            f"/{SECRET}/mcp",
            headers={"Authorization": f"Bearer {tok['access_token']}"},
        )
        assert c2.post(f"/{SECRET}/audit", data={"password": "bad"}).status_code == 401
        login = c2.post(f"/{SECRET}/audit", data={"password": PASSWORD}, follow_redirects=False)
        assert login.status_code == 303
        assert "day=" not in (login.headers.get("location") or "")

        # Non-activity POST even with a stale ?day= query must not carry ?day= into redirect
        non_act = c2.post(
            f"/{SECRET}/audit?day=2026-12-14",
            data={"action": "set_safety_mode", "view": "fleet", "mode": "normal"},
            follow_redirects=False,
        )
        assert non_act.status_code == 303
        assert "day=" not in (non_act.headers.get("location") or "")

        # Activity POST on a historical day preserves ?day=, while today omits ?day=
        hist_act = c2.post(
            f"/{SECRET}/audit?day=2026-12-14",
            data={
                "action": "undo_snapshot",
                "view": "sessions",
                "day": "2026-12-14",
                "snapshot_id": "nonexistent",
            },
            follow_redirects=False,
        )
        assert hist_act.status_code == 303
        assert "day=2026-12-14" in (hist_act.headers.get("location") or "")

        today_day = datetime.now().astimezone().strftime("%Y-%m-%d")
        today_act = c2.post(
            f"/{SECRET}/audit?day={today_day}",
            data={
                "action": "undo_snapshot",
                "view": "sessions",
                "day": today_day,
                "snapshot_id": "nonexistent",
            },
            follow_redirects=False,
        )
        assert today_act.status_code == 303
        assert "day=" not in (today_act.headers.get("location") or "")
        page = c2.get(f"/{SECRET}/audit")
        assert page.status_code == 200 and f"DeviceGateway — {DEVICE}" in page.text
        assert "lang='zh-CN'" in page.text
        for section in (
            "对外能力与工具清单",
            "后台作业",
            "审计时间线",
            "device.info",
        ):
            assert section in page.text
        assert "任务派发" not in page.text
        assert "L1–L4" not in page.text

        # Authenticated Owner action: dispatch L4 workflow and inspect rendered step DAG
        wf_post = c2.post(
            f"/{SECRET}/audit",
            data={
                "action": "run_workflow",
                "mode": "workspace_write",
                "wait_seconds": "5",
                "script": 'out = await phase("fast", lambda: shell("echo ui-ok"))\nreturn out',
            },
            follow_redirects=False,
        )
        assert wf_post.status_code == 303
        page2 = c2.get(f"/{SECRET}/audit")
        assert "已完成" in page2.text and "fast -&gt; shell" in page2.text

        # Explicit ?lang=en renders English & persists dg_lang cookie
        page_en = c2.get(f"/{SECRET}/audit?lang=en")
        for en_sec in (
            "lang='en'",
            "Provided Capabilities",
            "Background Tasks",
            "Audit Timeline",
            "completed",
        ):
            assert en_sec in page_en.text
        assert "Provided Capabilities" in c2.get(f"/{SECRET}/audit").text
        assert "对外能力与工具清单" in c2.get(f"/{SECRET}/audit?lang=zh").text

        assert (
            c2.post(
                f"/{SECRET}/audit",
                data={"action": "run_workflow", "script": "return 1"},
                headers={"Origin": "https://evil.example"},
                follow_redirects=False,
            ).status_code
            == 403
        )

        logout = c2.post(f"/{SECRET}/audit", data={"action": "logout"}, follow_redirects=False)
        assert logout.status_code == 303
        assert "请输入 Owner 密码" in c2.get(f"/{SECRET}/audit").text
        assert (
            c2.post(
                f"/{SECRET}/audit",
                data={"action": "run_workflow", "script": "return 1"},
                follow_redirects=False,
            ).status_code
            == 401
        )


@pytest.mark.asyncio
async def test_oauth_flow_then_mcp_and_revoke(dg_home):
    with running_gateway(dg_home) as gw, httpx.Client(base_url=gw.base) as c:
        tok, client_id = full_oauth_flow(c)
        access, refresh = tok["access_token"], tok["refresh_token"]

        async with mcp_session(gw, access, init=False) as session:
            init = await session.initialize()
            assert init.server_info.name == DEVICE
            names = [t.name for t in (await session.list_tools()).tools]
            assert {"device.info", "fs.edit", "job.wait", "workflow.run"} <= set(names)
            res = await session.call_tool("device.info", {})
            assert json.loads(res.content[0].text)["ok"] is True

        # Stateless Streamable HTTP: no Mcp-Session-Id issued and stale/cross-DCR IDs succeed (200)
        common_hdr = {"Accept": "application/json, text/event-stream"}
        init_http = c.post(
            f"/{SECRET}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "c1", "version": "1"},
                },
            },
            headers={**common_hdr, "Authorization": f"Bearer {access}"},
        )
        assert init_http.status_code == 200
        assert "mcp-session-id" not in init_http.headers
        stale_sid = "4266160457f34e18b3d43f82b0ced1e8"
        inited = c.post(
            f"/{SECRET}/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={
                **common_hdr,
                "Authorization": f"Bearer {access}",
                "mcp-session-id": stale_sid,
            },
        )
        assert inited.status_code == 202
        tok2, _ = full_oauth_flow(c)
        reused = c.post(
            f"/{SECRET}/mcp",
            json={"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}},
            headers={
                **common_hdr,
                "Authorization": f"Bearer {tok2['access_token']}",
                "mcp-session-id": stale_sid,
            },
        )
        assert reused.status_code == 200
        stale_call = c.post(
            f"/{SECRET}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "device.info", "arguments": {}},
            },
            headers={
                **common_hdr,
                "Authorization": f"Bearer {tok2['access_token']}",
                "mcp-session-id": stale_sid,
            },
        )
        assert stale_call.status_code == 200
        data_line = next(
            line.removeprefix("data: ")
            for line in stale_call.text.splitlines()
            if line.startswith("data: ")
        )
        rpc_res = json.loads(data_line)["result"]
        assert rpc_res["isError"] is False
        assert json.loads(rpc_res["content"][0]["text"])["ok"] is True

        assert any(e["tool"] == "device.info" and e["ok"] for e in read_audit_lines(dg_home))

        r = c.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id},
        )
        access2 = r.json()["access_token"]
        assert c.post("/revoke", data={"token": access2, "client_id": client_id}).status_code == 200
        denied = c.post(
            f"/{SECRET}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {access2}",
            },
        )
        assert denied.status_code == 401


@pytest.mark.asyncio
async def test_node_scoped_rules_read_fresh_over_mcp(dg_home, tmp_path: Path):
    rules_file = tmp_path / "AGENTS.md"
    body = "HOST-RULE-HEAD\n" + ("r" * 7000) + "\nHOST-RULE-TAIL\n"
    rules_file.write_text(body, encoding="utf-8")

    with (
        running_gateway(dg_home, config_extra={"rulesFiles": [str(rules_file)]}) as gw,
        httpx.Client(base_url=gw.base) as c,
    ):
        tok, _ = full_oauth_flow(c)
        async with mcp_session(gw, tok["access_token"], init=False) as session:
            init = await session.initialize()
            inst = init.instructions or ""
            assert "rules.read" in inst and "skill.list" in inst
            assert "HOST-RULE-HEAD" not in inst

            tools = {t.name for t in (await session.list_tools()).tools}
            assert {"rules.list", "rules.read"} <= tools

            listed = await call_tool_json(session, "rules.list", {})
            assert listed["ok"] is True
            assert listed["rules"][0]["exists"] is True
            assert "text" not in listed["rules"][0]

            read = await call_tool_json(session, "rules.read", {})
            assert read["ok"] is True
            assert read["rules"][0]["text"] == body
            assert "HOST-RULE-TAIL" in read["rules"][0]["text"]
            assert read["rules"][0]["truncated"] is False

            info = await call_tool_json(session, "device.info", {})
            assert info["rules"][0]["sha256"] == read["rules"][0]["sha256"]
            assert "HOST-RULE-HEAD" not in json.dumps(info)

            # Freshness: edit on disk is visible on the next call without restarting.
            rules_file.write_text("UPDATED-HOST-RULE\n", encoding="utf-8")
            read2 = await call_tool_json(session, "rules.read", {})
            assert read2["ok"] is True
            assert read2["rules"][0]["text"] == "UPDATED-HOST-RULE\n"
            assert read2["rules"][0]["sha256"] != read["rules"][0]["sha256"]

        audits = read_audit_lines(gw.home)
        assert any(e.get("tool") == "rules.read" and e.get("ok") for e in audits)
        assert "HOST-RULE-TAIL" not in json.dumps(audits)


def test_console_host_rules_editor_saves_fresh_rules(dg_home, tmp_path: Path):
    rules_file = tmp_path / "AGENTS.md"
    rules_file.write_text("SELF-RULES-V1\n", encoding="utf-8")
    remote_file = tmp_path / "oneplus-16.md"
    remote_file.write_text("PHONE-RULES-V1\n", encoding="utf-8")

    with (
        running_gateway(
            dg_home,
            env_extra={"DG_AUTH": "on"},
            config_extra={
                "rulesFiles": [str(rules_file)],
                "remoteNodes": {
                    "oneplus-16": {
                        "url": "http://127.0.0.1:1/mcp",
                        "enabled": False,
                        "readOnlyTools": [],
                        "rulesFiles": [str(remote_file)],
                    }
                },
            },
        ) as gw,
        httpx.Client(base_url=gw.base) as c,
    ):
        login = c.post(f"/{SECRET}/audit", data={"password": PASSWORD}, follow_redirects=False)
        assert login.status_code == 303

        page = c.get(f"/{SECRET}/audit?view=rules").text
        assert "data-view='rules'" in page and "data-view-panel='rules'" in page
        assert "SELF-RULES-V1" in page and "PHONE-RULES-V1" in page
        assert "save_host_rule" in page

        r = c.post(
            f"/{SECRET}/audit",
            data={
                "action": "save_host_rule",
                "view": "rules",
                "rule_node": DEVICE,
                "rule_file": str(rules_file),
                "content": "SELF-RULES-V2-<unsafe>\n",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303 and "view=rules" in (r.headers.get("location") or "")
        assert rules_file.read_text(encoding="utf-8") == "SELF-RULES-V2-<unsafe>\n"

        r2 = c.post(
            f"/{SECRET}/audit",
            data={
                "action": "save_host_rule",
                "view": "rules",
                "rule_node": "oneplus-16",
                "rule_file": str(remote_file),
                "content": "PHONE-RULES-V2\n",
            },
            follow_redirects=False,
        )
        assert r2.status_code == 303
        assert remote_file.read_text(encoding="utf-8") == "PHONE-RULES-V2\n"

        page2 = c.get(f"/{SECRET}/audit?view=rules").text
        assert "SELF-RULES-V2-&lt;unsafe&gt;" in page2
        assert "PHONE-RULES-V2" in page2

        bad = c.post(
            f"/{SECRET}/audit",
            data={
                "action": "save_host_rule",
                "view": "rules",
                "rule_node": "oneplus-16",
                "rule_file": str(tmp_path / "not-configured.md"),
                "content": "SHOULD-NOT-EXIST\n",
            },
            follow_redirects=False,
        )
        assert bad.status_code == 303 and "err=" in (bad.headers.get("location") or "")
        assert not (tmp_path / "not-configured.md").exists()

        audits = read_audit_lines(gw.home)
        save_entries = [e for e in audits if e.get("tool") == "console.host_rule_save"]
        assert len(save_entries) == 2
        assert all(e["ok"] is True for e in save_entries)
        assert any(e["args"]["node"] == "oneplus-16" for e in save_entries)
        dumped = json.dumps(save_entries)
        assert "SELF-RULES-V2" not in dumped and "PHONE-RULES-V2" not in dumped


def test_shots_route_serves_and_sweeps(dg_home):
    with running_gateway(dg_home) as gw, httpx.Client(base_url=gw.base, timeout=5) as c:
        shots = dg_home / "shots"
        shots.mkdir(exist_ok=True)
        (shots / "abc.png").write_bytes(PNG)
        (shots / "config.jsonc").write_bytes(b"secret")
        old = shots / "old.png"
        old.write_bytes(PNG)
        stale = time.time() - 8 * 24 * 3600
        os.utime(old, (stale, stale))

        r = c.get(f"/{SECRET}/shots/abc.png")
        assert r.status_code == 200 and r.content == PNG
        assert r.headers["cache-control"] == "no-store"
        assert c.get("/shots/abc.png").status_code == 404
        assert c.get(f"/{SECRET}/shots/nope.png").status_code == 404
        for bad in ("config.jsonc", ".hidden", "x.png%2F..%2F..%2Fconfig.jsonc"):
            res = c.get(f"/{SECRET}/shots/{bad}")
            assert res.status_code in (400, 404) and b"secret" not in res.content
        assert not old.exists()


@pytest.mark.asyncio
async def test_mcp_auth_and_dg_auth_disable(dg_home):
    with running_gateway(dg_home) as gw, pytest.raises(Exception, match="error"):
        async with mcp_session(gw, token=None):
            pass
    with running_gateway(dg_home / "noauth", env_extra={"DG_AUTH": "disable"}) as gw2:
        async with mcp_session(gw2) as session:
            assert "device.info" in [t.name for t in (await session.list_tools()).tools]


@pytest.mark.asyncio
async def test_audit_local_vs_remote_shell_visibility(dg_home):
    with running_gateway(dg_home) as gw, httpx.Client(base_url=gw.base, timeout=5) as c:
        tok, client_id = full_oauth_flow(c)
        async with mcp_session(gw, tok["access_token"]) as session:
            res = await session.call_tool(
                "shell.exec",
                {"cmd": "echo local-vis-marker && FOO_TOKEN=topsecret999 true"},
            )
            assert json.loads(res.content[0].text)["ok"] is True

        audit_recs = read_audit_lines(dg_home)
        assert any(
            r.get("tool") == "shell.exec"
            and r.get("client") == "pytest-gemini"
            and r.get("actor") == "agent"
            and r.get("node") == DEVICE
            for r in audit_recs
        )

        assert (
            c.post(
                f"/{SECRET}/audit", data={"password": PASSWORD}, follow_redirects=False
            ).status_code
            == 303
        )
        rename_resp = c.post(
            f"/{SECRET}/audit",
            data={
                "action": "rename_oauth_client",
                "view": "security",
                "client_id": client_id,
                "custom_label": "Gemini Lab",
            },
            follow_redirects=False,
        )
        assert rename_resp.status_code == 303
        assert "Gemini Lab" in c.get(f"/{SECRET}/audit").text

        # Direct loopback view shows command with secrets locally redacted
        local_html = c.get(f"/{SECRET}/audit").text
        assert "本地审查 · 密钥脱敏" in local_html
        assert "local-vis-marker" in local_html
        assert "FOO_TOKEN=***" in local_html
        assert "topsecret999" not in local_html

        # Proxied request (Cloudflare Tunnel header) hides shell commands completely
        remote_cf = c.get(f"/{SECRET}/audit", headers={"CF-Connecting-IP": "203.0.113.5"}).text
        assert "远端视图 · Shell 命令已隐藏" in remote_cf
        assert "local-vis-marker" not in remote_cf
        assert "topsecret999" not in remote_cf
        assert "5 words" in remote_cf

        # Non-loopback Host header also forces remote privacy posture
        remote_host = c.get(f"/{SECRET}/audit", headers={"Host": "device.example.com"}).text
        assert "远端视图 · Shell 命令已隐藏" in remote_host
        assert "local-vis-marker" not in remote_host
        assert "topsecret999" not in remote_host
