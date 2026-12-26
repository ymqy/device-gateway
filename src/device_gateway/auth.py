"""Unified OAuth 2.1 DCR provider, scrypt Owner auth, pairing codes, CSRF/limiter, & /approve."""

from __future__ import annotations

import functools
import hashlib
import hmac
import json
import secrets
import time
from collections import deque
from collections.abc import Callable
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
_SCRYPT_PARAMS = (16384, 8, 1, 32)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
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


# --- HTTP Auth Helpers & OAuth Browser Approval Route ------------------------------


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


def is_cross_origin(request: Request, public_base_url: str) -> bool:
    if request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
        return True
    origin = request.headers.get("origin")
    if not origin:
        return False
    allowed = {public_base_url.rstrip("/"), f"{request.url.scheme}://{request.url.netloc}"}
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
    if is_cross_origin(request, provider.public_base_url):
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


_CARD_CSS = (
    ":root{--bg:#0a0b0e;--surface:#101216;--surface2:#161920;--hover:#1c202a;"
    "--border:rgba(255,255,255,.08);--text:#f3f4f6;--text2:#b4bcc9;--muted:#6e7787;"
    "--accent:#3b82f6;--accent-soft:rgba(59,130,246,.14);--ok:#22c55e;"
    "--bad:#ef4444;--bad-bg:rgba(239,68,68,.12)}"
    ":root[data-theme='light']{--bg:#fff;--surface:#fff;--surface2:#f7f8fa;--hover:#f0f2f5;"
    "--border:rgba(15,23,42,.08);--text:#111827;--text2:#4b5563;--muted:#8a94a6;"
    "--accent:#2563eb;--accent-soft:rgba(37,99,235,.09);--ok:#16a34a;"
    "--bad:#dc2626;--bad-bg:rgba(220,38,38,.09)}"
    "*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);"
    "line-height:1.5;font-size:13px;font-family:-apple-system,BlinkMacSystemFont,'SF Pro Text',"
    "'PingFang SC',sans-serif}.card-wrap{min-height:100vh;display:flex;align-items:center;"
    "justify-content:center;padding:24px}.auth-card{width:380px;max-width:100%;"
    "background:var(--surface);border:1px solid var(--border);border-radius:12px;"
    "padding:28px 30px}.brand-row{display:flex;align-items:center;justify-content:space-between;"
    "gap:8px;margin-bottom:14px}.brand{display:flex;align-items:center;gap:8px;font-weight:600;"
    "font-size:14px}.dot{width:7px;height:7px;border-radius:50%;background:var(--ok);"
    "display:inline-block}.muted{color:var(--muted)}.actions{display:flex;gap:6px;"
    "align-items:center}.pill{display:inline-flex;align-items:center;padding:1px 6px;"
    "border-radius:4px;font-size:11px;font-weight:550;background:var(--accent-soft);"
    "color:var(--accent)}.err-box{background:var(--bad-bg);color:var(--bad);border-radius:7px;"
    "padding:8px 11px;margin:8px 0 4px;font-size:12px}input[type=password]{width:100%;"
    "background:var(--surface2);color:var(--text);border:1px solid var(--border);"
    "border-radius:7px;padding:9px 11px;font-size:13.5px;outline:none}"
    "input[type=password]:focus{border-color:var(--accent)}.btn{display:inline-flex;"
    "align-items:center;justify-content:center;padding:0 10px;height:28px;border-radius:6px;"
    "border:1px solid var(--border);background:transparent;color:var(--text2);font-size:12px;"
    "font-weight:500;cursor:pointer}.btn-primary{background:var(--accent);"
    "border-color:transparent;color:#fff;font-weight:550}.btn-full{width:100%;height:36px;"
    "margin-top:14px;font-size:13px}"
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
    error: str | None = None,
    badge: str = "",
    lang: str = "zh",
) -> str:
    """Render localized Owner password / pairing-code gate for /approve and /audit."""
    zh = lang != "en"
    html_lang = "zh-CN" if zh else "en"
    err = f'<div class="err-box">{escape(error)}</div>' if error else ""
    badge_html = f"<span class='pill'>{escape(badge)}</span>" if badge else ""
    nxt, lbl = ("en", "EN") if zh else ("zh", "中文")
    ph = "请输入 Owner 密码（或一次性配对码）" if zh else "Owner password or pairing code"
    return (
        f"<!doctype html><html lang='{html_lang}'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)}</title><script>{_CARD_THEME_JS}</script>"
        f"<style>{_CARD_CSS}</style></head>"
        "<body><div class='card-wrap'><div class='auth-card'>"
        f"<div class='brand-row'><div class='brand'><span class='dot'></span>"
        f"{escape(title)}</div><div class='actions'>{badge_html}"
        f"<button type='button' id='lang-btn' class='btn' data-next-lang='{nxt}'>{lbl}</button>"
        f"</div></div><p class='muted'>{intro}</p>{err}"
        f"<form method='post' action=''>{hidden}"
        f"<input type='password' name='password' placeholder='{escape(ph)}' autofocus>"
        f"<button type='submit' class='btn btn-primary btn-full'>{escape(button)}</button>"
        f"</form></div></div><script>{_CARD_LANG_JS}</script></body></html>"
    )


def register_approval_route(server: MCPServer[Any], provider: OAuthProvider, secret: str) -> None:
    """Register GET/POST /<pathSecret>/approve on the MCPServer."""

    def page(lang: str, ticket: str = "", error: str | None = None) -> str:
        zh = lang != "en"
        hidden = f'<input type="hidden" name="ticket" value="{escape(ticket, quote=True)}">'
        intro = (
            "有 MCP 客户端正在请求访问这台 Mac。<br>"
            "请输入 Owner 密码或 <code>dg pair</code> 配对码完成授权。"
            if zh
            else (
                "An MCP client is requesting access to this Mac.<br>"
                "Enter the Owner password or a <code>dg pair</code> code to approve."
            )
        )
        return render_login_card(
            "DeviceGateway",
            intro,
            button="批准授权" if zh else "Approve",
            hidden=hidden,
            error=error,
            badge="OAuth 2.1",
            lang=lang,
        )

    @server.custom_route(f"/{secret}/approve", methods=["GET", "POST"])
    async def approve(request: Request) -> Response:
        lang = resolve_lang(request)
        if request.method == "GET":
            resp = HTMLResponse(page(lang, request.query_params.get("ticket", "")))
            return maybe_set_lang_cookie(resp, request, lang)

        form = await request.form()
        ticket, password = str(form.get("ticket") or ""), str(form.get("password") or "")
        ok, status, err = await verify_post_owner(request, provider, password, lang)
        if not ok:
            return HTMLResponse(page(lang, ticket, err), status_code=status)
        try:
            redirect_url = await provider.approve(ticket)
        except ApproveError as exc:
            return HTMLResponse(page(lang, ticket, str(exc)), status_code=400)
        return RedirectResponse(redirect_url, status_code=302)
