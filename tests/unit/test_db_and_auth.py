"""SQLite GatewayDB schema migration/workflows + OAuth provider & RateLimiter."""

from __future__ import annotations

import sqlite3
import time

import pytest
from mcp.server.auth.provider import AccessToken, AuthorizationParams, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from device_gateway.auth import (
    ApproveError,
    OAuthProvider,
    RateLimiter,
    write_auth_file,
)
from device_gateway.core.db import DCR_ORPHAN_TTL_SECONDS, GatewayDB

CLIENT = {
    "client_id": "client-1",
    "redirect_uris": ["https://gemini.example/cb"],
    "token_endpoint_auth_method": "none",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
}


@pytest.fixture
def owner_file(tmp_path):
    f = tmp_path / "auth.json"
    write_auth_file(f, "hunter2")
    return f


@pytest.fixture
def db(tmp_path) -> GatewayDB:
    store = GatewayDB(tmp_path / "gateway.db")
    yield store
    store.close()


@pytest.fixture
def provider(db, owner_file) -> OAuthProvider:
    return OAuthProvider(
        db,
        public_base_url="https://mac.example.test",
        path_secret="sekret",
        auth_file=lambda: owner_file,
    )


def _client(cid: str = "client-1") -> OAuthClientInformationFull:
    data = dict(CLIENT)
    data["client_id"] = cid
    return OAuthClientInformationFull.model_validate(data)


def _params() -> AuthorizationParams:
    return AuthorizationParams(
        state="st1",
        scopes=None,
        code_challenge="challenge-abc",
        redirect_uri=AnyUrl("https://gemini.example/cb"),
        redirect_uri_provided_explicitly=True,
    )


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_rate_limiter_blocks_and_recovers():
    clock = FakeClock()
    rl = RateLimiter(max_failures=5, window_seconds=60.0, time_fn=clock)
    for _ in range(5):
        assert rl.allow("1.1.1.1")
        rl.failure("1.1.1.1")
    assert not rl.allow("1.1.1.1")
    assert rl.allow("2.2.2.2")
    clock.t += 61.0
    assert rl.allow("1.1.1.1")
    rl.failure("1.1.1.1")
    rl.reset("1.1.1.1")
    assert rl.allow("1.1.1.1")


def test_check_password_scrypt(provider, owner_file):
    assert provider.check_password("hunter2")
    assert not provider.check_password("wrong")
    owner_file.unlink()
    assert not provider.check_password("hunter2")


async def test_client_registration_and_oauth_flow(provider, db):
    assert await provider.get_client("client-1") is None
    await provider.register_client(_client())
    got = await provider.get_client("client-1")
    assert got is not None and str(got.redirect_uris[0]) == "https://gemini.example/cb"

    url = await provider.authorize(_client(), _params())
    ticket = url.split("ticket=")[1]
    redirect = await provider.approve(ticket)
    code = redirect.split("code=")[1].split("&")[0]
    with pytest.raises(ApproveError):
        await provider.approve(ticket)

    ac = await provider.load_authorization_code(_client(), code)
    assert ac is not None and ac.code_challenge == "challenge-abc"
    tok = await provider.exchange_authorization_code(_client(), ac)
    assert isinstance(tok, OAuthToken) and tok.expires_in == 3600
    assert await provider.load_authorization_code(_client(), code) is None

    at = await provider.load_access_token(tok.access_token)
    assert isinstance(at, AccessToken) and at.client_id == "client-1"

    rt = await provider.load_refresh_token(_client(), tok.refresh_token)
    assert isinstance(rt, RefreshToken)
    tok2 = await provider.exchange_refresh_token(_client(), rt, [])
    assert tok2.access_token != tok.access_token
    assert await provider.load_refresh_token(_client(), tok.refresh_token) is None

    at2 = await provider.load_access_token(tok2.access_token)
    await provider.revoke_token(at2)
    assert await provider.load_access_token(tok2.access_token) is None
    assert await provider.load_refresh_token(_client(), tok2.refresh_token) is None


async def test_expired_access_token_and_pair_revocation(provider, db):
    await provider.register_client(_client())
    url = await provider.authorize(_client(), _params())
    redirect = await provider.approve(url.split("ticket=")[1])
    code = redirect.split("code=")[1].split("&")[0]
    tok = await provider.exchange_authorization_code(
        _client(), await provider.load_authorization_code(_client(), code)
    )

    entry = db.get_oauth("access", tok.access_token)
    assert entry is not None
    entry["expires_at"] = int(time.time()) - 1
    db.put_oauth(
        "access", tok.access_token, "client-1", entry, expires_at=float(entry["expires_at"])
    )
    assert await provider.load_access_token(tok.access_token) is None
    assert await provider.revoke_client_token("client-1", tok.access_token) is True
    assert await provider.load_refresh_token(_client(), tok.refresh_token) is None


async def test_unknown_tokens_and_persistence_and_gc(tmp_path, owner_file):
    db_path = tmp_path / "gateway.db"
    db1 = GatewayDB(db_path)
    p1 = OAuthProvider(
        db1, public_base_url="https://x.test", path_secret="s", auth_file=lambda: owner_file
    )
    assert await p1.load_access_token("nope") is None
    assert await p1.load_refresh_token(_client(), "nope") is None
    assert await p1.load_authorization_code(_client(), "nope") is None
    await p1.register_client(_client("stale-orphan"))
    await p1.register_client(_client("active-client"))
    url = await p1.authorize(_client("active-client"), _params())
    redirect = await p1.approve(url.split("ticket=")[1])
    code = redirect.split("code=")[1].split("&")[0]
    await p1.exchange_authorization_code(
        _client("active-client"),
        await p1.load_authorization_code(_client("active-client"), code),
    )
    db1.close()

    db2 = GatewayDB(db_path)
    try:
        assert db_path.stat().st_mode & 0o777 == 0o600
        db2.purge_oauth(time.time() + DCR_ORPHAN_TTL_SECONDS + 10)
        p2 = OAuthProvider(
            db2, public_base_url="https://x.test", path_secret="s", auth_file=lambda: owner_file
        )
        assert await p2.get_client("stale-orphan") is None
        assert await p2.get_client("active-client") is not None
    finally:
        db2.close()


def test_migrates_legacy_jobs_schema_preserving_oauth(tmp_path):
    """Upgrading a pre-v1.1 gateway.db adds new job columns & workflow tables cleanly."""
    db_path = tmp_path / "gateway.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE oauth_records (
          kind TEXT NOT NULL, key TEXT NOT NULL, client_id TEXT NOT NULL,
          pair_token TEXT, payload TEXT NOT NULL, created_at REAL NOT NULL,
          expires_at REAL, PRIMARY KEY (kind, key)
        );
        INSERT INTO oauth_records VALUES
          ('client', 'c1', 'c1', NULL, '{"client_id":"c1"}', 1.0, NULL);
        CREATE TABLE jobs (
          id TEXT PRIMARY KEY, agent TEXT NOT NULL, skill TEXT, prompt TEXT NOT NULL,
          cwd TEXT, state TEXT NOT NULL, pid INTEGER, exit_code INTEGER, error TEXT,
          log_path TEXT NOT NULL, created_at REAL NOT NULL, started_at REAL, finished_at REAL
        );
        INSERT INTO jobs VALUES
          ('old1', 'codex', NULL, 'hi', NULL, 'done', NULL, 0, NULL, '/tmp/o.log', 1.0, 2.0, 3.0);
        """
    )
    conn.close()

    db = GatewayDB(db_path)
    try:
        assert db.get_oauth("client", "c1") == {"client_id": "c1"}
        old = db.get_job("old1")
        assert old is not None and old["mode"] == "workspace_write" and old["session_id"] is None
        db.put_workflow_step("wf1", "0:agent", "agent", "completed", output_json='"ok"')
        assert db.get_workflow_step("wf1", "0:agent")["status"] == "completed"
    finally:
        db.close()


async def test_update_oauth_client_node_grants_and_console_action(provider, db):
    from types import SimpleNamespace

    from device_gateway.auth import parse_token_node_grants
    from device_gateway.console.renderer import _render_security_section
    from device_gateway.console.routes import handle_console_action

    await provider.register_client(_client("cid-edit"))
    url = await provider.authorize(_client("cid-edit"), _params())
    redirect = await provider.approve(url.split("ticket=")[1])
    code = redirect.split("code=")[1].split("&")[0]
    tok = await provider.exchange_authorization_code(
        _client("cid-edit"), await provider.load_authorization_code(_client("cid-edit"), code)
    )

    # Seed non-node scope + initial node grants
    for kind, key in (("access", tok.access_token), ("refresh", tok.refresh_token)):
        rec = db.get_oauth(kind, key)
        assert rec is not None
        rec["scopes"] = ["mcp:tools", "dg_node:macmini:normal", "dg_node:macbook:normal"]
        db.put_oauth(kind, key, "cid-edit", rec, expires_at=time.time() + 3600)

    # Add oneplus-16 and downgrade macbook to read_only
    updated = db.update_oauth_client_node_grants(
        "cid-edit",
        {"macmini": "normal", "macbook": "read_only", "oneplus-16": "normal"},
    )
    assert updated == 2

    at = await provider.load_access_token(tok.access_token)
    assert at is not None
    assert "mcp:tools" in at.scopes
    assert parse_token_node_grants(at.scopes) == {
        "macmini": "normal",
        "macbook": "read_only",
        "oneplus-16": "normal",
    }

    # Refresh token carries updated grants to new access token
    rt = await provider.load_refresh_token(_client("cid-edit"), tok.refresh_token)
    assert rt is not None
    tok2 = await provider.exchange_refresh_token(_client("cid-edit"), rt, [])
    at2 = await provider.load_access_token(tok2.access_token)
    assert at2 is not None
    assert parse_token_node_grants(at2.scopes) == {
        "macmini": "normal",
        "macbook": "read_only",
        "oneplus-16": "normal",
    }

    # Clearing all grants uses __none__ sentinel (never reverts to unscoped)
    assert db.update_oauth_client_node_grants("cid-edit", {}) == 3
    grants_list = db.list_oauth_grants()
    entry = next(g for g in grants_list if g["client_id"] == "cid-edit")
    assert entry["scoped_to_nodes"] is True
    assert entry["node_grants"] == []
    at2_cleared = await provider.load_access_token(tok2.access_token)
    assert at2_cleared is not None
    parsed_cleared = parse_token_node_grants(at2_cleared.scopes)
    assert parsed_cleared is not None and "macmini" not in parsed_cleared

    # Console POST action updates grants, notifies tools changed, and records audit
    notified = []
    audited = []

    async def _notify():
        notified.append(True)

    fake_registry = SimpleNamespace(
        fleet_snapshot=lambda: [{"name": "macbook"}, {"name": "oneplus-16"}]
    )
    ok_msg, err_msg = await handle_console_action(
        action="update_oauth_client_grants",
        form={
            "client_id": "cid-edit",
            "client_name": "ChatGPT",
            "grant_node_macmini": "normal",
            "grant_node_macbook": "none",
            "grant_node_oneplus-16": "read_only",
            "grant_node_unknown": "normal",
        },
        db=db,
        job_manager=SimpleNamespace(),  # type: ignore[arg-type]
        workflow_manager=SimpleNamespace(),  # type: ignore[arg-type]
        record_audit_fn=audited.append,
        node_registry=fake_registry,  # type: ignore[arg-type]
        hub_self_name="macmini",
        lang="zh",
        notify_tools_changed=_notify,
    )
    assert not err_msg and "oneplus-16(只读)" in ok_msg
    assert notified == [True]
    assert audited and audited[0]["tool"] == "console.oauth_client_grants_update"
    assert audited[0]["args"]["grants"] == {"macmini": "normal", "oneplus-16": "read_only"}

    # Security view renders the inline grants editor with all fleet devices
    html = _render_security_section(
        {
            "oauth_grants": db.list_oauth_grants(),
            "fleet_nodes": [{"name": "macbook"}, {"name": "oneplus-16"}],
            "hub_self_name": "macmini",
            "path_rules": [],
        },
        day="2026-12-29",
        lang="zh",
    )
    assert "update_oauth_client_grants" in html
    assert "grant_node_oneplus-16" in html
    assert "编辑权限" in html
