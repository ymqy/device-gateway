"""End-to-end integration tests for Unified-Domain Hub, `dg join`, 3-Layer Isolation, & systemd."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.parse
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import httpx2 as httpx
import pytest
from click.testing import CliRunner
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from device_gateway.cli import service
from device_gateway.cli.main import main
from helpers import (
    FAKE_MCP_SERVER,
    PASSWORD,
    SECRET,
    call_tool_json,
    free_port,
    oauth_register,
    oauth_token,
    running_gateway,
)

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

FAKE_SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$SYSTEMCTL_LOG"
exit 0
"""


def _invoke_with_home(home: Path, args: list[str], *, input_text: str | None = None):
    prev = os.environ.get("DG_HOME")
    os.environ["DG_HOME"] = str(home)
    try:
        return CliRunner().invoke(main, args, input=input_text)
    finally:
        if prev is None:
            os.environ.pop("DG_HOME", None)
        else:
            os.environ["DG_HOME"] = prev


def _authorize_for_resource(
    client: httpx.Client, client_id: str, resource_url: str
) -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    r = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://gemini.example/cb",
            "state": "st-fleet",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": resource_url,
        },
        follow_redirects=False,
    )
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    ticket = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["ticket"][0]
    return ticket, verifier


def _issue_scoped_token(
    client: httpx.Client,
    *,
    resource_url: str,
    grants: dict[str, str],
    password: str = PASSWORD,
) -> tuple[dict, str]:
    cid = oauth_register(client)
    ticket, verifier = _authorize_for_resource(client, cid, resource_url)
    form_data = {"ticket": ticket, "password": password}
    for dev, mode in grants.items():
        form_data[f"grant_{dev}"] = mode
    r = client.post(f"/{SECRET}/approve", data=form_data, follow_redirects=False)
    assert r.status_code == 302, r.text
    code = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["location"]).query)["code"][0]
    return oauth_token(client, cid, code, verifier), cid


@contextlib.asynccontextmanager
async def _mcp_at_url(url: str, token: str) -> AsyncIterator[ClientSession]:
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        httpx.AsyncClient(headers=headers, timeout=30) as client,
        streamable_http_client(url, http_client=client) as (read, write),
        ClientSession(read, write) as session,
    ):
        init_res = await session.initialize()
        session._dg_init = init_res
        yield session


def _wait_nodes_online(
    hub: SimpleNamespace,
    expected: set[str],
    *,
    min_tools: dict[str, int] | None = None,
    timeout: float = 20.0,
) -> None:
    deadline = time.time() + timeout
    reqs = min_tools or {}
    while time.time() < deadline:
        res = _invoke_with_home(hub.home, ["node", "list", "--json"])
        if res.exit_code == 0:
            rows = {r["name"]: r for r in json.loads(res.output)}
            online = {n for n, r in rows.items() if r.get("online")}
            if expected <= online and all(
                int(rows[n].get("tool_count") or 0) >= cnt for n, cnt in reqs.items()
            ):
                return
        time.sleep(0.25)
    raise AssertionError(f"nodes {expected} did not come online on Hub within {timeout}s")


async def test_dg_join_and_three_layer_isolation_e2e(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub_home"
    rw_home = tmp_path / "worker_rw_home"
    ro_home = tmp_path / "worker_ro_home"
    rw_workspace = tmp_path / "rw_workspace"
    ro_workspace = tmp_path / "ro_workspace"
    rw_workspace.mkdir()
    ro_workspace.mkdir()
    (ro_workspace / "readme.txt").write_text("hello from ro node\n", encoding="utf-8")

    with running_gateway(hub_home, config_extra={"deviceName": "hub-mini"}) as hub:
        # 1. Issue single-use enrollment tokens on Hub and run `dg join` for two workers.
        tok_rw_out = _invoke_with_home(
            hub_home, ["node", "token", "--name", "worker-rw", "--mode", "normal"]
        )
        assert tok_rw_out.exit_code == 0, tok_rw_out.output
        code_rw = re.search(r"enrollment code:\s+([A-Z0-9-]+)", tok_rw_out.output).group(1)

        tok_ro_out = _invoke_with_home(
            hub_home, ["node", "token", "--name", "worker-ro", "--mode", "normal"]
        )
        assert tok_ro_out.exit_code == 0, tok_ro_out.output
        code_ro = re.search(r"enrollment code:\s+([A-Z0-9-]+)", tok_ro_out.output).group(1)

        join_rw = _invoke_with_home(
            rw_home,
            [
                "join",
                f"{hub.base}/{SECRET}",
                "--name",
                "worker-rw",
                "--token",
                code_rw,
                "--max-mode",
                "normal",
            ],
        )
        assert join_rw.exit_code == 0, join_rw.output
        assert ((rw_home / "config.jsonc").stat().st_mode & 0o777) == 0o600
        # Replay of single-use enrollment code must fail.
        replay = _invoke_with_home(
            tmp_path / "replay_home",
            ["join", f"{hub.base}/{SECRET}", "--name", "worker-rw", "--token", code_rw],
        )
        assert replay.exit_code != 0

        join_ro = _invoke_with_home(
            ro_home,
            [
                "join",
                f"{hub.base}/{SECRET}",
                "--name",
                "worker-ro",
                "--token-stdin",
                "--max-mode",
                "read_only",
            ],
            input_text=code_ro + "\n",
        )
        assert join_ro.exit_code == 0, join_ro.output

        rw_cfg = json.loads((rw_home / "config.jsonc").read_text(encoding="utf-8"))
        ro_cfg = json.loads((ro_home / "config.jsonc").read_text(encoding="utf-8"))

        # Stage a local screenshot on worker-rw to test Hub shot relay over WebSocket.
        (rw_home / "shots").mkdir(parents=True, exist_ok=True)
        (rw_home / "shots" / "remote.png").write_bytes(_TINY_PNG)

        rw_extra = {
            "deviceName": "worker-rw",
            "roots": [str(rw_workspace)],
            "hub": rw_cfg["hub"],
            "mounts": {
                "fake": {
                    "command": os.sys.executable,
                    "args": [str(FAKE_MCP_SERVER)],
                    "tools": ["alpha"],
                    "readOnlyTools": ["alpha"],
                }
            },
        }
        ro_extra = {
            "deviceName": "worker-ro",
            "roots": [str(ro_workspace)],
            "hub": ro_cfg["hub"],
            "mounts": {},
        }

        with (
            running_gateway(rw_home, config_extra=rw_extra),
            running_gateway(ro_home, config_extra=ro_extra),
        ):
            _wait_nodes_online(
                hub, {"worker-rw", "worker-ro"}, min_tools={"worker-rw": 22}
            )

            # Remote screenshot relay works over WebSocket without worker inbound exposure.
            shot_resp = httpx.get(
                f"{hub.base}/{SECRET}/nodes/worker-rw/shots/remote.png", timeout=10.0
            )
            assert shot_resp.status_code == 200
            assert shot_resp.headers["content-type"] == "image/png"
            assert shot_resp.content == _TINY_PNG

            with httpx.Client(base_url=hub.base, timeout=15.0) as http:
                # RFC 9728 Protected Resource Metadata for per-node isolated endpoint.
                prm = http.get(
                    f"/.well-known/oauth-protected-resource/{SECRET}/nodes/worker-rw/mcp"
                )
                assert prm.status_code == 200
                assert prm.json()["resource"] == f"{hub.base}/{SECRET}/nodes/worker-rw/mcp"
                assert prm.json()["resource_name"] == "worker-rw"

                # --- Layer 1A: Per-Node Physical Isolated Endpoint ---
                iso_url = f"{hub.base}/{SECRET}/nodes/worker-rw/mcp"
                tok_iso, _ = _issue_scoped_token(
                    http, resource_url=iso_url, grants={"worker-rw": "normal"}
                )
                async with _mcp_at_url(iso_url, tok_iso["access_token"]) as sess:
                    assert sess._dg_init.server_info.name == "worker-rw"
                    listed = await sess.list_tools()
                    names = {t.name for t in listed.tools}
                    assert "fake.alpha" in names
                    assert all(
                        "node" not in (t.input_schema.get("properties") or {})
                        for t in listed.tools
                    )
                    dev_info = await call_tool_json(sess, "device.info", {})
                    assert dev_info["deviceName"] == "worker-rw"

                    alpha_res = await call_tool_json(
                        sess, "fake.alpha", {"text": "via-hub-ws"}
                    )
                    assert alpha_res["ok"] is True
                    assert alpha_res["echo"] == "via-hub-ws"

                    target_file = rw_workspace / "from_hub.txt"
                    w_res = await call_tool_json(
                        sess,
                        "fs.write",
                        {"path": str(target_file), "content": "isolated-ok\n"},
                    )
                    assert w_res["ok"] is True
                    assert target_file.read_text(encoding="utf-8") == "isolated-ok\n"

                # Isolated token for worker-rw CANNOT list or call hub-mini or worker-ro!
                hub_iso_url = f"{hub.base}/{SECRET}/nodes/hub-mini/mcp"
                async with _mcp_at_url(hub_iso_url, tok_iso["access_token"]) as sess_denied:
                    assert sess_denied._dg_init.server_info.name == "hub-mini"
                    denied_tools = await sess_denied.list_tools()
                    assert denied_tools.tools == []
                    denied_call = await call_tool_json(sess_denied, "device.info", {})
                    assert denied_call["ok"] is False
                    assert denied_call["rule"] == "oauth_scope:node_denied"

                # --- Layer 1B: Root Endpoint Deny-by-Default OAuth Matrix ---
                root_url = f"{hub.base}/{SECRET}/mcp"
                cid_matrix = oauth_register(http)
                ticket_m, verifier_m = _authorize_for_resource(http, cid_matrix, root_url)
                # Submitting 0 granted devices rejects without consuming ticket.
                deny_default = http.post(
                    f"/{SECRET}/approve",
                    data={"ticket": ticket_m, "password": PASSWORD},
                    follow_redirects=False,
                )
                assert deny_default.status_code == 400
                # Now grant ONLY worker-rw=read_only on that same unconsumed ticket.
                ok_approve = http.post(
                    f"/{SECRET}/approve",
                    data={
                        "ticket": ticket_m,
                        "password": PASSWORD,
                        "grant_hub-mini": "none",
                        "grant_worker-rw": "read_only",
                        "grant_worker-ro": "none",
                    },
                    follow_redirects=False,
                )
                assert ok_approve.status_code == 302
                code_m = urllib.parse.parse_qs(
                    urllib.parse.urlparse(ok_approve.headers["location"]).query
                )["code"][0]
                tok_ro_grant = oauth_token(http, cid_matrix, code_m, verifier_m)

                # Refresh token escalation attempt must be rejected (HTTP 400 invalid_scope)!
                esc_resp = http.post(
                    "/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": tok_ro_grant["refresh_token"],
                        "client_id": cid_matrix,
                        "scope": "dg_node:hub-mini:normal dg_node:worker-rw:normal",
                    },
                )
                assert esc_resp.status_code == 400

                # Normal refresh preserves the Owner-bound `worker-rw:read_only` scope ceiling.
                ref_resp = http.post(
                    "/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": tok_ro_grant["refresh_token"],
                        "client_id": cid_matrix,
                    },
                )
                assert ref_resp.status_code == 200
                refreshed_tok = ref_resp.json()["access_token"]

                async with _mcp_at_url(root_url, refreshed_tok) as sess_ro:
                    assert sess_ro._dg_init.server_info.name == "worker-rw"
                    info_ro = await call_tool_json(sess_ro, "device.info", {})
                    assert info_ro["deviceName"] == "worker-rw"
                    assert [n["name"] for n in info_ro["fleetNodes"]] == ["worker-rw"]

                    # Read succeeds; write & cross-node call are denied!
                    rd = await call_tool_json(
                        sess_ro, "fs.read", {"path": str(rw_workspace / "from_hub.txt")}
                    )
                    assert rd["ok"] is True and "isolated-ok" in rd["content"]

                    wr_blocked = await call_tool_json(
                        sess_ro,
                        "fs.write",
                        {"path": str(rw_workspace / "nope.txt"), "content": "x"},
                    )
                    assert wr_blocked["ok"] is False
                    assert wr_blocked["rule"] == "oauth_scope:read_only"

                    cross_blocked = await call_tool_json(
                        sess_ro, "device.info", {"node": "hub-mini"}
                    )
                    assert cross_blocked["ok"] is False
                    assert cross_blocked["rule"] == "oauth_scope:node_denied"

                # Multi-node root token advertises fleet identity `device-gateway`.
                tok_multi, _ = _issue_scoped_token(
                    http,
                    resource_url=root_url,
                    grants={"hub-mini": "read_only", "worker-rw": "read_only"},
                )
                async with _mcp_at_url(root_url, tok_multi["access_token"]) as sess_multi:
                    assert sess_multi._dg_init.server_info.name == "device-gateway"

                # --- Layer 2: Node-Local Sovereignty (`--max-mode read_only` & local `dg mode`) ---
                tok_for_worker_ro, _ = _issue_scoped_token(
                    http,
                    resource_url=f"{hub.base}/{SECRET}/nodes/worker-ro/mcp",
                    grants={"worker-ro": "normal"},
                )
                async with _mcp_at_url(
                    f"{hub.base}/{SECRET}/nodes/worker-ro/mcp",
                    tok_for_worker_ro["access_token"],
                ) as sess_sov:
                    ro_read = await call_tool_json(
                        sess_sov, "fs.read", {"path": str(ro_workspace / "readme.txt")}
                    )
                    assert ro_read["ok"] is True
                    # Even with Hub=normal and OAuth=normal, worker-ro rejects writes locally.
                    sov_write = await call_tool_json(
                        sess_sov,
                        "fs.write",
                        {"path": str(ro_workspace / "hack.txt"), "content": "no"},
                    )
                    assert sov_write["ok"] is False
                    assert sov_write["rule"] == "node_local:max_mode_read_only"
                    assert not (ro_workspace / "hack.txt").exists()

                # Local `dg mode paused` on worker-rw overrides Hub and blocks immediately.
                assert _invoke_with_home(rw_home, ["mode", "paused"]).exit_code == 0
                async with _mcp_at_url(iso_url, tok_iso["access_token"]) as sess:
                    paused_res = await call_tool_json(sess, "device.info", {})
                    assert paused_res["ok"] is False
                    assert paused_res["rule"] == "node_local:paused"
                assert _invoke_with_home(rw_home, ["mode", "normal"]).exit_code == 0

                # --- Layer 3: Hub `locked` Mode & Time-Bounded Unlock Lease ---
                assert _invoke_with_home(hub_home, ["node", "lock", "worker-rw"]).exit_code == 0
                async with _mcp_at_url(iso_url, tok_iso["access_token"]) as sess:
                    locked_res = await call_tool_json(sess, "device.info", {})
                    assert locked_res["ok"] is False
                    assert locked_res["rule"] == "hub_node:locked"

                    assert (
                        _invoke_with_home(
                            hub_home, ["node", "unlock", "worker-rw", "--ttl", "15m"]
                        ).exit_code
                        == 0
                    )
                    unlocked_res = await call_tool_json(sess, "device.info", {})
                    assert unlocked_res["ok"] is True
                    assert unlocked_res["deviceName"] == "worker-rw"

                    assert (
                        _invoke_with_home(
                            hub_home, ["node", "unlock", "worker-rw", "--revoke"]
                        ).exit_code
                        == 0
                    )
                    relocked_res = await call_tool_json(sess, "device.info", {})
                    assert relocked_res["ok"] is False
                    assert relocked_res["rule"] == "hub_node:locked"


def test_linux_systemd_user_lifecycle_unit(
    dg_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("systemctl", FAKE_SYSTEMCTL),
        ("cloudflared", "#!/bin/sh\nexit 0\n"),
    ):
        f = bin_dir / name
        f.write_text(body, encoding="utf-8")
        f.chmod(0o755)
    home_dir = tmp_path / "linux_home"
    home_dir.mkdir()
    ctl_log = tmp_path / "systemctl.log"

    monkeypatch.setattr(os.sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_dir / ".config"))
    monkeypatch.setenv("SYSTEMCTL_LOG", str(ctl_log))
    monkeypatch.setenv("PATH", str(bin_dir))

    fake_tok = base64.b64encode(
        json.dumps({"t": "11111111-2222-3333-4444-555555555555"}).encode()
    ).decode()
    init_res = CliRunner().invoke(
        main,
        ["init", "--domain", "hub.example.com", "--token-stdin"],
        input=fake_tok + "\n",
    )
    assert init_res.exit_code == 0, init_res.output

    doc_res = CliRunner().invoke(main, ["doctor"])
    assert doc_res.exit_code == 0, doc_res.output
    assert "snapshot trash vault" in doc_res.output

    up_res = CliRunner().invoke(main, ["up"])
    assert up_res.exit_code == 0, up_res.output
    gw_unit = service.systemd_unit_path()
    tn_unit = service.systemd_tunnel_unit_path()
    assert gw_unit.is_file() and tn_unit.is_file()
    assert 'Environment="TUNNEL_TOKEN_FILE=' in tn_unit.read_text(encoding="utf-8")
    assert fake_tok not in tn_unit.read_text(encoding="utf-8")

    assert CliRunner().invoke(main, ["restart"]).exit_code == 0
    assert CliRunner().invoke(main, ["down"]).exit_code == 0

    # When switched to joined worker mode, `dg up` automatically retires `dg-tunnel.service`.
    cfg_data = json.loads((dg_home / "config.jsonc").read_text(encoding="utf-8"))
    cfg_data["hub"] = {
        "url": "https://hub.example.com",
        "pathSecret": "secret123",
        "nodeName": "linux-vps",
        "nodeToken": "t" * 32,
        "maxMode": "read_only",
    }
    (dg_home / "config.jsonc").write_text(json.dumps(cfg_data), encoding="utf-8")
    up_worker = CliRunner().invoke(main, ["up"])
    assert up_worker.exit_code == 0, up_worker.output
    assert not tn_unit.exists()
    assert "retired local tunnel daemon" in up_worker.output

    assert CliRunner().invoke(main, ["uninstall"]).exit_code == 0
    assert not gw_unit.exists()
    calls = ctl_log.read_text(encoding="utf-8")
    assert "systemctl --user daemon-reload" in calls
    assert "systemctl --user enable --now device-gateway.service" in calls


async def test_tailnet_console_self_service_and_dual_plane_e2e(tmp_path: Path) -> None:
    import datetime as dt
    import socket
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    from device_gateway.tls import HotReloadSSLManager, cert_expiry_info

    # 1. Verify HotReloadSSLManager hot-swaps renewed certs on disk without restart.
    def _write_self_signed(cn: str, cert_p: Path, key_p: Path) -> None:
        k = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
            .public_key(k.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=60))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(cn)]), critical=False)
            .sign(k, hashes.SHA256())
        )
        key_p.write_bytes(
            k.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        cert_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    _write_self_signed("v1.dg-admin.test", cert_file, key_file)
    assert cert_expiry_info(cert_file)["domains"] == ["v1.dg-admin.test"]
    mgr = HotReloadSSLManager(cert_file, key_file)

    def _handshake_cn() -> str:
        c_sock, s_sock = socket.socketpair()
        client_ctx = ssl.create_default_context()
        client_ctx.check_hostname = False
        client_ctx.verify_mode = ssl.CERT_NONE
        import threading

        peer_der: list[bytes] = []

        def _srv() -> None:
            with s_sock, mgr.ssl_context.wrap_socket(s_sock, server_side=True) as tls_s:
                tls_s.recv(4)

        t = threading.Thread(target=_srv)
        t.start()
        with c_sock, client_ctx.wrap_socket(
            c_sock, server_hostname="dg-admin.test"
        ) as tls_c:
            peer_der.append(tls_c.getpeercert(binary_form=True) or b"")
            tls_c.sendall(b"ping")
        t.join(timeout=5)
        parsed = x509.load_der_x509_certificate(peer_der[0])
        return str(parsed.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value)

    assert _handshake_cn() == "v1.dg-admin.test"
    time.sleep(0.01)
    _write_self_signed("v2.dg-admin.test", cert_file, key_file)
    assert _handshake_cn() == "v2.dg-admin.test"

    # 2. Verify Dual-Plane Isolation + Root Console `/` Self-Service + Passwordless `/approve`.
    hub_home = tmp_path / "dual_plane_hub"
    with running_gateway(
        hub_home,
        config_extra={
            "deviceName": "macmini",
            "console": {"tailnetOnly": True},
        },
    ) as hub:
        # Update console.url dynamically to hub.base so loopback simulates Tailnet Console origin.
        cfg_p = hub_home / "config.jsonc"
        cfg_d = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg_d["console"]["url"] = hub.base

        with httpx.Client(base_url=hub.base, timeout=15.0) as pub_sim:
            # Cloudflare / public Host traffic to Console & /approve MUST return 404!
            for blocked_path in (
                "/",
                "/api/state",
                f"/{SECRET}/audit",
                "/approve?ticket=abc",
                f"/{SECRET}/approve?ticket=abc",
            ):
                r_cf = pub_sim.get(
                    blocked_path, headers={"CF-Connecting-IP": "203.0.113.9"}
                )
                assert r_cf.status_code == 404, (blocked_path, r_cf.status_code)
                r_host = pub_sim.get(
                    blocked_path, headers={"Host": "dg.anondev.tech"}
                )
                assert r_host.status_code == 404, (blocked_path, r_host.status_code)

            # Public Agent / OAuth endpoints remain accessible even with Cloudflare headers!
            assert (
                pub_sim.get(
                    "/healthz", headers={"CF-Connecting-IP": "203.0.113.9"}
                ).status_code
                == 200
            )
            assert (
                pub_sim.get(
                    "/.well-known/oauth-authorization-server",
                    headers={"CF-Connecting-IP": "203.0.113.9"},
                ).status_code
                == 200
            )

        # Tailnet / Loopback Console Plane: root `/` login, self-service APIs, & 1-click /approve!
        with httpx.Client(base_url=hub.base, timeout=15.0) as admin:
            login_get = admin.get("/")
            assert login_get.status_code == 200
            assert "Tailnet 总控台" in login_get.text

            login_post = admin.post("/", data={"password": PASSWORD}, follow_redirects=False)
            assert login_post.status_code == 303

            dash = admin.get("/")
            assert dash.status_code == 200
            assert "+ 添加机器" in dash.text
            assert "接入 AI 客户端" in dash.text
            assert "data-nav-page='tools'" in dash.text
            assert "data-nav-page='access'" in dash.text
            assert "class='status-strip'" in dash.text
            assert "class='settings-section'" in dash.text

            # Self-service: issue node enrollment command from browser API
            ss_node = admin.post(
                "/api/self-service",
                json={
                    "action": "issue_node_enroll",
                    "node_name": "vps-tw",
                    "hub_mode": "read_only",
                    "max_mode": "read_only",
                    "ttl_seconds": 600,
                },
            )
            assert ss_node.status_code == 200
            nd = ss_node.json()
            assert nd["ok"] is True and nd["node_name"] == "vps-tw"
            assert "dg join" in nd["mise_install_cmd"]
            assert "/nodes/vps-tw/mcp" in nd["isolated_mcp_url"]

            # Enroll vps-tw using the browser-issued enrollment code!
            enr = admin.post(
                f"/{SECRET}/nodes/enroll",
                json={"code": nd["code"], "node_name": "vps-tw"},
            )
            assert enr.status_code == 200 and enr.json()["ok"] is True

            # Self-service: issue 90s pairing code
            ss_pair = admin.post(
                "/api/self-service",
                json={"action": "issue_pair_code", "ttl_seconds": 90},
            )
            assert ss_pair.status_code == 200 and len(ss_pair.json()["code"]) >= 8

            # Passwordless OAuth `/approve` using active Console session cookie!
            cid = oauth_register(admin)
            ticket, verifier = _authorize_for_resource(
                admin, cid, f"{hub.base}/{SECRET}/nodes/macmini/mcp"
            )
            ap_page = admin.get(f"/approve?ticket={ticket}")
            assert ap_page.status_code == 200
            assert "内网已登录 · 免密批准" in ap_page.text
            ap_post = admin.post(
                "/approve",
                data={"ticket": ticket, "grant_macmini": "read_only"},
                follow_redirects=False,
            )
            assert ap_post.status_code == 302
            code = urllib.parse.parse_qs(
                urllib.parse.urlparse(ap_post.headers["location"]).query
            )["code"][0]
            tok = oauth_token(admin, cid, code, verifier)

            # Verify token works, shows up in Console OAuth grants, and 1-click revoke kills it!
            async with _mcp_at_url(
                f"{hub.base}/{SECRET}/nodes/macmini/mcp", tok["access_token"]
            ) as sess:
                info = await call_tool_json(sess, "device.info", {})
                assert info["ok"] is True

            dash_after = admin.get("/")
            assert "pytest-gemini" in dash_after.text

            rev_post = admin.post(
                "/",
                data={
                    "action": "revoke_oauth_client",
                    "client_id": cid,
                    "client_name": "pytest-gemini",
                },
                follow_redirects=False,
            )
            assert rev_post.status_code == 303
            dead_probe = admin.post(
                f"/{SECRET}/nodes/macmini/mcp",
                headers={"Authorization": f"Bearer {tok['access_token']}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert dead_probe.status_code == 401

            # Self-service: live Owner password rotation keeps current session alive
            rot = admin.post(
                "/api/self-service",
                json={
                    "action": "change_owner_password",
                    "current_password": PASSWORD,
                    "new_password": "new-super-strong-pw-2026",
                },
            )
            assert rot.status_code == 200 and rot.json()["ok"] is True
            assert admin.get("/api/state").status_code == 200

    # 3. Single-Domain Split-Horizon (`https://dg.anondev.tech` on BOTH planes) +
    #    physical port isolation (`http_port` vs `tls_port`) + mandatory intranet login auth.
    split_home = tmp_path / "split_horizon_hub"
    tls_dir = split_home / "tls"
    tls_dir.mkdir(parents=True, exist_ok=True)
    _write_self_signed("dg.anondev.tech", tls_dir / "fullchain.pem", tls_dir / "privkey.pem")
    tls_port = free_port()
    with running_gateway(
        split_home,
        config_extra={
            "deviceName": "macmini",
            "publicBaseUrl": "https://dg.anondev.tech",
            "console": {
                "url": "https://dg.anondev.tech",
                "tailnetOnly": True,
                "tlsPort": tls_port,
            },
        },
    ) as split_hub:
        # Wait briefly for secondary TLS listener on `tls_port` to bind alongside `http_port`.
        tls_base = f"https://127.0.0.1:{tls_port}"
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            with contextlib.suppress(Exception):
                r_probe = httpx.get(f"{tls_base}/healthz", verify=False, timeout=1.0)
                if r_probe.status_code == 200:
                    break
            time.sleep(0.05)

        # Public Tunnel listener (`http_port`): same Host `dg.anondev.tech` MUST return 404 on
        # all Control Plane paths even WITHOUT `CF-*` headers, while Agent APIs return 200!
        with httpx.Client(base_url=split_hub.base, timeout=15.0) as tunnel_plane:
            for ctrl_path in (
                "/",
                "/api/state",
                f"/{SECRET}/audit",
                "/approve?ticket=t1",
                f"/{SECRET}/approve?ticket=t1",
            ):
                r_stripped = tunnel_plane.get(ctrl_path, headers={"Host": "dg.anondev.tech"})
                assert r_stripped.status_code == 404, (ctrl_path, r_stripped.status_code)
            assert (
                tunnel_plane.post(
                    "/api/self-service",
                    headers={"Host": "dg.anondev.tech"},
                    json={"action": "issue_pair_code"},
                ).status_code
                == 404
            )
            assert (
                tunnel_plane.get("/healthz", headers={"Host": "dg.anondev.tech"}).status_code
                == 200
            )
            prm = tunnel_plane.get(
                "/.well-known/oauth-authorization-server",
                headers={"Host": "dg.anondev.tech"},
            )
            assert prm.status_code == 200
            assert prm.json()["issuer"].rstrip("/") == "https://dg.anondev.tech"

        # Tailnet TLS listener (`tls_port`): same Host `dg.anondev.tech` reaches Control Plane,
        # rejects spoofed CF-* headers, and STRICTLY requires Owner password login authentication!
        with httpx.Client(
            base_url=tls_base,
            verify=False,
            headers={"Host": "dg.anondev.tech"},
            timeout=15.0,
        ) as tailnet_plane:
            assert (
                tailnet_plane.get(
                    "/", headers={"CF-Connecting-IP": "198.51.100.7"}
                ).status_code
                == 404
            )
            unauth_home = tailnet_plane.get("/")
            assert unauth_home.status_code == 200
            assert "Tailnet 总控台" in unauth_home.text
            assert "+ 添加机器" not in unauth_home.text
            assert tailnet_plane.get("/api/state").status_code == 401
            assert (
                tailnet_plane.post(
                    "/api/self-service",
                    headers={"Origin": "https://dg.anondev.tech"},
                    json={"action": "issue_pair_code"},
                ).status_code
                == 401
            )

            bad_pw = tailnet_plane.post(
                "/",
                headers={"Origin": "https://dg.anondev.tech"},
                data={"password": "wrong-password"},
                follow_redirects=False,
            )
            assert bad_pw.status_code == 401

            good_pw = tailnet_plane.post(
                "/",
                headers={"Origin": "https://dg.anondev.tech"},
                data={"password": PASSWORD},
                follow_redirects=False,
            )
            assert good_pw.status_code == 303
            authed_home = tailnet_plane.get("/")
            assert authed_home.status_code == 200
            assert "+ 添加机器" in authed_home.text
            assert tailnet_plane.get("/api/state").status_code == 200

            logout = tailnet_plane.post(
                "/",
                headers={"Origin": "https://dg.anondev.tech"},
                data={"action": "logout"},
                follow_redirects=False,
            )
            assert logout.status_code == 303
            assert tailnet_plane.get("/api/state").status_code == 401


async def test_fleet_path_rules_live_sync_and_remote_check_path_e2e(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub_rules_home"
    worker_home = tmp_path / "worker_rules_home"
    worker_ws = tmp_path / "worker_ws"
    blocked_dir = worker_ws / "blocked"
    blocked_dir.mkdir(parents=True)
    secret_file = blocked_dir / "secret.txt"
    secret_file.write_text("top-secret-local\n", encoding="utf-8")
    blocked_real = str(Path(os.path.realpath(blocked_dir)))
    secret_real = str(Path(os.path.realpath(secret_file)))

    with running_gateway(hub_home, config_extra={"deviceName": "hub-mini"}) as hub:
        tok_out = _invoke_with_home(
            hub_home, ["node", "token", "--name", "worker-sync", "--mode", "normal"]
        )
        assert tok_out.exit_code == 0, tok_out.output
        code = re.search(r"enrollment code:\s+([A-Z0-9-]+)", tok_out.output).group(1)

        join_res = _invoke_with_home(
            worker_home,
            [
                "join",
                f"{hub.base}/{SECRET}",
                "--name",
                "worker-sync",
                "--token",
                code,
                "--max-mode",
                "normal",
            ],
        )
        assert join_res.exit_code == 0, join_res.output
        worker_cfg = json.loads((worker_home / "config.jsonc").read_text(encoding="utf-8"))

        with httpx.Client(base_url=hub.base, timeout=15.0) as http:
            login = http.post(
                f"/{SECRET}/audit",
                data={"password": PASSWORD},
                follow_redirects=False,
            )
            assert login.status_code == 303

            # 1. Create a per-node rule while worker-sync is OFFLINE
            r_add = http.post(
                f"/{SECRET}/audit",
                data={
                    "action": "upsert_path_rule",
                    "view": "permissions",
                    "scope": "worker-sync",
                    "path": blocked_real,
                    "access": "none",
                    "note": "block while offline",
                },
                follow_redirects=False,
            )
            assert r_add.status_code == 303

            # Offline static estimate reflects the queued Hub rule
            off_sim = http.get(
                f"/{SECRET}/audit/check-path",
                params={"path": secret_real, "node": "worker-sync"},
            )
            assert off_sim.status_code == 200
            off_j = off_sim.json()
            assert off_j["ok"] is True
            assert off_j["node"] == "worker-sync"
            assert off_j["online"] is False
            assert off_j["offline_estimate"] is True
            assert off_j["read"] is False and off_j["write"] is False
            assert off_j["matched_rule"]["scope"] == "worker-sync"

            # 2. Boot worker-sync -> Hub automatically syncs rules on `hello` handshake
            worker_extra = {
                "deviceName": "worker-sync",
                "roots": [str(worker_ws)],
                "hub": worker_cfg["hub"],
                "mounts": {},
            }
            with running_gateway(worker_home, config_extra=worker_extra):
                _wait_nodes_online(hub, {"worker-sync"})

                # Console HTML renders centralized scope selector & per-node simulator
                html = http.get(f"/{SECRET}/audit?view=permissions").text
                assert "name='scope'" in html
                assert "id='perm-check-node'" in html
                assert "worker-sync" in html

                # Live remote check-path RPC evaluates directly on online worker-sync
                live_blocked = http.get(
                    f"/{SECRET}/audit/check-path",
                    params={"path": secret_real, "node": "worker-sync"},
                )
                assert live_blocked.status_code == 200
                lb_j = live_blocked.json()
                assert lb_j["ok"] is True
                assert lb_j["node"] == "worker-sync"
                assert lb_j["online"] is True
                assert lb_j["offline_estimate"] is False
                assert lb_j["resolved"] == secret_real
                assert lb_j["read"] is False and lb_j["write"] is False

                # Live MCP fs.read on worker-sync is blocked by synced Hub rule
                iso_url = f"{hub.base}/{SECRET}/nodes/worker-sync/mcp"
                tok, _ = _issue_scoped_token(
                    http, resource_url=iso_url, grants={"worker-sync": "normal"}
                )
                async with _mcp_at_url(iso_url, tok["access_token"]) as sess:
                    rd_denied = await call_tool_json(sess, "fs.read", {"path": secret_real})
                    assert rd_denied["ok"] is False
                    assert "directory rule" in rd_denied["error"]

                    # 3. Mutate rule on Hub -> pushed live over WS with NO worker restart
                    r_allow = http.post(
                        f"/{SECRET}/audit",
                        data={
                            "action": "upsert_path_rule",
                            "view": "permissions",
                            "scope": "worker-sync",
                            "path": blocked_real,
                            "access": "read_write",
                            "note": "live unblock",
                        },
                        follow_redirects=False,
                    )
                    assert r_allow.status_code == 303

                    # Wait briefly for WS frame to land and verify live check-path + fs.write
                    deadline = time.time() + 5.0
                    live_ok_j: dict = {}
                    while time.time() < deadline:
                        resp = http.get(
                            f"/{SECRET}/audit/check-path",
                            params={"path": secret_real, "node": "worker-sync"},
                        )
                        live_ok_j = resp.json()
                        if live_ok_j.get("read") is True and live_ok_j.get("write") is True:
                            break
                        time.sleep(0.1)
                    assert live_ok_j["online"] is True
                    assert live_ok_j["read"] is True and live_ok_j["write"] is True

                    wr_ok = await call_tool_json(
                        sess,
                        "fs.write",
                        {"path": str(blocked_dir / "synced.txt"), "content": "live-push-ok\n"},
                    )
                    assert wr_ok["ok"] is True
                    assert (blocked_dir / "synced.txt").read_text(encoding="utf-8") == (
                        "live-push-ok\n"
                    )


async def test_unified_fleet_console_parity_e2e(tmp_path: Path) -> None:
    """Verify v0.4.9 unified fleet parity:
    1. Hub-self independent per-node mode (read_only / locked / 15m lease) without affecting workers
    2. Multi-device `check-path?node=*` live comparison across Hub + online worker
    3. Cross-node snapshot `GET /diff` & `POST action=undo_snapshot` restoring worker file from Hub
    4. Worker background job visibility & remote `cancel_job` RPC from Hub console
    """
    hub_home = tmp_path / "unified_hub"
    hub_ws = tmp_path / "unified_hub_ws"
    hub_ws.mkdir()
    worker_home = tmp_path / "unified_worker"
    worker_ws = tmp_path / "unified_worker_ws"
    worker_ws.mkdir()
    target_file = worker_ws / "demo.txt"
    target_file.write_text("original-v1\n", encoding="utf-8")

    with running_gateway(
        hub_home, config_extra={"deviceName": "hub-mini", "roots": [str(hub_ws)]}
    ) as hub:
        tok_out = _invoke_with_home(
            hub_home, ["node", "token", "--name", "worker-mac", "--mode", "normal"]
        )
        assert tok_out.exit_code == 0, tok_out.output
        code = re.search(r"enrollment code:\s+([A-Z0-9-]+)", tok_out.output).group(1)
        join_res = _invoke_with_home(
            worker_home,
            [
                "join",
                f"{hub.base}/{SECRET}",
                "--name",
                "worker-mac",
                "--token",
                code,
                "--max-mode",
                "normal",
            ],
        )
        assert join_res.exit_code == 0, join_res.output
        worker_cfg = json.loads((worker_home / "config.jsonc").read_text(encoding="utf-8"))
        worker_extra = {
            "deviceName": "worker-mac",
            "roots": [str(worker_ws)],
            "hub": worker_cfg["hub"],
            "mounts": {},
        }
        with running_gateway(worker_home, config_extra=worker_extra):
            _wait_nodes_online(hub, {"worker-mac"})

            with httpx.Client(base_url=hub.base, timeout=15.0) as http:
                assert (
                    http.post(
                        f"/{SECRET}/audit",
                        data={"password": PASSWORD},
                        follow_redirects=False,
                    ).status_code
                    == 303
                )

                # 1. Unified console HTML has neutral title, symmetric hub-self controls,
                # worker uptime/disk telemetry, and fleet capability filter bar.
                html = http.get(f"/{SECRET}/audit").text
                assert "<title>DeviceGateway 总控台</title>" in html
                assert "中枢: hub-mini" not in html
                assert "name='node_name' value='hub-mini'" in html
                assert "data-cap-filter='all'" in html
                assert "data-cap-filter='worker-mac'" in html
                assert "<option value='*' selected>全部设备（对比试测）</option>" in html

                # 2. Multi-device check-path?node=* evaluates both hub-mini & worker-mac live
                multi_resp = http.get(
                    f"/{SECRET}/audit/check-path",
                    params={"path": "~/Documents/test.md", "node": "*"},
                )
                assert multi_resp.status_code == 200
                mj = multi_resp.json()
                assert mj["ok"] is True and mj["multi"] is True
                by_node = {r["node"]: r for r in mj["results"]}
                assert set(by_node) == {"hub-mini", "worker-mac"}
                assert by_node["hub-mini"]["online"] is True
                assert by_node["worker-mac"]["online"] is True

                # 3. Hub-self independent per-node mode (read_only / locked / lease)
                assert (
                    http.post(
                        f"/{SECRET}/audit",
                        data={
                            "action": "set_node_mode",
                            "view": "fleet",
                            "node_name": "hub-mini",
                            "hub_mode": "read_only",
                        },
                        follow_redirects=False,
                    ).status_code
                    == 303
                )
                root_url = f"{hub.base}/{SECRET}/mcp"
                tok, _ = _issue_scoped_token(
                    http,
                    resource_url=root_url,
                    grants={"hub-mini": "normal", "worker-mac": "normal"},
                )
                async with _mcp_at_url(root_url, tok["access_token"]) as sess:
                    # Hub-self write is blocked, while worker-mac write succeeds!
                    hub_wr = await call_tool_json(
                        sess,
                        "fs.write",
                        {
                            "node": "hub-mini",
                            "path": str(hub_ws / "blocked.txt"),
                            "content": "nope",
                        },
                    )
                    assert hub_wr["ok"] is False
                    assert hub_wr["rule"] == "hub_node:read_only"

                    w_wr = await call_tool_json(
                        sess,
                        "fs.write",
                        {
                            "node": "worker-mac",
                            "path": str(target_file),
                            "content": "updated-v2\n",
                        },
                    )
                    assert w_wr["ok"] is True
                    snap_id = str(w_wr["snapshot_id"])
                    assert target_file.read_text(encoding="utf-8") == "updated-v2\n"

                    # Hub-self locked blocks even device.info; 15m lease unlocks it
                    assert (
                        http.post(
                            f"/{SECRET}/audit",
                            data={
                                "action": "set_node_mode",
                                "view": "fleet",
                                "node_name": "hub-mini",
                                "hub_mode": "locked",
                            },
                            follow_redirects=False,
                        ).status_code
                        == 303
                    )
                    hub_locked = await call_tool_json(sess, "device.info", {"node": "hub-mini"})
                    assert hub_locked["ok"] is False
                    assert hub_locked["rule"] == "hub_node:locked"

                    assert (
                        http.post(
                            f"/{SECRET}/audit",
                            data={
                                "action": "unlock_node_lease",
                                "view": "fleet",
                                "node_name": "hub-mini",
                                "lease_mode": "normal",
                                "ttl_seconds": "900",
                            },
                            follow_redirects=False,
                        ).status_code
                        == 303
                    )
                    hub_unlk = await call_tool_json(sess, "device.info", {"node": "hub-mini"})
                    assert hub_unlk["ok"] is True

                    # 4. Cross-node snapshot Diff & Undo from Hub console
                    diff_r = http.get(
                        f"/{SECRET}/audit/diff", params={"snapshot_id": snap_id}
                    )
                    assert diff_r.status_code == 200
                    dj = diff_r.json()
                    assert dj["ok"] is True
                    assert dj["node"] == "worker-mac"
                    assert "-original-v1" in dj["diff"]
                    assert "+updated-v2" in dj["diff"]

                    undo_r = http.post(
                        f"/{SECRET}/audit",
                        data={"action": "undo_snapshot", "snapshot_id": snap_id},
                        follow_redirects=False,
                    )
                    assert undo_r.status_code == 303
                    assert target_file.read_text(encoding="utf-8") == "original-v1\n"

                    # 5. Remote worker background job appears in Hub console & can be cancelled
                    job_res = await call_tool_json(
                        sess,
                        "job.start",
                        {
                            "node": "worker-mac",
                            "agent": "shell",
                            "prompt": "sleep 25",
                            "cwd": str(worker_ws),
                        },
                    )
                    assert job_res["ok"] is True
                    jid = str(job_res["job_id"])

                    deadline = time.time() + 6.0
                    found_in_html = False
                    while time.time() < deadline:
                        j_html = http.get(f"/{SECRET}/audit?view=jobs").text
                        if f"id='job-{jid}'" in j_html and "worker-mac" in j_html:
                            found_in_html = True
                            break
                        time.sleep(0.2)
                    assert found_in_html, "worker job did not appear in Hub console"

                    cancel_r = http.post(
                        f"/{SECRET}/audit",
                        data={
                            "action": "cancel_job",
                            "view": "jobs",
                            "node": "worker-mac",
                            "job_id": jid,
                        },
                        follow_redirects=False,
                    )
                    assert cancel_r.status_code == 303

                    st_deadline = time.time() + 6.0
                    final_st = ""
                    while time.time() < st_deadline:
                        st_res = await call_tool_json(
                            sess, "job.status", {"node": "worker-mac", "job_id": jid}
                        )
                        final_st = str(st_res.get("state") or "")
                        if final_st == "cancelled":
                            break
                        time.sleep(0.15)
                    assert final_st == "cancelled"


@pytest.mark.asyncio
async def test_node_scoped_rules_via_hub_e2e(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub_rules_home"
    worker_home = tmp_path / "worker_rules_home"
    hub_rules = tmp_path / "hub_AGENTS.md"
    worker_rules = tmp_path / "worker_AGENTS.md"
    hub_body = "HUB-ONLY-RULE\n"
    worker_body = "WORKER-ONLY-RULE\n" + ("w" * 7000) + "\nWORKER-TAIL\n"
    hub_rules.write_text(hub_body, encoding="utf-8")
    worker_rules.write_text(worker_body, encoding="utf-8")

    with running_gateway(
        hub_home,
        config_extra={"deviceName": "hub-mini", "rulesFiles": [str(hub_rules)]},
    ) as hub:
        tok_out = _invoke_with_home(
            hub_home, ["node", "token", "--name", "worker-rules", "--mode", "normal"]
        )
        assert tok_out.exit_code == 0, tok_out.output
        code = re.search(r"enrollment code:\s+([A-Z0-9-]+)", tok_out.output).group(1)
        join = _invoke_with_home(
            worker_home,
            [
                "join",
                f"{hub.base}/{SECRET}",
                "--name",
                "worker-rules",
                "--token",
                code,
                "--max-mode",
                "normal",
            ],
        )
        assert join.exit_code == 0, join.output
        worker_cfg = json.loads((worker_home / "config.jsonc").read_text(encoding="utf-8"))
        worker_extra = {
            "deviceName": "worker-rules",
            "hub": worker_cfg["hub"],
            "rulesFiles": [str(worker_rules)],
        }
        with running_gateway(worker_home, config_extra=worker_extra):
            _wait_nodes_online(hub, {"worker-rules"}, min_tools={"worker-rules": 23})
            with httpx.Client(base_url=hub.base, timeout=15.0) as http:
                root_url = f"{hub.base}/{SECRET}/mcp"
                tok, _ = _issue_scoped_token(
                    http,
                    resource_url=root_url,
                    grants={"hub-mini": "normal", "worker-rules": "normal"},
                )
                async with _mcp_at_url(root_url, tok["access_token"]) as sess:
                    inst = sess._dg_init.instructions or ""
                    assert "HUB-ONLY-RULE" not in inst
                    assert "WORKER-ONLY-RULE" not in inst
                    assert "rules.read" in inst and "skill.list" in inst

                    hub_info = await call_tool_json(sess, "device.info", {"node": "hub-mini"})
                    worker_info = await call_tool_json(
                        sess, "device.info", {"node": "worker-rules"}
                    )
                    assert hub_info["rules"][0]["exists"] is True
                    assert worker_info["rules"][0]["exists"] is True
                    assert "HUB-ONLY-RULE" not in json.dumps(hub_info)
                    assert "WORKER-ONLY-RULE" not in json.dumps(worker_info)

                    hub_read = await call_tool_json(sess, "rules.read", {"node": "hub-mini"})
                    assert hub_read["ok"] is True
                    assert hub_read["rules"][0]["text"] == hub_body

                    worker_read = await call_tool_json(
                        sess, "rules.read", {"node": "worker-rules"}
                    )
                    assert worker_read["ok"] is True
                    assert worker_read["rules"][0]["text"] == worker_body
                    assert "WORKER-TAIL" in worker_read["rules"][0]["text"]
                    assert worker_read["rules"][0]["truncated"] is False

                    worker_list = await call_tool_json(
                        sess, "rules.list", {"node": "worker-rules"}
                    )
                    assert (
                        worker_list["rules"][0]["sha256"]
                        == hashlib.sha256(worker_body.encode("utf-8")).hexdigest()
                    )

                    # Editing the worker's local file is visible immediately through the Hub,
                    # while the Hub's own rules stay isolated.
                    worker_rules.write_text("WORKER-RULES-V2\n", encoding="utf-8")
                    worker_read2 = await call_tool_json(
                        sess, "rules.read", {"node": "worker-rules"}
                    )
                    assert worker_read2["rules"][0]["text"] == "WORKER-RULES-V2\n"
                    hub_read2 = await call_tool_json(sess, "rules.read", {"node": "hub-mini"})
                    assert hub_read2["rules"][0]["text"] == hub_body

                # Pinned per-node endpoint defaults to that node's own rules (no `node` arg).
                pinned_url = f"{hub.base}/{SECRET}/nodes/worker-rules/mcp"
                tok_pin, _ = _issue_scoped_token(
                    http, resource_url=pinned_url, grants={"worker-rules": "normal"}
                )
                async with _mcp_at_url(pinned_url, tok_pin["access_token"]) as pinned_sess:
                    assert "WORKER-RULES-V2" not in (pinned_sess._dg_init.instructions or "")
                    pinned_read = await call_tool_json(pinned_sess, "rules.read", {})
                    assert pinned_read["ok"] is True
                    assert pinned_read["rules"][0]["text"] == "WORKER-RULES-V2\n"


@pytest.mark.asyncio
async def test_virtual_remote_node_rules_e2e(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub_remote_rules"
    hub_rules = tmp_path / "hub-rules.md"
    hub_rules.write_text("HUB-RULE\n", encoding="utf-8")
    remote_rules = tmp_path / "oneplus-rules.md"
    remote_body = "ANDROID-OWNER-RULE\n" + ("a" * 6500) + "\nANDROID-TAIL\n"
    remote_rules.write_text(remote_body, encoding="utf-8")
    remote_instructions = "FAKE-REMOTE-MCP-INSTRUCTIONS\nConfirm before shell.\n"

    rport = free_port()
    fixture = Path(__file__).resolve().parent.parent / "fixtures" / "fake_remote_mcp.py"
    env = os.environ.copy()
    env["FAKE_REMOTE_INSTRUCTIONS"] = remote_instructions
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, str(fixture), str(rport)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with running_gateway(
            hub_home,
            config_extra={
                "deviceName": "hub-mini",
                "rulesFiles": [str(hub_rules)],
                "remoteNodes": {
                    "fake-remote": {
                        "url": f"http://127.0.0.1:{rport}/mcp",
                        "readOnlyTools": ["context"],
                        "rulesFiles": [str(remote_rules)],
                        "osName": "Android",
                        "deviceModel": "Fake Phone",
                    }
                },
            },
        ) as hub:
            _wait_nodes_online(hub, {"fake-remote"}, timeout=25.0)
            with httpx.Client(base_url=hub.base, timeout=15.0) as http:
                root_url = f"{hub.base}/{SECRET}/mcp"
                tok, _ = _issue_scoped_token(
                    http,
                    resource_url=root_url,
                    grants={"hub-mini": "normal", "fake-remote": "normal"},
                )
                async with _mcp_at_url(root_url, tok["access_token"]) as sess:
                    inst = sess._dg_init.instructions or ""
                    assert "rules.read" in inst and "skill.list" in inst
                    assert "ANDROID-OWNER-RULE" not in inst
                    assert "FAKE-REMOTE-MCP-INSTRUCTIONS" not in inst
                    tools = {t.name for t in (await sess.list_tools()).tools}
                    assert {"rules.list", "rules.read"} <= tools

                    listed = await call_tool_json(sess, "rules.list", {"node": "fake-remote"})
                    assert listed["ok"] is True
                    assert [e["source"] for e in listed["rules"]] == [
                        "file",
                        "mcp-instructions",
                    ]

                    read = await call_tool_json(sess, "rules.read", {"node": "fake-remote"})
                    assert read["ok"] is True
                    entries = {e["source"]: e for e in read["rules"]}
                    assert entries["file"]["text"] == remote_body
                    assert entries["file"]["truncated"] is False
                    assert "ANDROID-TAIL" in entries["file"]["text"]
                    assert entries["mcp-instructions"]["text"] == remote_instructions.strip()

                    info = await call_tool_json(sess, "device.info", {"node": "fake-remote"})
                    assert info["virtualNode"] is True
                    assert [e["source"] for e in info["rules"]] == ["file", "mcp-instructions"]
                    assert info["rules"][0]["sha256"] == entries["file"]["sha256"]
                    assert "ANDROID-OWNER-RULE" not in json.dumps(info)

                    # Freshness: editing the Hub-local remote rule file takes effect immediately.
                    remote_rules.write_text("ANDROID-OWNER-RULE-V2\n", encoding="utf-8")
                    read2 = await call_tool_json(sess, "rules.read", {"node": "fake-remote"})
                    entries2 = {e["source"]: e for e in read2["rules"]}
                    assert entries2["file"]["text"] == "ANDROID-OWNER-RULE-V2\n"
                    assert entries2["mcp-instructions"]["text"] == remote_instructions.strip()

                    # Hub's own rules stay isolated from the remote node.
                    hub_read = await call_tool_json(sess, "rules.read", {"node": "hub-mini"})
                    assert hub_read["ok"] is True
                    assert hub_read["rules"][0]["text"] == "HUB-RULE\n"

                # Pinned per-node endpoint for the virtual remoteNode exposes Hub-served rules.
                pinned_url = f"{hub.base}/{SECRET}/nodes/fake-remote/mcp"
                tok_pin, _ = _issue_scoped_token(
                    http, resource_url=pinned_url, grants={"fake-remote": "normal"}
                )
                async with _mcp_at_url(pinned_url, tok_pin["access_token"]) as pinned_sess:
                    pinned_tools = {t.name for t in (await pinned_sess.list_tools()).tools}
                    assert {"context", "rules.list", "rules.read"} <= pinned_tools
                    assert "ANDROID-OWNER-RULE-V2" not in (
                        pinned_sess._dg_init.instructions or ""
                    )
                    pinned_read = await call_tool_json(pinned_sess, "rules.read", {})
                    assert pinned_read["ok"] is True
                    pinned_texts = {e["source"]: e["text"] for e in pinned_read["rules"]}
                    assert pinned_texts["file"] == "ANDROID-OWNER-RULE-V2\n"
                    ctx = await call_tool_json(pinned_sess, "context", {"action": "status"})
                    assert ctx["ok"] is True and ctx["device"]["name"] == "Fake Phone"
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
