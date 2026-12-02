"""HTTP integration: /healthz, /status, OAuth DCR/refresh/revoke, /approve, /audit, /shots."""

from __future__ import annotations

import json
import os
import time

import httpx2 as httpx
import pytest

from helpers import (
    DEVICE,
    PASSWORD,
    SECRET,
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
        assert c.get("/healthz").json() == {"ok": True, "deviceName": DEVICE, "version": "0.1.0"}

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
    with running_gateway(dg_home / "gw2", env_extra={"DG_AUTH": "on"}) as gw2, httpx.Client(
        base_url=gw2.base
    ) as c2:
        tok, _ = full_oauth_flow(c2)
        c2.post(
            f"/{SECRET}/mcp",
            headers={"Authorization": f"Bearer {tok['access_token']}"},
        )
        assert c2.post(f"/{SECRET}/audit", data={"password": "bad"}).status_code == 401
        login = c2.post(
            f"/{SECRET}/audit", data={"password": PASSWORD}, follow_redirects=False
        )
        assert login.status_code == 303
        page = c2.get(f"/{SECRET}/audit")
        assert page.status_code == 200 and f"DeviceGateway — {DEVICE}" in page.text
        assert "lang='zh-CN'" in page.text
        for section in (
            "L1–L4 编排栈",
            "近期工作流",
            "近期作业",
            "审计时间线",
            "device.info",
        ):
            assert section in page.text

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
            "L1–L4 Orchestration Stack",
            "Recent Workflows",
            "Recent Jobs",
            "Audit Timeline",
            "completed",
        ):
            assert en_sec in page_en.text
        assert "L1–L4 Orchestration Stack" in c2.get(f"/{SECRET}/audit").text
        assert "L1–L4 编排栈" in c2.get(f"/{SECRET}/audit?lang=zh").text

        assert (
            c2.post(
                f"/{SECRET}/audit",
                data={"action": "run_workflow", "script": "return 1"},
                headers={"Origin": "https://evil.example"},
                follow_redirects=False,
            ).status_code
            == 403
        )

        logout = c2.post(
            f"/{SECRET}/audit", data={"action": "logout"}, follow_redirects=False
        )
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

        # Cross-DCR client_id reuse of the same Mcp-Session-Id must succeed (200, not 404)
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
        sid = init_http.headers["mcp-session-id"]
        inited = c.post(
            f"/{SECRET}/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={**common_hdr, "Authorization": f"Bearer {access}", "mcp-session-id": sid},
        )
        assert inited.status_code == 202
        tok2, _ = full_oauth_flow(c)
        reused = c.post(
            f"/{SECRET}/mcp",
            json={"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}},
            headers={
                **common_hdr,
                "Authorization": f"Bearer {tok2['access_token']}",
                "mcp-session-id": sid,
            },
        )
        assert reused.status_code == 200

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
