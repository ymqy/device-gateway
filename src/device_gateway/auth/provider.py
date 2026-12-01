"""OAuth authorization-server provider on GatewayDB, scrypt Owner auth, and keyed limiter."""

from __future__ import annotations

import functools
import hashlib
import hmac
import json
import secrets
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from ..core import paths
from ..core.db import GatewayDB
from ..core.markdown import atomic_write

TICKET_TTL = 600
CODE_TTL = 60
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
_SCRYPT_PARAMS = (16384, 8, 1, 32)


class ApproveError(Exception):
    """Ticket missing/expired/consumed when completing the approval page."""


class RateLimiter:
    """Sliding-window limiter keyed per caller: at most `max_failures` per `window_seconds`."""

    def __init__(
        self,
        max_failures: int = 5,
        window_seconds: float = 60.0,
        time_fn: Callable[[], float] = time.monotonic,
    ):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._time_fn = time_fn
        self._events: dict[str, deque[float]] = {}

    def _prune(self, key: str) -> deque[float] | None:
        bucket = self._events.get(key)
        if bucket is None:
            return None
        cutoff = self._time_fn() - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            del self._events[key]
            return None
        return bucket

    def allow(self, key: str = "default") -> bool:
        bucket = self._prune(key)
        return len(bucket) < self.max_failures if bucket is not None else True

    def failure(self, key: str = "default") -> None:
        bucket = self._prune(key)
        if bucket is None:
            bucket = self._events.setdefault(key, deque())
        bucket.append(self._time_fn())

    def reset(self, key: str | None = None) -> None:
        if key is None:
            self._events.clear()
        else:
            self._events.pop(key, None)


def hash_password(password: str) -> dict[str, Any]:
    n, r, p, dklen = _SCRYPT_PARAMS
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=n, r=r, p=p, dklen=dklen)
    return {"kdf": "scrypt", "n": n, "r": r, "p": p, "salt": salt, "hash": digest.hex()}


def write_auth_file(auth_path: Path, password: str) -> None:
    atomic_write(auth_path, json.dumps(hash_password(password), indent=2), mode=0o600)


def read_auth_file(auth_path: Path) -> dict[str, Any] | None:
    """Load `auth.json` when valid and formatted as an `scrypt` record."""
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("kdf") != "scrypt":
        return None
    return data


def verify_password(data: Any, password: str) -> bool:
    if not isinstance(data, dict) or data.get("kdf") != "scrypt":
        return False
    try:
        salt, expected = bytes.fromhex(str(data["salt"])), bytes.fromhex(str(data["hash"]))
    except (KeyError, ValueError):
        return False
    n, r, p, _ = _SCRYPT_PARAMS
    derived = hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=int(data.get("n", n)),
        r=int(data.get("r", r)),
        p=int(data.get("p", p)),
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def _token() -> str:
    return secrets.token_urlsafe(32)


class OAuthProvider:
    """Implements the mcp SDK's OAuthAuthorizationServerProvider protocol on GatewayDB."""

    def __init__(
        self,
        db: GatewayDB,
        *,
        public_base_url: str,
        path_secret: str,
        limiter: RateLimiter | None = None,
        auth_file: Callable[[], Path] | None = None,
    ):
        self._db = db
        self.public_base_url = public_base_url.rstrip("/")
        self._secret = path_secret
        self.limiter = limiter or RateLimiter(max_failures=5, window_seconds=60.0)
        self._auth_file = auth_file or paths.auth_file

    def auth_signature(self) -> str:
        """Return a stable fingerprint of the active auth record for cookie invalidation."""
        data = read_auth_file(self._auth_file())
        return str(data.get("hash", "")) if data else ""

    @staticmethod
    async def _bg(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))

    def check_password(self, password: str) -> bool:
        data = read_auth_file(self._auth_file())
        return verify_password(data, password) if data is not None else False

    async def _load_model(
        self, kind: str, key: str, cls: Any, *, check_expiry: bool = True
    ) -> Any:
        entry = await self._bg(self._db.get_oauth, kind, key)
        if not isinstance(entry, dict):
            return None
        rec = cls.model_validate(entry)
        exp = getattr(rec, "expires_at", None)
        if check_expiry and exp is not None and exp < time.time():
            return None
        return rec

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return await self._load_model(
            "client", client_id, OAuthClientInformationFull, check_expiry=False
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        await self._bg(
            self._db.put_oauth,
            "client",
            client_info.client_id,
            client_info.client_id,
            client_info.model_dump(mode="json"),
        )

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        ticket, now = _token(), time.time()
        await self._bg(
            self._db.put_oauth,
            "ticket",
            ticket,
            client.client_id,
            {"client_id": client.client_id, "params": params.model_dump(mode="json")},
            now=now,
            expires_at=now + TICKET_TTL,
        )
        return f"{self.public_base_url}/{self._secret}/approve?ticket={ticket}"

    async def approve(self, ticket: str) -> str:
        now = time.time()
        entry, expired = await self._bg(self._db.pop_oauth, "ticket", ticket, now=now)
        if expired:
            raise ApproveError("Authorization request expired — start the connection again.")
        if not isinstance(entry, dict) or "params" not in entry:
            raise ApproveError("Authorization request is invalid or was already used.")
        params = AuthorizationParams.model_validate(entry["params"])
        client_id = str(entry.get("client_id", ""))
        code, exp = _token(), now + CODE_TTL
        record = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=exp,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        await self._bg(
            self._db.put_oauth,
            "code",
            code,
            client_id,
            record.model_dump(mode="json"),
            now=now,
            expires_at=exp,
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        return await self._load_model(
            "code", authorization_code, AuthorizationCode, check_expiry=False
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        return await self._issue_pair(
            client_id=client.client_id,
            scopes=authorization_code.scopes,
            resource=authorization_code.resource,
            consume=("code", authorization_code.code),
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        return await self._load_model("refresh", refresh_token, RefreshToken)

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        return await self._issue_pair(
            client_id=client.client_id,
            scopes=scopes or refresh_token.scopes,
            resource=refresh_token.resource,
            consume=("refresh", refresh_token.token),
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        return await self._load_model("access", token, AccessToken)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        kind = "access" if isinstance(token, AccessToken) else "refresh"
        await self._bg(self._db.revoke_oauth_pair, kind, token.token)

    async def revoke_client_token(self, client_id: str, token: str) -> bool:
        return await self._bg(self._db.revoke_client_token, client_id, token)

    async def _issue_pair(
        self,
        *,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        consume: tuple[str, str] | None = None,
    ) -> OAuthToken:
        access, refresh = _token(), _token()
        now = int(time.time())
        a_exp, r_exp = now + ACCESS_TTL, now + REFRESH_TTL
        access_rec = AccessToken(
            token=access, client_id=client_id, scopes=scopes, expires_at=a_exp, resource=resource
        )
        refresh_rec = RefreshToken(
            token=refresh, client_id=client_id, scopes=scopes, expires_at=r_exp, resource=resource
        )
        await self._bg(
            self._db.issue_oauth_pair,
            access_token=access,
            refresh_token=refresh,
            client_id=client_id,
            access_payload=access_rec.model_dump(mode="json"),
            refresh_payload=refresh_rec.model_dump(mode="json"),
            access_expires_at=float(a_exp),
            refresh_expires_at=float(r_exp),
            now=float(now),
            consume=consume,
        )
        return OAuthToken(
            access_token=access,
            expires_in=ACCESS_TTL,
            refresh_token=refresh,
            scope=" ".join(scopes) if scopes else None,
        )
