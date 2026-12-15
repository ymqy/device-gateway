"""Owner web UI routes: OAuth approval (/<secret>/approve) and console (/<secret>/audit)."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from html import escape
from typing import Any
from urllib.parse import urlencode, urlparse

import anyio
from mcp.server import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from ..core.config import Config
from .dashboard import render_audit_dashboard, render_login_card
from .provider import ApproveError, OAuthProvider

_COOKIE_NAME = "dg_audit_sess"
_LANG_COOKIE = "dg_lang"
_COOKIE_TTL = 12 * 3600
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_PROXY_HEADERS = (
    "cf-connecting-ip",
    "x-forwarded-for",
    "forwarded",
    "x-real-ip",
    "cf-ray",
    "cf-visitor",
)

SnapshotFn = Callable[..., Awaitable[dict[str, Any]]]
ActionFn = Callable[[str, Any, str], Awaitable[tuple[str, str]]]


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


def _resolve_lang(request: Request) -> str:
    raw = request.query_params.get("lang") or request.cookies.get(_LANG_COOKIE) or "zh"
    return "en" if raw.strip().lower() == "en" else "zh"


def _maybe_set_lang_cookie(resp: Response, request: Request, lang: str) -> Response:
    if "lang" in request.query_params:
        resp.set_cookie(_LANG_COOKIE, lang, max_age=365 * 86400, samesite="lax", path="/")
    return resp


def _msg(lang: str, zh: str, en: str) -> str:
    return en if lang == "en" else zh


def _client_key(request: Request) -> str:
    if cf_ip := request.headers.get("cf-connecting-ip"):
        return cf_ip.strip()
    return request.client.host if request.client and request.client.host else "local"


def _is_cross_origin(request: Request, public_base_url: str) -> bool:
    if request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
        return True
    origin = request.headers.get("origin")
    if not origin:
        return False
    allowed = {public_base_url.rstrip("/"), f"{request.url.scheme}://{request.url.netloc}"}
    return origin.rstrip("/") not in allowed


async def _verify_post_owner(
    request: Request, provider: OAuthProvider, password: str, lang: str
) -> tuple[bool, int, str]:
    if _is_cross_origin(request, provider.public_base_url):
        return False, 403, _msg(lang, "已拒绝跨站请求。", "Cross-origin approval request rejected.")
    key = _client_key(request)
    if not provider.limiter.allow(key):
        return (
            False,
            429,
            _msg(
                lang,
                "密码尝试过于频繁，请 1 分钟后再试。",
                "Too many failed attempts. Wait a minute and try again.",
            ),
        )
    if not await anyio.to_thread.run_sync(provider.check_password, password):
        provider.limiter.failure(key)
        return False, 401, _msg(lang, "Owner 密码错误。", "Incorrect Owner password.")
    return True, 200, ""


def register_approval_route(server: MCPServer, provider: OAuthProvider, path_secret: str) -> None:
    """Register GET/POST /<pathSecret>/approve on the MCPServer."""

    def page(lang: str, ticket: str = "", error: str | None = None) -> str:
        hidden = f'<input type="hidden" name="ticket" value="{escape(ticket, quote=True)}">'
        intro = _msg(
            lang,
            "有 MCP 客户端正在请求访问这台 Mac。<br>请输入 Owner 密码完成授权。",
            "An MCP client is requesting access to this Mac.<br>"
            "Enter the Owner password to approve.",
        )
        return render_login_card(
            "DeviceGateway",
            intro,
            button=_msg(lang, "批准授权", "Approve"),
            hidden=hidden,
            error=error,
            badge="OAuth 2.1",
            lang=lang,
        )

    @server.custom_route(f"/{path_secret}/approve", methods=["GET", "POST"])
    async def approve(request: Request) -> Response:
        lang = _resolve_lang(request)
        if request.method == "GET":
            resp = HTMLResponse(page(lang, request.query_params.get("ticket", "")))
            return _maybe_set_lang_cookie(resp, request, lang)

        form = await request.form()
        ticket, password = str(form.get("ticket") or ""), str(form.get("password") or "")
        ok, status, err = await _verify_post_owner(request, provider, password, lang)
        if not ok:
            return HTMLResponse(page(lang, ticket, err), status_code=status)
        try:
            redirect_url = await provider.approve(ticket)
        except ApproveError as exc:
            return HTMLResponse(page(lang, ticket, str(exc)), status_code=400)
        return RedirectResponse(redirect_url, status_code=302)


def _derive_signing_key(
    provider: OAuthProvider | None, path_secret: str, fallback: bytes
) -> tuple[bytes, str]:
    if provider is None:
        return fallback, "anon"
    sig = provider.auth_signature()
    key = hashlib.sha256(f"dg-audit:{path_secret}:{sig}".encode()).digest()
    return key, sig


def _sign_cookie(secret: bytes, auth_sig: str, exp: int) -> str:
    mac = hmac.new(secret, f"{exp}:{auth_sig}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{mac}"


def _verify_cookie(secret: bytes, auth_sig: str, token: str | None) -> bool:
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


def _safe_day(raw: str | None) -> str:
    if raw and _DAY_RE.match(raw):
        return raw
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def register_audit_route(
    server: MCPServer,
    cfg: Config,
    provider: OAuthProvider | None,
    path_secret: str,
    get_snapshot: SnapshotFn,
    on_action: ActionFn,
    check_path: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
) -> None:
    """Register GET/POST /<pathSecret>/audit protected by the Owner password session cookie."""
    fallback_key = secrets.token_bytes(32)
    audit_path = f"/{path_secret}/audit"
    base_url = cfg.resolved_public_base_url()

    def login_page(lang: str, error: str | None = None) -> str:
        title = _msg(lang, "DeviceGateway 控制台", "DeviceGateway Console")
        intro = _msg(
            lang,
            "请输入 Owner 密码，查看 L1–L4 编排栈、工作流、作业与审计日志。",
            "Enter the Owner password to inspect L1–L4 orchestration, workflows, jobs, and audit.",
        )
        badge = _msg(lang, "主人控制台", "Owner Console")
        return render_login_card(
            title,
            intro,
            button=_msg(lang, "解锁进入", "Unlock"),
            error=error,
            badge=badge,
            lang=lang,
        )

    def _is_authenticated(request: Request) -> bool:
        if provider is None:
            return True
        key, sig = _derive_signing_key(provider, path_secret, fallback_key)
        return _verify_cookie(key, sig, request.cookies.get(_COOKIE_NAME))

    @server.custom_route(audit_path, methods=["GET", "POST"])
    async def audit_view(request: Request) -> Response:
        lang = _resolve_lang(request)
        if request.method == "POST":
            if _is_cross_origin(request, base_url):
                err = _msg(lang, "已拒绝跨站请求。", "Cross-origin request rejected.")
                return HTMLResponse(login_page(lang, err), status_code=403)
            form = await request.form()
            action = str(form.get("action") or "")
            day = _safe_day(str(form.get("day") or request.query_params.get("day") or ""))
            q: dict[str, str] = {"day": day}
            if "lang" in request.query_params:
                q["lang"] = lang

            if action == "logout":
                loc = f"{audit_path}?lang={lang}" if "lang" in request.query_params else audit_path
                resp = RedirectResponse(loc, status_code=303)
                resp.delete_cookie(_COOKIE_NAME, path=audit_path)
                return resp

            if not action:
                if provider is None:
                    return RedirectResponse(f"{audit_path}?{urlencode(q)}", status_code=303)
                password = str(form.get("password") or "")
                ok, status, err = await _verify_post_owner(request, provider, password, lang)
                if not ok:
                    return HTMLResponse(login_page(lang, err), status_code=status)
                key, sig = _derive_signing_key(provider, path_secret, fallback_key)
                tok = _sign_cookie(key, sig, int(time.time()) + _COOKIE_TTL)
                resp = RedirectResponse(f"{audit_path}?{urlencode(q)}", status_code=303)
                resp.set_cookie(
                    _COOKIE_NAME,
                    tok,
                    max_age=_COOKIE_TTL,
                    httponly=True,
                    samesite="strict",
                    path=audit_path,
                    secure=request.url.scheme == "https",
                )
                return resp

            if not _is_authenticated(request):
                err = _msg(lang, "会话已过期，请重新解锁。", "Session expired. Unlock again.")
                return HTMLResponse(login_page(lang, err), status_code=401)
            flash_ok, flash_err = await on_action(action, form, lang)
            if view := str(form.get("view") or "").strip():
                q["view"] = view
            if flash_ok:
                q["msg"] = flash_ok
            if flash_err:
                q["err"] = flash_err
            return RedirectResponse(f"{audit_path}?{urlencode(q)}", status_code=303)

        if not _is_authenticated(request):
            resp = HTMLResponse(login_page(lang))
            return _maybe_set_lang_cookie(resp, request, lang)

        day = _safe_day(request.query_params.get("day"))
        raw_limit = request.query_params.get("limit")
        try:
            audit_limit = max(50, min(5000, int(raw_limit))) if raw_limit else 500
        except ValueError:
            audit_limit = 500
        try:
            snapshot = await get_snapshot(day, is_local_request(request), audit_limit)
        except TypeError:
            snapshot = await get_snapshot(day, is_local_request(request))
        html = render_audit_dashboard(
            snapshot,
            day=day,
            show_logout=provider is not None,
            flash_ok=request.query_params.get("msg", ""),
            flash_err=request.query_params.get("err", ""),
            lang=lang,
        )
        resp = HTMLResponse(html, headers={"Cache-Control": "no-store"})
        return _maybe_set_lang_cookie(resp, request, lang)

    @server.custom_route(f"{audit_path}/check-path", methods=["GET"])
    async def audit_check_path(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        if check_path is None:
            return JSONResponse({"ok": False, "error": "unavailable"}, status_code=501)
        raw = str(request.query_params.get("path") or "")
        res = await check_path(raw)
        return JSONResponse(res, headers={"Cache-Control": "no-store"})
