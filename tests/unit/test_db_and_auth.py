"""SQLite GatewayDB schema migration/workflows + OAuth provider & RateLimiter."""

from __future__ import annotations

import sqlite3
import time

import pytest
from mcp.server.auth.provider import AccessToken, AuthorizationParams, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from device_gateway.auth.provider import (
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
