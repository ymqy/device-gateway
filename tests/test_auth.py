"""M0-5/M0-6: OAuth provider (tickets, codes, token rotation, revocation) + rate limiter."""

from __future__ import annotations

import json
import time

import pytest
from mcp.server.auth.provider import AccessToken, AuthorizationParams, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from device_gateway.auth.provider import ApproveError, JsonOAuthProvider, RateLimiter
from device_gateway.auth.store import JsonStore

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
    f.write_text(json.dumps({"owner_password": "hunter2"}), encoding="utf-8")
    return f


@pytest.fixture
def provider(tmp_path, owner_file) -> JsonOAuthProvider:
    return JsonOAuthProvider(
        JsonStore(tmp_path / "oauth.json"),
        public_base_url="https://mac.example.test",
        path_secret="sekret",
        auth_file=lambda: owner_file,
    )


def _client() -> OAuthClientInformationFull:
    return OAuthClientInformationFull.model_validate(CLIENT)


def _params() -> AuthorizationParams:
    return AuthorizationParams(
        state="st1",
        scopes=None,
        code_challenge="challenge-abc",
        redirect_uri=AnyUrl("https://gemini.example/cb"),
        redirect_uri_provided_explicitly=True,
    )


# -- rate limiter (M0-6: 5 failures / minute) ----------------------------------


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_rate_limiter_blocks_sixth_failure_in_window():
    clock = FakeClock()
    rl = RateLimiter(max_failures=5, window_seconds=60.0, time_fn=clock)
    for _ in range(5):
        assert rl.allow()
        rl.failure()
    assert not rl.allow()  # 6th attempt within the window
    clock.t += 61.0
    assert rl.allow()


def test_rate_limiter_success_does_not_count():
    rl = RateLimiter(max_failures=5, window_seconds=60.0, time_fn=FakeClock())
    for _ in range(10):
        assert rl.allow()


def test_rate_limiter_reset():
    rl = RateLimiter(max_failures=5, window_seconds=60.0, time_fn=FakeClock())
    for _ in range(5):
        rl.failure()
    assert not rl.allow()
    rl.reset()
    assert rl.allow()


# -- owner password --------------------------------------------------------------


def test_check_password(provider, owner_file):
    assert provider.check_password("hunter2")
    assert not provider.check_password("wrong")
    owner_file.unlink()
    assert not provider.check_password("hunter2")  # missing auth.json -> deny


# -- provider flow -----------------------------------------------------------------


async def test_client_registration_roundtrip(provider):
    assert await provider.get_client("client-1") is None
    await provider.register_client(_client())
    got = await provider.get_client("client-1")
    assert got is not None
    assert str(got.redirect_uris[0]) == "https://gemini.example/cb"


async def test_full_code_flow_and_revocation(provider):
    await provider.register_client(_client())

    url = await provider.authorize(_client(), _params())
    assert url.startswith("https://mac.example.test/sekret/approve?ticket=")
    ticket = url.split("ticket=")[1]

    redirect = await provider.approve(ticket)
    assert redirect.startswith("https://gemini.example/cb?code=")
    assert "state=st1" in redirect
    code = redirect.split("code=")[1].split("&")[0]

    # ticket is one-shot
    with pytest.raises(ApproveError):
        await provider.approve(ticket)

    ac = await provider.load_authorization_code(_client(), code)
    assert ac is not None and ac.code_challenge == "challenge-abc" and ac.client_id == "client-1"

    tok = await provider.exchange_authorization_code(_client(), ac)
    assert isinstance(tok, OAuthToken) and tok.access_token and tok.refresh_token
    assert tok.expires_in == 3600

    # code consumed
    assert await provider.load_authorization_code(_client(), code) is None

    at = await provider.load_access_token(tok.access_token)
    assert isinstance(at, AccessToken) and at.client_id == "client-1"

    # refresh rotates both halves
    rt = await provider.load_refresh_token(_client(), tok.refresh_token)
    assert isinstance(rt, RefreshToken)
    tok2 = await provider.exchange_refresh_token(_client(), rt, [])
    assert tok2.access_token != tok.access_token
    assert await provider.load_refresh_token(_client(), tok.refresh_token) is None

    # revoking the access token kills its refresh half too
    at2 = await provider.load_access_token(tok2.access_token)
    await provider.revoke_token(at2)
    assert await provider.load_access_token(tok2.access_token) is None
    assert await provider.load_refresh_token(_client(), tok2.refresh_token) is None


async def test_expired_access_token_rejected(provider, monkeypatch):
    await provider.register_client(_client())
    url = await provider.authorize(_client(), _params())
    redirect = await provider.approve(url.split("ticket=")[1])
    code = redirect.split("code=")[1].split("&")[0]
    ac = await provider.load_authorization_code(_client(), code)
    tok = await provider.exchange_authorization_code(_client(), ac)

    store_data = provider._store.data()
    entry = dict(store_data["access"][tok.access_token])
    entry["expires_at"] = int(time.time()) - 1

    def mutate(data):
        data["access"][tok.access_token] = entry

    provider._store.mutate(mutate)
    assert await provider.load_access_token(tok.access_token) is None


async def test_unknown_tokens(provider):
    assert await provider.load_access_token("nope") is None
    assert await provider.load_refresh_token(_client(), "nope") is None
    assert await provider.load_authorization_code(_client(), "nope") is None


async def test_store_persists_across_instances(tmp_path, owner_file):
    store = JsonStore(tmp_path / "oauth.json")
    p1 = JsonOAuthProvider(
        store,
        public_base_url="https://x.test",
        path_secret="s",
        auth_file=lambda: owner_file,
    )
    await p1.register_client(_client())
    p2 = JsonOAuthProvider(
        JsonStore(tmp_path / "oauth.json"),
        public_base_url="https://x.test",
        path_secret="s",
        auth_file=lambda: owner_file,
    )
    assert await p2.get_client("client-1") is not None


async def test_store_file_is_0600(tmp_path, owner_file):
    store = JsonStore(tmp_path / "oauth.json")
    p = JsonOAuthProvider(
        store,
        public_base_url="https://x.test",
        path_secret="s",
        auth_file=lambda: owner_file,
    )
    await p.register_client(_client())
    assert (tmp_path / "oauth.json").stat().st_mode & 0o777 == 0o600
