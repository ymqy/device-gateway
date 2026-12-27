"""Unified OAuth 2.1 DCR provider, scrypt Owner auth, pairing codes, CSRF/limiter, & /approve."""

from __future__ import annotations

import functools
import hashlib
import hmac
import ipaddress
import json
import secrets
import time
from collections import deque
from collections.abc import Callable, Sequence
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import anyio
from mcp.server import MCPServer
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .core import config as paths
from .core.db import GatewayDB
from .core.utils import atomic_write

TICKET_TTL = 600
CODE_TTL = 60
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
COOKIE_NAME = "dg_audit_sess"
LANG_COOKIE = "dg_lang"
COOKIE_TTL = 12 * 3600
NODE_SCOPE_PREFIX = "dg_node:"
_NODE_GRANT_MODES = frozenset({"normal", "read_only"})
_SCRYPT_PARAMS = (16384, 8, 1, 32)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
_CF_HEADERS = ("cf-connecting-ip", "cf-ray", "cf-visitor")
_PROXY_HEADERS = (
    "cf-connecting-ip",
    "x-forwarded-for",
    "forwarded",
    "x-real-ip",
    "cf-ray",
    "cf-visitor",
)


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
    if not isinstance(data, dict) or data.get("kdf") != "scrypt" or not password:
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


def encode_node_scope(node_name: str, mode: str) -> str:
    clean_mode = mode.strip().lower()
    if clean_mode not in _NODE_GRANT_MODES:
        raise ValueError(f"invalid node grant mode {mode!r}")
    return f"{NODE_SCOPE_PREFIX}{node_name.strip()}:{clean_mode}"


def parse_token_node_grants(scopes: Sequence[str] | None) -> dict[str, str] | None:
    """Parse `dg_node:<name>:<normal|read_only>` scopes; None if token has no `dg_node:` marker."""
    if not scopes:
        return None
    grants: dict[str, str] = {}
    saw_marker = False
    for raw in scopes:
        if not isinstance(raw, str) or not raw.startswith(NODE_SCOPE_PREFIX):
            continue
        saw_marker = True
        rest = raw[len(NODE_SCOPE_PREFIX) :]
        if ":" not in rest:
            continue
        node, mode = rest.rsplit(":", 1)
        if node and mode in _NODE_GRANT_MODES:
            grants[node] = mode
    return grants if saw_marker else None


def clamp_refresh_scopes(refresh_scopes: list[str], requested_scopes: list[str]) -> list[str]:
    """Ensure token refresh never widens or strips Owner-approved `dg_node:` grants."""
    orig_grants = parse_token_node_grants(refresh_scopes)
    base_non_node = [
        s
        for s in (requested_scopes or refresh_scopes)
        if not s.startswith(NODE_SCOPE_PREFIX)
    ]
    if orig_grants is None:
        return base_non_node
    req_grants = parse_token_node_grants(requested_scopes)
    if req_grants is None:
        clamped = [encode_node_scope(n, m) for n, m in orig_grants.items()]
        return [*base_non_node, *clamped]
    narrowed: list[str] = []
    for node, orig_mode in orig_grants.items():
        if node not in req_grants:
            continue
        req_mode = req_grants[node]
        eff_mode = "read_only" if "read_only" in (orig_mode, req_mode) else "normal"
        narrowed.append(encode_node_scope(node, eff_mode))
    if not narrowed and orig_grants:
        return [*base_non_node, f"{NODE_SCOPE_PREFIX}__none__:read_only"]
    return [*base_non_node, *narrowed]


def extract_pinned_node_from_resource(resource: Any, secret: str) -> str | None:
    """If `resource` URL points to `/<secret>/nodes/<node>/mcp`, return `<node>`."""
    if not resource:
        return None
    try:
        path = urlparse(str(resource)).path.rstrip("/")
    except ValueError:
        return None
    prefix = f"/{secret}/nodes/"
    if not path.startswith(prefix) or not path.endswith("/mcp"):
        return None
    middle = path[len(prefix) : -len("/mcp")].strip("/")
    return middle if (middle and "/" not in middle) else None


class OAuthProvider:
    """Implements the mcp SDK's OAuthAuthorizationServerProvider protocol on GatewayDB."""

    def __init__(
        self,
        db: GatewayDB,
        *,
        public_base_url: str,
        path_secret: str,
        console_url: str = "",
        limiter: RateLimiter | None = None,
        auth_file: Callable[[], Path] | None = None,
    ):
        self._db = db
        self.public_base_url = public_base_url.rstrip("/")
        self.console_url = console_url.rstrip("/")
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
        if not password:
            return False
        data = read_auth_file(self._auth_file())
        if data is not None and verify_password(data, password):
            return True
        return self._db.consume_pairing_code(password)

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
        if self.console_url:
            return f"{self.console_url}/approve?ticket={ticket}"
        return f"{self.public_base_url}/{self._secret}/approve?ticket={ticket}"

    async def peek_ticket(self, ticket: str) -> dict[str, Any] | None:
        if not ticket:
            return None
        entry = await self._bg(self._db.get_oauth, "ticket", ticket)
        return entry if isinstance(entry, dict) else None

    async def resolve_client_name(self, client_id: str) -> str:
        if not client_id:
            return ""
        return str(await self._bg(self._db.resolve_oauth_client_name, client_id))

    async def set_client_label(self, client_id: str, label: str) -> str:
        if not client_id:
            return ""
        return str(await self._bg(self._db.set_oauth_client_label, client_id, label))

    async def approve(self, ticket: str, *, extra_scopes: list[str] | None = None) -> str:
        now = time.time()
        entry, expired = await self._bg(self._db.pop_oauth, "ticket", ticket, now=now)
        if expired:
            raise ApproveError("Authorization request expired — start the connection again.")
        if not isinstance(entry, dict) or "params" not in entry:
            raise ApproveError("Authorization request is invalid or was already used.")
        params = AuthorizationParams.model_validate(entry["params"])
        client_id = str(entry.get("client_id", ""))
        clean_base_scopes = [
            s for s in (params.scopes or []) if not s.startswith(NODE_SCOPE_PREFIX)
        ]
        final_scopes = [*clean_base_scopes, *(extra_scopes or [])]
        code, exp = _token(), now + CODE_TTL
        record = AuthorizationCode(
            code=code,
            scopes=final_scopes,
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
        effective_scopes = clamp_refresh_scopes(refresh_token.scopes, scopes)
        return await self._issue_pair(
            client_id=client.client_id,
            scopes=effective_scopes,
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


# --- HTTP Auth Helpers & OAuth Browser Approval Route ------------------------------


def is_tailnet_or_loopback_ip(raw: str) -> bool:
    clean = raw.strip().lower()
    if clean in _LOOPBACK_HOSTS:
        return True
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    if "%" in clean:
        clean = clean.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return ip in _TAILNET_V4
    return ip in _TAILNET_V6


def is_control_plane_request(
    request: Request,
    *,
    tailnet_only: bool,
    console_url: str = "",
    tls_port: int = 0,
) -> bool:
    """Enforce Tailscale/loopback-only access to the Control Plane (Console & /approve)."""
    if not tailnet_only:
        return True
    if any(h in request.headers for h in _CF_HEADERS):
        return False
    if "forwarded" in request.headers:
        return False
    client_host = (request.client.host if request.client else "").strip()
    if not is_tailnet_or_loopback_ip(client_host):
        return False
    for hdr in ("x-forwarded-for", "x-real-ip"):
        if raw_val := request.headers.get(hdr, "").strip():
            parts = [p.strip() for p in raw_val.split(",") if p.strip()]
            if not parts or not all(is_tailnet_or_loopback_ip(p) for p in parts):
                return False
    if tls_port > 0:
        srv = request.scope.get("server")
        srv_port = (
            int(srv[1])
            if (isinstance(srv, (tuple, list)) and len(srv) >= 2 and srv[1])
            else 0
        )
        if srv_port != tls_port and not is_local_request(request):
            return False
    if host_hdr := request.headers.get("host", "").strip():
        try:
            hostname = (urlparse(f"http://{host_hdr}").hostname or "").strip().lower()
        except ValueError:
            return False
        allowed_hosts = set(_LOOPBACK_HOSTS)
        if console_url and (ch := (urlparse(console_url).hostname or "").strip().lower()):
            allowed_hosts.add(ch)
        if (
            hostname not in allowed_hosts
            and not hostname.endswith(".ts.net")
            and not is_tailnet_or_loopback_ip(hostname)
        ):
            return False
    return True


def is_local_request(request: Request) -> bool:
    """Fail-closed check that the HTTP request came directly from loopback without proxy hops."""
    client_host = (request.client.host if request.client else "").strip().lower()
    if client_host not in _LOOPBACK_HOSTS:
        return False
    if any(h in request.headers for h in _PROXY_HEADERS):
        return False
    if host_hdr := request.headers.get("host", "").strip():
        try:
            hostname = (urlparse(f"http://{host_hdr}").hostname or "").strip().lower()
        except ValueError:
            return False
        if hostname not in _LOOPBACK_HOSTS:
            return False
    return True


def resolve_lang(request: Request) -> str:
    raw = request.query_params.get("lang") or request.cookies.get(LANG_COOKIE) or "zh"
    return "en" if raw.strip().lower() == "en" else "zh"


def maybe_set_lang_cookie(resp: Response, request: Request, lang: str) -> Response:
    if "lang" in request.query_params:
        resp.set_cookie(LANG_COOKIE, lang, max_age=365 * 86400, samesite="lax", path="/")
    return resp


def client_key(request: Request) -> str:
    if cf_ip := request.headers.get("cf-connecting-ip"):
        return cf_ip.strip()
    return request.client.host if request.client and request.client.host else "local"


def is_cross_origin(
    request: Request, public_base_url: str, *, extra_origins: Sequence[str] = ()
) -> bool:
    if request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
        return True
    origin = request.headers.get("origin")
    if not origin:
        return False
    allowed = {public_base_url.rstrip("/"), f"{request.url.scheme}://{request.url.netloc}"}
    for ext in extra_origins:
        if ext:
            allowed.add(ext.rstrip("/"))
    return origin.rstrip("/") not in allowed


def derive_signing_key(
    provider: OAuthProvider | None, path_secret: str, fallback: bytes
) -> tuple[bytes, str]:
    if provider is None:
        return fallback, "anon"
    sig = provider.auth_signature()
    key = hashlib.sha256(f"dg-audit:{path_secret}:{sig}".encode()).digest()
    return key, sig


def sign_cookie(secret: bytes, auth_sig: str, exp: int) -> str:
    mac = hmac.new(secret, f"{exp}:{auth_sig}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{mac}"


def verify_cookie(secret: bytes, auth_sig: str, token: str | None) -> bool:
    if not token or "." not in token:
        return False
    exp_s, mac = token.split(".", 1)
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    expected = hmac.new(secret, f"{exp}:{auth_sig}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, expected)


async def verify_post_owner(
    request: Request, provider: OAuthProvider, password: str, lang: str
) -> tuple[bool, int, str]:
    zh = lang != "en"
    extra = (provider.console_url,) if provider.console_url else ()
    if is_cross_origin(request, provider.public_base_url, extra_origins=extra):
        msg = "已拒绝跨站请求。" if zh else "Cross-origin approval request rejected."
        return False, 403, msg
    key = client_key(request)
    if not provider.limiter.allow(key):
        msg = (
            "密码尝试过于频繁，请 1 分钟后再试。"
            if zh
            else "Too many failed attempts. Wait a minute and try again."
        )
        return False, 429, msg
    if not await anyio.to_thread.run_sync(provider.check_password, password):
        provider.limiter.failure(key)
        msg = "Owner 密码或配对码错误。" if zh else "Incorrect Owner password or pairing code."
        return False, 401, msg
    return True, 200, ""


_BRAND_MARK_SVG = (
    "<svg width='20' height='20' viewBox='0 0 24 24' fill='none' "
    "stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'>"
    "<rect x='3' y='3' width='7' height='7' rx='2'/>"
    "<rect x='14' y='3' width='7' height='7' rx='2'/>"
    "<rect x='14' y='14' width='7' height='7' rx='2'/>"
    "<path d='M6.5 10v5a2.5 2.5 0 0 0 2.5 2.5h5'/></svg>"
)

_CARD_CSS = (
    ":root{color-scheme:dark;--bg:#09090b;--surface:#111114;--surface2:#18181c;--hover:#202026;"
    "--border:rgba(255,255,255,.09);--border2:rgba(255,255,255,.16);"
    "--text:#f4f4f5;--text2:#a1a1aa;--muted:#71717a;"
    "--cta-bg:#f4f4f5;--cta-hover:#ffffff;--cta-fg:#09090b;"
    "--accent:#3b82f6;--accent-soft:rgba(255,255,255,.06);"
    "--ring:rgba(59,130,246,.32);--ok:#22c55e;--ok-soft:rgba(34,197,94,.12);"
    "--bad:#ef4444;--bad-bg:rgba(239,68,68,.12);"
    "--shadow:0 28px 60px -12px rgba(0,0,0,.72),0 0 0 1px rgba(255,255,255,.08)}"
    ":root[data-theme='light']{color-scheme:light;--bg:#fafafa;--surface:#ffffff;"
    "--surface2:#f4f4f5;--hover:#ececef;"
    "--border:rgba(0,0,0,.10);--border2:rgba(0,0,0,.18);"
    "--text:#09090b;--text2:#52525b;--muted:#8e8e98;"
    "--cta-bg:#18181b;--cta-hover:#27272a;--cta-fg:#ffffff;"
    "--accent:#2563eb;--accent-soft:rgba(0,0,0,.04);"
    "--ring:rgba(37,99,235,.22);--ok:#16a34a;--ok-soft:rgba(22,163,74,.10);"
    "--bad:#dc2626;--bad-bg:rgba(220,38,38,.08);"
    "--shadow:0 20px 44px -12px rgba(0,0,0,.10),0 1px 2px rgba(0,0,0,.04)}"
    "*{box-sizing:border-box}"
    "body{margin:0;min-height:100vh;background-color:var(--bg);"
    "color:var(--text);line-height:1.55;font-size:13px;-webkit-font-smoothing:antialiased;"
    "font-family:-apple-system,BlinkMacSystemFont,'Inter','SF Pro Text','PingFang SC',sans-serif}"
    ".card-wrap{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px}"
    ".auth-card{width:400px;max-width:100%;background:var(--surface);"
    "border:1px solid var(--border);border-radius:12px;padding:28px;box-shadow:var(--shadow)}"
    ".brand-row{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:20px}"
    ".brand-mark{width:34px;height:34px;border-radius:8px;background:var(--cta-bg);"
    "color:var(--cta-fg);display:inline-flex;align-items:center;justify-content:center}"
    ".auth-title{font-size:20px;font-weight:600;letter-spacing:-.02em;"
    "margin:0 0 6px;color:var(--text)}"
    ".auth-intro{margin:0 0 20px;color:var(--text2);font-size:13px;line-height:1.6}"
    ".auth-intro code{font-family:'JetBrains Mono',ui-monospace,'SF Mono',Menlo,monospace;"
    "font-size:12px;background:var(--surface2);padding:1px 6px;border-radius:6px;"
    "color:var(--text);border:1px solid var(--border)}"
    ".actions{display:flex;gap:8px;align-items:center}"
    ".pill{display:inline-flex;align-items:center;gap:6px;padding:2px 8px;border-radius:6px;"
    "font-size:12px;font-weight:500;background:var(--surface2);color:var(--text2);"
    "border:1px solid var(--border)}"
    ".dot{width:6px;height:6px;border-radius:50%;background:var(--ok);display:inline-block}"
    ".err-box{background:var(--bad-bg);color:var(--bad);border:1px solid rgba(239,68,68,.24);"
    "border-radius:8px;padding:9px 12px;margin:0 0 16px;font-size:12px}"
    ".field-lbl{display:block;font-size:12px;font-weight:500;color:var(--text2);margin:0 0 6px}"
    "input[type=password]{width:100%;height:36px;background:var(--surface);color:var(--text);"
    "border:1px solid var(--border);border-radius:6px;padding:0 12px;font:inherit;font-size:13px;"
    "outline:none;transition:border-color .14s,box-shadow .14s}"
    "input[type=password]:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--ring)}"
    ".btn{display:inline-flex;align-items:center;justify-content:center;padding:0 10px;height:28px;"
    "border-radius:6px;border:1px solid var(--border);background:var(--surface);color:var(--text2);"
    "font:inherit;font-size:12px;font-weight:500;cursor:pointer;transition:all .14s}"
    ".btn:hover{background:var(--hover);color:var(--text);border-color:var(--border2)}"
    ".btn-primary{background:var(--cta-bg);border-color:transparent;color:var(--cta-fg);font-weight:600}"
    ".btn-primary:hover{background:var(--cta-hover);color:var(--cta-fg);border-color:transparent}"
    ".btn-full{width:100%;height:36px;margin-top:14px;font-size:13px;border-radius:6px}"
    ".scope-box{margin:0 0 16px;border:1px solid var(--border);border-radius:8px;"
    "background:var(--surface2);padding:12px 14px}"
    ".scope-head{font-size:12px;font-weight:600;color:var(--text2);margin-bottom:8px}"
    ".scope-row{display:flex;align-items:center;justify-content:space-between;gap:10px;"
    "padding:8px 0;border-top:1px solid var(--border)}.scope-row:first-of-type{border-top:none}"
    ".scope-name{font-family:'JetBrains Mono',ui-monospace,'SF Mono',Menlo,monospace;"
    "font-size:12px;font-weight:600}"
    ".scope-sel{height:28px;background:var(--surface);color:var(--text);"
    "border:1px solid var(--border);border-radius:6px;padding:0 8px;"
    "font:inherit;font-size:12px;outline:none}"
)
_CARD_THEME_JS = (
    "(()=>{const s=matchMedia('(prefers-color-scheme: light)').matches?'light':'dark';"
    "document.documentElement.setAttribute('data-theme',localStorage.getItem('dg_theme')||s);})();"
)
_CARD_LANG_JS = (
    "(()=>{document.getElementById('lang-btn')?.addEventListener('click',(e)=>{"
    "const nxt=e.currentTarget.getAttribute('data-next-lang')||'zh';"
    "document.cookie=`dg_lang=${nxt}; path=/; max-age=31536000; SameSite=Lax`;"
    "const u=new URL(location.href);if(u.searchParams.has('lang')){"
    "u.searchParams.set('lang',nxt);location.href=u.toString();}else{location.reload();}});})();"
)


def render_login_card(
    title: str,
    intro: str,
    *,
    button: str,
    hidden: str = "",
    extra_fields: str = "",
    error: str | None = None,
    badge: str = "",
    lang: str = "zh",
    wide: bool = False,
    require_password: bool = True,
) -> str:
    """Render localized Owner password / pairing-code gate for /approve and /audit."""
    zh = lang != "en"
    html_lang = "zh-CN" if zh else "en"
    err = f'<div class="err-box">{escape(error)}</div>' if error else ""
    badge_html = (
        f"<span class='pill'><span class='dot'></span>{escape(badge)}</span>" if badge else ""
    )
    nxt, lbl = ("en", "EN") if zh else ("zh", "中文")
    ph = "请输入 Owner 密码或一次性配对码" if zh else "Owner password or pairing code"
    pw_lbl = "访问凭证" if zh else "Credential"
    card_style = " style='width:480px'" if wide else ""
    pw_html = (
        f"<label class='field-lbl'>{escape(pw_lbl)}</label>"
        f"<input type='password' name='password' placeholder='{escape(ph)}' autofocus>"
        if require_password
        else ""
    )
    return (
        f"<!doctype html><html lang='{html_lang}'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)}</title><script>{_CARD_THEME_JS}</script>"
        f"<style>{_CARD_CSS}</style></head>"
        f"<body><div class='card-wrap'><div class='auth-card'{card_style}>"
        f"<div class='brand-row'><div class='brand-mark'>{_BRAND_MARK_SVG}</div>"
        f"<div class='actions'>{badge_html}"
        f"<button type='button' id='lang-btn' class='btn' data-next-lang='{nxt}'>{lbl}</button>"
        f"</div></div>"
        f"<h1 class='auth-title'>{escape(title)}</h1>"
        f"<p class='auth-intro'>{intro}</p>{err}"
        f"<form method='post' action=''>{hidden}{extra_fields}{pw_html}"
        f"<button type='submit' class='btn btn-primary btn-full'>{escape(button)}</button>"
        f"</form></div></div><script>{_CARD_LANG_JS}</script></body></html>"
    )


def _render_fleet_scope_selector(
    devices: list[dict[str, Any]],
    *,
    pinned_node: str | None,
    selected: dict[str, str] | None,
    lang: str,
) -> str:
    zh = lang != "en"
    sel_map = selected or {}
    if pinned_node:
        cur = sel_map.get(pinned_node, "normal")
        head = (
            f"单机物理隔离端点 — 仅授予节点 {escape(pinned_node)} 权限（其他机器物理不可见）"
            if zh
            else f"Isolated Node Endpoint — Scoped strictly to {escape(pinned_node)}"
        )
        opt_rw = "读写控制 (normal)" if zh else "Read & Write (normal)"
        opt_ro = "仅只读 (read_only)" if zh else "Read-Only (read_only)"
        return (
            f"<div class='scope-box'><div class='scope-head'>{head}</div>"
            f"<div class='scope-row'><span class='scope-name'>{escape(pinned_node)}</span>"
            f"<select class='scope-sel' name='grant_{escape(pinned_node, quote=True)}'>"
            f"<option value='normal'{' selected' if cur == 'normal' else ''}>{opt_rw}</option>"
            f"<option value='read_only'{' selected' if cur == 'read_only' else ''}>"
            f"{opt_ro}</option></select></div></div>"
        )

    if not devices:
        return ""

    head = (
        "按设备最小权限授权（默认全部禁止，仅勾选设备对该客户端可见）"
        if zh
        else "Per-Device Access Scope (Deny-by-Default; unselected devices stay invisible)"
    )
    opt_deny = "禁止访问 (默认)" if zh else "Deny (default)"
    opt_ro = "仅只读" if zh else "Read-Only"
    opt_rw = "读写控制" if zh else "Read & Write"
    rows: list[str] = []
    for dev in devices:
        dname = str(dev.get("name") or "")
        role = "Hub" if dev.get("role") == "hub" else "Node"
        online = bool(dev.get("online", True))
        state_lbl = ("在线" if online else "离线") if zh else ("online" if online else "offline")
        cur = sel_map.get(dname, "none")
        rows.append(
            "<div class='scope-row'>"
            f"<div><span class='scope-name'>{escape(dname)}</span> "
            f"<span class='pill'>{role} · {state_lbl}</span></div>"
            f"<select class='scope-sel' name='grant_{escape(dname, quote=True)}'>"
            f"<option value='none'{' selected' if cur == 'none' else ''}>{opt_deny}</option>"
            f"<option value='read_only'{' selected' if cur == 'read_only' else ''}>"
            f"{opt_ro}</option>"
            f"<option value='normal'{' selected' if cur == 'normal' else ''}>{opt_rw}</option>"
            "</select></div>"
        )
    return f"<div class='scope-box'><div class='scope-head'>{head}</div>{''.join(rows)}</div>"


def register_approval_route(
    server: MCPServer[Any],
    provider: OAuthProvider,
    secret: str,
    *,
    list_fleet_devices_fn: Callable[[], list[dict[str, Any]]] | None = None,
    tailnet_only: bool = False,
    console_url: str = "",
    tls_port: int = 0,
    is_owner_session_fn: Callable[[Request], bool] | None = None,
) -> None:
    """Register GET/POST /approve and /<pathSecret>/approve with Tailnet gate & session SSO."""

    async def _resolve_ticket_context(
        ticket: str,
    ) -> tuple[str | None, list[dict[str, Any]], str, str]:
        entry = await provider.peek_ticket(ticket)
        res_url = (entry.get("params") or {}).get("resource") if isinstance(entry, dict) else None
        pinned = extract_pinned_node_from_resource(res_url, secret)
        client_id = str(entry.get("client_id") or "") if isinstance(entry, dict) else ""
        client_label = (await provider.resolve_client_name(client_id)) if client_id else ""
        devices: list[dict[str, Any]] = []
        if list_fleet_devices_fn is not None:
            devices = await anyio.to_thread.run_sync(list_fleet_devices_fn)
        return pinned, devices, client_id, client_label

    def page(
        lang: str,
        ticket: str = "",
        error: str | None = None,
        *,
        pinned_node: str | None = None,
        devices: list[dict[str, Any]] | None = None,
        selected: dict[str, str] | None = None,
        session_unlocked: bool = False,
        client_id: str = "",
        client_label: str = "",
    ) -> str:
        zh = lang != "en"
        hidden = f'<input type="hidden" name="ticket" value="{escape(ticket, quote=True)}">'
        fleet_list = devices or []
        is_multi = bool(pinned_node or fleet_list)
        if pinned_node:
            if session_unlocked:
                p_esc = escape(pinned_node)
                intro = (
                    f"已识别控制台登录态 — 确认向该客户端授予节点 <code>{p_esc}</code> 访问权限。"
                    if zh
                    else f"Console session verified — confirm access to <code>{p_esc}</code>."
                )
            else:
                intro = (
                    f"有 MCP 客户端请求访问专属节点 <code>{escape(pinned_node)}</code>。<br>"
                    "请输入 Owner 密码或 <code>dg pair</code> 配对码完成单节点授权。"
                    if zh
                    else (
                        f"An MCP client is requesting isolated access to node "
                        f"<code>{escape(pinned_node)}</code>.<br>"
                        "Enter the Owner password or a <code>dg pair</code> code to approve."
                    )
                )
        elif fleet_list:
            intro = (
                "有 MCP 客户端请求接入统一网关。<br>"
                "请显式选择允许该客户端访问的设备与权限上限（未授权设备完全隐藏）。"
                if zh
                else (
                    "An MCP client is requesting access to the Fleet Hub.<br>"
                    "Select which devices this token may access (unselected devices stay hidden)."
                )
            )
        else:
            if session_unlocked:
                intro = (
                    "已识别控制台登录态，点击下方按钮即可完成客户端授权。"
                    if zh
                    else "Console session verified. Click below to approve this MCP client."
                )
            else:
                intro = (
                    "有 MCP 客户端正在请求访问这台 Mac。<br>"
                    "请输入 Owner 密码或 <code>dg pair</code> 配对码完成授权。"
                    if zh
                    else (
                        "An MCP client is requesting access to this Mac.<br>"
                        "Enter the Owner password or a <code>dg pair</code> code to approve."
                    )
                )
        alias_lbl = (
            "客户端备注名称（用于审计区分来源）" if zh else "Client Alias (shown in Audit logs)"
        )
        alias_html = (
            "<div style='margin-bottom:12px;text-align:left'>"
            f"<label style='display:block;font-size:12px;margin-bottom:4px;opacity:.8'>"
            f"{escape(alias_lbl)}</label>"
            f"<input type='text' name='client_label' value='{escape(client_label, quote=True)}' "
            "maxlength='48' placeholder='Gemini / Claude / Antigravity' "
            "style='width:100%;box-sizing:border-box'>"
            "</div>"
            if client_id
            else ""
        )
        extra_html = alias_html + _render_fleet_scope_selector(
            fleet_list, pinned_node=pinned_node, selected=selected, lang=lang
        )
        badge_lbl = (
            ("内网已登录 · 免密批准" if zh else "Session Active")
            if session_unlocked
            else "OAuth 2.1"
        )
        return render_login_card(
            "DeviceGateway",
            intro,
            button="批准授权" if zh else "Approve",
            hidden=hidden,
            extra_fields=extra_html,
            error=error,
            badge=badge_lbl,
            lang=lang,
            wide=is_multi,
            require_password=not session_unlocked,
        )

    async def _handle_approve(request: Request) -> Response:
        if not is_control_plane_request(
            request,
            tailnet_only=tailnet_only,
            console_url=console_url,
            tls_port=tls_port,
        ):
            return Response("not found", status_code=404)

        lang = resolve_lang(request)
        zh = lang != "en"
        sess_ok = bool(is_owner_session_fn and is_owner_session_fn(request))

        if request.method == "GET":
            ticket = request.query_params.get("ticket", "")
            pinned_node, devices, client_id, client_label = await _resolve_ticket_context(ticket)
            resp = HTMLResponse(
                page(
                    lang,
                    ticket,
                    pinned_node=pinned_node,
                    devices=devices,
                    session_unlocked=sess_ok,
                    client_id=client_id,
                    client_label=client_label,
                )
            )
            return maybe_set_lang_cookie(resp, request, lang)

        form = await request.form()
        ticket, password = str(form.get("ticket") or ""), str(form.get("password") or "")
        pinned_node, devices, client_id, default_client_label = await _resolve_ticket_context(
            ticket
        )
        submitted_label = str(form.get("client_label") or "").strip()
        shown_label = submitted_label or default_client_label
        selected: dict[str, str] = {}
        for k, v in form.items():
            if k.startswith("grant_"):
                selected[k[len("grant_") :]] = str(v or "none").strip().lower()

        if sess_ok and not password:
            extra_orig = (provider.console_url,) if provider.console_url else ()
            if is_cross_origin(request, provider.public_base_url, extra_origins=extra_orig):
                err = "已拒绝跨站请求。" if zh else "Cross-origin approval request rejected."
                return HTMLResponse(
                    page(
                        lang,
                        ticket,
                        err,
                        pinned_node=pinned_node,
                        devices=devices,
                        selected=selected,
                        session_unlocked=True,
                        client_id=client_id,
                        client_label=shown_label,
                    ),
                    status_code=403,
                )
        else:
            ok, status, err = await verify_post_owner(request, provider, password, lang)
            if not ok:
                return HTMLResponse(
                    page(
                        lang,
                        ticket,
                        err,
                        pinned_node=pinned_node,
                        devices=devices,
                        selected=selected,
                        session_unlocked=False,
                        client_id=client_id,
                        client_label=shown_label,
                    ),
                    status_code=status,
                )

        extra_scopes: list[str] | None = None
        if pinned_node:
            known_names = {str(d.get("name") or "") for d in devices}
            if devices and pinned_node not in known_names:
                msg = (
                    f"未知节点 {pinned_node}，请先在 Hub 注册该节点。"
                    if zh
                    else f"Unknown node {pinned_node!r}."
                )
                return HTMLResponse(
                    page(
                        lang,
                        ticket,
                        msg,
                        pinned_node=pinned_node,
                        devices=devices,
                        session_unlocked=sess_ok,
                        client_id=client_id,
                        client_label=shown_label,
                    ),
                    status_code=404,
                )
            chosen_mode = selected.get(pinned_node, "normal")
            if chosen_mode not in _NODE_GRANT_MODES:
                chosen_mode = "read_only"
            extra_scopes = [encode_node_scope(pinned_node, chosen_mode)]
        elif devices:
            grants: list[str] = []
            for dev in devices:
                dname = str(dev.get("name") or "")
                gmode = selected.get(dname, "none")
                if dname and gmode in _NODE_GRANT_MODES:
                    grants.append(encode_node_scope(dname, gmode))
            if not grants:
                msg = (
                    "默认全部禁止：请至少为一台设备授予「仅只读」或「读写控制」权限。"
                    if zh
                    else "Deny-by-default: grant Read-Only or Read & Write to at least one device."
                )
                return HTMLResponse(
                    page(
                        lang,
                        ticket,
                        msg,
                        pinned_node=pinned_node,
                        devices=devices,
                        selected=selected,
                        session_unlocked=sess_ok,
                        client_id=client_id,
                        client_label=shown_label,
                    ),
                    status_code=400,
                )
            extra_scopes = grants

        if client_id and submitted_label:
            await provider.set_client_label(client_id, submitted_label)

        try:
            redirect_url = await provider.approve(ticket, extra_scopes=extra_scopes)
        except ApproveError as exc:
            return HTMLResponse(
                page(
                    lang,
                    ticket,
                    str(exc),
                    pinned_node=pinned_node,
                    devices=devices,
                    selected=selected,
                    session_unlocked=sess_ok,
                    client_id=client_id,
                    client_label=shown_label,
                ),
                status_code=400,
            )
        return RedirectResponse(redirect_url, status_code=302)

    @server.custom_route(f"/{secret}/approve", methods=["GET", "POST"])
    async def approve_secret(request: Request) -> Response:
        return await _handle_approve(request)

    @server.custom_route("/approve", methods=["GET", "POST"])
    async def approve_root(request: Request) -> Response:
        return await _handle_approve(request)
