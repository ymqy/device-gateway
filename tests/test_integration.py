"""M0-4/5/8 integration: real server (random port, DG_HOME=tmp) + full OAuth + MCP client.

Covers SMOKE S1-1..S1-6 at L1: healthz, 401 challenge, metadata discovery, DCR,
authorize with Owner password (wrong + right), token, refresh, revoke, and
tools/list + tools/call through the mcp SDK client.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.parse
from types import SimpleNamespace

import httpx2 as httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

SECRET = "ittestsecret"
PASSWORD = "test-owner-pw"
DEVICE = "test-mac"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def running_gateway(home, *, env_extra=None, password=PASSWORD):
    home.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    (home / "config.jsonc").write_text(
        json.dumps(
            {
                "port": port,
                "publicBaseUrl": base,
                "pathSecret": SECRET,
                "deviceName": DEVICE,
            }
        ),
        encoding="utf-8",
    )
    auth = home / "auth.json"
    auth.write_text(json.dumps({"owner_password": password}), encoding="utf-8")
    auth.chmod(0o600)

    env = os.environ.copy()
    env["DG_HOME"] = str(home)
    env.pop("DG_CONFIG", None)
    env.pop("DG_AUTH", None)
    env.update(env_extra or {})

    log = (home / "server.log").open("wb")  # noqa: SIM115 - closed in finally
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "device_gateway", "serve"],
        env=env,
        stdout=log,
        stderr=log,
    )
    ns = SimpleNamespace(base=base, port=port, home=home, proc=proc, log_path=home / "server.log")
    try:
        _wait_ready(ns)
        yield ns
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        log.close()


def _wait_ready(ns, timeout=25.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        if ns.proc.poll() is not None:
            last = f"server exited early (code {ns.proc.returncode})"
            break
        try:
            r = httpx.get(f"{ns.base}/healthz", timeout=2)
            if r.status_code == 200:
                return
            last = f"status {r.status_code}"
        except Exception as exc:  # connection refused while booting
            last = repr(exc)
        time.sleep(0.25)
    tail = ns.log_path.read_text(errors="replace")[-2000:] if ns.log_path.exists() else ""
    raise RuntimeError(f"server not ready after {timeout}s: {last}\n--- server log ---\n{tail}")


# -- OAuth helpers (script-simulated Gemini) ------------------------------------


def _register(client) -> str:
    r = client.post(
        "/register",
        json={
            "redirect_uris": ["https://gemini.example/cb"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "client_name": "pytest-gemini",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["client_id"]
    assert "client_secret" not in body or body.get("client_secret") is None  # public client
    return body["client_id"]


def _authorize(client, client_id: str) -> tuple[str, str]:
    """GET /authorize -> 302 to approval page; returns (ticket, pkce_verifier)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    r = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://gemini.example/cb",
            "state": "state-42",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": "http://placeholder/mcp",
        },
        follow_redirects=False,
    )
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert f"/{SECRET}/approve?ticket=" in loc
    return urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["ticket"][0], verifier


def _approve(client, ticket: str, password: str) -> httpx.Response:
    return client.post(
        f"/{SECRET}/approve", data={"ticket": ticket, "password": password}, follow_redirects=False
    )


def _token(client, client_id: str, code: str, verifier: str) -> dict:
    r = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": "https://gemini.example/cb",
            "code_verifier": verifier,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _full_flow(client, password: str = PASSWORD) -> tuple[dict, str]:
    client_id = _register(client)
    ticket, verifier = _authorize(client, client_id)
    r = _approve(client, ticket, password)
    assert r.status_code == 302, r.text
    code = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["location"]).query)["code"][0]
    return _token(client, client_id, code, verifier), client_id


# -- tests ------------------------------------------------------------------------


def test_healthz_and_discovery(dg_home):
    with running_gateway(dg_home) as gw, httpx.Client(base_url=gw.base) as c:
        r = c.get("/healthz")
        assert r.status_code == 200
        assert r.json() == {"ok": True, "deviceName": DEVICE, "version": "0.1.0"}

        # unauthenticated MCP request -> 401 + WWW-Authenticate -> PRM
        prm_url = f"{gw.base}/.well-known/oauth-protected-resource/{SECRET}/mcp"
        r = c.post(
            f"/{SECRET}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert r.status_code == 401
        www = r.headers["www-authenticate"]
        assert www.startswith("Bearer ")
        assert f'resource_metadata="{prm_url}"' in www

        prm = c.get(prm_url).json()
        assert prm["resource"] == f"{gw.base}/{SECRET}/mcp"
        assert prm["authorization_servers"][0].rstrip("/") == gw.base

        asm = c.get(f"{gw.base}/.well-known/oauth-authorization-server").json()
        assert asm["registration_endpoint"] == f"{gw.base}/register"
        assert asm["authorization_endpoint"] == f"{gw.base}/authorize"
        assert asm["token_endpoint"] == f"{gw.base}/token"
        assert asm["revocation_endpoint"] == f"{gw.base}/revoke"
        assert "S256" in asm["code_challenge_methods_supported"]


def test_wrong_password_no_code_and_rate_limit(dg_home):
    with running_gateway(dg_home) as gw, httpx.Client(base_url=gw.base) as c:
        client_id = _register(c)
        ticket, _ = _authorize(c, client_id)

        page = c.get(f"/{SECRET}/approve", params={"ticket": ticket})
        assert page.status_code == 200
        assert "Owner password" in page.text

        for i in range(5):  # SMOKE S1-4: five wrong attempts are plain rejections
            r = _approve(c, ticket, "wrong")
            assert r.status_code == 401, f"attempt {i + 1}"
            assert "Incorrect Owner password" in r.text
        r = _approve(c, ticket, "wrong")  # 6th within the same minute -> rate limited
        assert r.status_code == 429
        assert "Too many failed attempts" in r.text

        # no code was ever issued: the ticket is still pending, but even the right
        # password is gated behind the limiter now
        r = _approve(c, ticket, PASSWORD)
        assert r.status_code == 429


async def _mcp_session(gw, token: str):
    """Enter an authenticated MCP session (context manager protocol via async with)."""
    client = httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30)
    streams_cm = streamable_http_client(f"{gw.base}/{SECRET}/mcp", http_client=client)
    read, write = await streams_cm.__aenter__()
    session = ClientSession(read, write)
    await session.__aenter__()
    return client, streams_cm, session


async def _close_mcp(client, streams_cm, session) -> None:
    await session.__aexit__(None, None, None)
    await streams_cm.__aexit__(None, None, None)
    await client.aclose()


@pytest.mark.asyncio
async def test_oauth_flow_then_mcp_tools(dg_home):
    """The headline integration: DCR -> authorize(+password) -> token -> tools/list/call."""
    with running_gateway(dg_home) as gw, httpx.Client(base_url=gw.base) as c:
        tok, client_id = _full_flow(c)
        access, refresh = tok["access_token"], tok["refresh_token"]
        assert tok["token_type"] == "Bearer"

        # MCP client with Bearer token: initialize + tools/list + tools/call
        client, streams_cm, session = await _mcp_session(gw, access)
        try:
            init = await session.initialize()
            assert init.server_info.name == DEVICE
            names = [t.name for t in (await session.list_tools()).tools]
            assert "device.info" in names

            result = await session.call_tool("device.info", {})
            assert not result.is_error
            payload = json.loads(result.content[0].text)
            assert payload["ok"] is True
            assert payload["deviceName"] == DEVICE
            assert payload["os"]["productVersion"]
            assert payload["uptimeSeconds"] > 0
            assert payload["disk"]["totalBytes"] > 0
            assert payload["mounts"] == []
        finally:
            await _close_mcp(client, streams_cm, session)

        # audit line written for the tools/call (M0-7 end-to-end)
        lines = [
            json.loads(line)
            for f in sorted((dg_home / "audit").glob("*.jsonl"))
            for line in f.read_text().splitlines()
        ]
        assert any(e["tool"] == "device.info" and e["ok"] is True for e in lines)

        # refresh (SMOKE S1-6): new pair, old access token still valid until expiry
        r = c.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id},
        )
        assert r.status_code == 200
        access2 = r.json()["access_token"]
        assert access2 != access

        # revoke the refreshed access token (SMOKE S1-5) -> MCP calls get 401
        r = c.post("/revoke", data={"token": access2, "client_id": client_id})
        assert r.status_code == 200
        r = c.post(
            f"/{SECRET}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {access2}",
            },
        )
        assert r.status_code == 401


@pytest.mark.asyncio
async def test_mcp_client_without_token_gets_401(dg_home):
    with running_gateway(dg_home) as gw:
        client = httpx.AsyncClient(timeout=15)
        streams_cm = streamable_http_client(f"{gw.base}/{SECRET}/mcp", http_client=client)
        session = None
        try:
            read, write = await streams_cm.__aenter__()
            session = ClientSession(read, write)
            await session.__aenter__()
            # The 401 challenge itself is asserted in test_healthz_and_discovery;
            # here we only need the SDK client to refuse the handshake without a token.
            with pytest.raises(Exception, match="error"):
                await session.initialize()
        finally:
            if session is not None:
                with contextlib.suppress(Exception):
                    await session.__aexit__(None, None, None)
            with contextlib.suppress(Exception):
                await streams_cm.__aexit__(None, None, None)
            await client.aclose()


@pytest.mark.asyncio
async def test_dg_auth_disable_skips_oauth(dg_home):
    """DG_AUTH=disable: the mcp SDK client connects with no token at all (debug switch)."""
    with running_gateway(dg_home, env_extra={"DG_AUTH": "disable"}) as gw:
        client, streams_cm, session = await _mcp_session(gw, token="unused")
        try:
            await session.initialize()
            names = [t.name for t in (await session.list_tools()).tools]
            assert "device.info" in names
        finally:
            await _close_mcp(client, streams_cm, session)
