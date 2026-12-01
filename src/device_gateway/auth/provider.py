"""OAuth authorization-server provider backed by a JSON file, plus the Owner
password check and the authorize-page failure rate limiter.

Flow (mcp SDK drives the HTTP endpoints via create_auth_routes):
  POST /register   -> DCR, stored verbatim (RFC 7591)
  GET  /authorize  -> SDK validates params, provider.authorize() mints a one-shot
                      ticket and returns the Owner approval page URL
  GET/POST /<secret>/approve -> password check (rate limited); on success the
                      ticket is exchanged for an authorization code and the
                      browser is redirected to redirect_uri?code=...&state=...
  POST /token      -> authorization_code (PKCE) or refresh_token grant (rotation)
  POST /revoke     -> revokes the token pair (RFC 7009)
"""

from __future__ import annotations

import hmac
import json
import secrets
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .. import paths
from .store import JsonStore

# Lifetimes (seconds). Codes are single-use and short-lived; access tokens are
# short, refresh tokens long. TODO(M-later): make TTLs configurable if needed.
TICKET_TTL = 600
CODE_TTL = 60
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600


class ApproveError(Exception):
    """Ticket missing/expired/consumed when completing the approval page."""


class RateLimiter:
    """Sliding-window limiter: at most `max_failures` events per `window_seconds`."""

    def __init__(
        self,
        max_failures: int = 5,
        window_seconds: float = 60.0,
        time_fn: Callable[[], float] = time.monotonic,
    ):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._time_fn = time_fn
        self._events: deque[float] = deque()

    def _prune(self) -> None:
        cutoff = self._time_fn() - self.window_seconds
        while self._events and self._events[0] <= cutoff:
            self._events.popleft()

    def allow(self) -> bool:
        """True while the window has room; checked BEFORE the action is attempted."""
        self._prune()
        return len(self._events) < self.max_failures

    def failure(self) -> None:
        self._events.append(self._time_fn())

    def reset(self) -> None:
        self._events.clear()


def _now() -> float:
    return time.time()


def _token() -> str:
    return secrets.token_urlsafe(32)


class JsonOAuthProvider:
    """Implements the mcp SDK's OAuthAuthorizationServerProvider protocol."""

    def __init__(
        self,
        store: JsonStore,
        *,
        public_base_url: str,
        path_secret: str,
        limiter: RateLimiter | None = None,
        auth_file: Callable[[], Any] | None = None,
    ):
        self._store = store
        self._base = public_base_url.rstrip("/")
        self._secret = path_secret
        self.limiter = limiter or RateLimiter(max_failures=5, window_seconds=60.0)
        self._auth_file = auth_file or paths.auth_file

    # -- Owner password -----------------------------------------------------

    def check_password(self, password: str) -> bool:
        try:
            data = json.loads(self._auth_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        expected = data.get("owner_password") if isinstance(data, dict) else None
        if not isinstance(expected, str) or not expected:
            return False
        return hmac.compare_digest(password.encode("utf-8"), expected.encode("utf-8"))

    # -- housekeeping ---------------------------------------------------------

    @staticmethod
    def _purge(data: dict[str, Any]) -> None:
        now = _now()
        for section in ("tickets", "codes", "access", "refresh"):
            for key, entry in list(data[section].items()):
                if isinstance(entry, dict) and entry.get("expires_at", now + 1) < now:
                    del data[section][key]

    # -- client registration (DCR) ---------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        entry = self._store.data()["clients"].get(client_id)
        if not isinstance(entry, dict):
            return None
        return OAuthClientInformationFull.model_validate(entry)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        def mutate(data: dict[str, Any]) -> None:
            self._purge(data)
            data["clients"][client_info.client_id] = client_info.model_dump(mode="json")

        self._store.mutate(mutate)

    # -- authorization ---------------------------------------------------------

    async def authorize(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
    ) -> str:
        """Mint a one-shot ticket and point the browser at the Owner approval page."""
        ticket = _token()

        def mutate(data: dict[str, Any]) -> None:
            self._purge(data)
            data["tickets"][ticket] = {
                "client_id": client.client_id,
                "params": params.model_dump(mode="json"),
                "expires_at": _now() + TICKET_TTL,
            }

        self._store.mutate(mutate)
        return f"{self._base}/{self._secret}/approve?ticket={ticket}"

    async def approve(self, ticket: str) -> str:
        """Complete authorization after the Owner password check; returns the redirect URL."""

        def mutate(data: dict[str, Any]) -> str:
            self._purge(data)
            entry = data["tickets"].pop(ticket, None)
            if not isinstance(entry, dict):
                raise ApproveError("Authorization request is invalid or was already used.")
            if entry.get("expires_at", 0) < _now():
                raise ApproveError("Authorization request expired — start the connection again.")
            params = AuthorizationParams.model_validate(entry["params"])
            code = _token()
            record = AuthorizationCode(
                code=code,
                scopes=params.scopes or [],
                expires_at=_now() + CODE_TTL,
                client_id=entry["client_id"],
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource,
            )
            data["codes"][code] = record.model_dump(mode="json")
            return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

        return self._store.mutate(mutate)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        entry = self._store.data()["codes"].get(authorization_code)
        if not isinstance(entry, dict):
            return None
        return AuthorizationCode.model_validate(entry)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """Codes are single-use: consume it and mint an access+refresh pair."""
        return self._issue_pair(
            client_id=client.client_id,
            scopes=authorization_code.scopes,
            resource=authorization_code.resource,
            consume_code=authorization_code.code,
        )

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> RefreshToken | None:
        entry = self._store.data()["refresh"].get(refresh_token)
        if not isinstance(entry, dict):
            return None
        record = RefreshToken.model_validate(entry)
        if record.expires_at is not None and record.expires_at < _now():
            return None
        return record

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        """Rotate: the old refresh token is consumed, a fresh pair is issued."""
        return self._issue_pair(
            client_id=client.client_id,
            scopes=scopes or refresh_token.scopes,
            resource=refresh_token.resource,
            consume_refresh=refresh_token.token,
        )

    # -- token verification / revocation ----------------------------------------

    async def load_access_token(self, token: str) -> AccessToken | None:
        entry = self._store.data()["access"].get(token)
        if not isinstance(entry, dict):
            return None
        record = AccessToken.model_validate(entry)
        if record.expires_at is not None and record.expires_at < _now():
            return None
        return record

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Revoke the whole token pair regardless of which half was presented (RFC 7009)."""

        def mutate(data: dict[str, Any]) -> None:
            self._purge(data)
            if isinstance(token, AccessToken):
                pair = data["access"].pop(token.token, None)
                refresh_key = (pair or {}).get("refresh_token")
                if isinstance(refresh_key, str):
                    data["refresh"].pop(refresh_key, None)
            else:
                pair = data["refresh"].pop(token.token, None)
                access_key = (pair or {}).get("access_token")
                if isinstance(access_key, str):
                    data["access"].pop(access_key, None)

        self._store.mutate(mutate)

    # -- internals ---------------------------------------------------------------

    def _issue_pair(
        self,
        *,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        consume_code: str | None = None,
        consume_refresh: str | None = None,
    ) -> OAuthToken:
        access, refresh = _token(), _token()

        def mutate(data: dict[str, Any]) -> OAuthToken:
            self._purge(data)
            if consume_code:
                data["codes"].pop(consume_code, None)
            if consume_refresh:
                data["refresh"].pop(consume_refresh, None)
            now = int(_now())
            data["access"][access] = {
                "token": access,
                "client_id": client_id,
                "scopes": scopes,
                "expires_at": now + ACCESS_TTL,
                "resource": resource,
                "refresh_token": refresh,
            }
            data["refresh"][refresh] = {
                "token": refresh,
                "client_id": client_id,
                "scopes": scopes,
                "expires_at": now + REFRESH_TTL,
                "resource": resource,
                "access_token": access,
            }
            return OAuthToken(
                access_token=access,
                expires_in=ACCESS_TTL,
                refresh_token=refresh,
                scope=" ".join(scopes) if scopes else None,
            )

        return self._store.mutate(mutate)
