"""FastMCP (MCPServer) assembly: providers, auth, audit middleware, custom routes."""

from __future__ import annotations

import hmac
import os
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, request_response
from starlette.types import ASGIApp

from . import __version__, paths
from .audit import AuditMiddleware, AuditWriter
from .auth.approve import register_approval_page
from .auth.provider import JsonOAuthProvider
from .auth.store import JsonStore
from .config import Config
from .providers import device, fs, jobs, shell, skills
from .providers import mounts as mounts_provider


def auth_enabled() -> bool:
    """DG_AUTH=disable skips OAuth for local debugging only (never in production)."""
    return os.environ.get("DG_AUTH", "").strip().lower() != "disable"


def build_server(cfg: Config) -> MCPServer:
    """Compose the gateway server per config. All state lives under DG_HOME."""
    paths.ensure_dirs()
    base = cfg.resolved_public_base_url()
    mcp_path = f"/{cfg.pathSecret}/mcp"

    audit_mw = AuditMiddleware(AuditWriter(paths.audit_dir()), shell_full=cfg.logging.shellCommands)

    provider: JsonOAuthProvider | None = None
    auth_settings = None
    if auth_enabled():
        provider = JsonOAuthProvider(
            JsonStore(paths.oauth_file()),
            public_base_url=base,
            path_secret=cfg.pathSecret,
        )
        from mcp.server.auth.settings import (
            AuthSettings,
            ClientRegistrationOptions,
            RevocationOptions,
        )

        # issuer sits at the origin root; AS endpoints are /register /authorize /token /revoke.
        # validate_token_resource=False: tokens are opaque random strings issued only for this
        # device, so we don't enforce the RFC 8707 resource binding (some clients omit it).
        auth_settings = AuthSettings(
            issuer_url=AnyHttpUrl(base),
            resource_server_url=AnyHttpUrl(f"{base}{mcp_path}"),
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
            validate_token_resource=False,
        )

    mounts = mounts_provider.MountManager(cfg)

    server = MCPServer(
        name=cfg.resolved_device_name(),
        version=__version__,
        instructions=(
            "DeviceGateway exposes this Mac as one device. device.info reports status; "
            "shell.exec runs policy-gated commands (rm is rewritten to trash, destructive "
            "commands are denied); fs.read/write/list/search operate inside the allowed "
            "roots. Long-running agent work is async: job.start launches opencode/codex/"
            "claude as a detached background job and returns immediately - poll "
            "job.status and follow its next_check_seconds instead of blocking; "
            "skill.list/skill.run expose the locally installed SKILL.md skills. Tools "
            "named <prefix>.<tool> (e.g. gui.*) are mounted local MCP servers: their "
            "source annotations apply, and while a mount is restarting its tools return "
            "{ok:false, error, hint} - retry shortly. To share a screenshot as a link "
            "(some clients drop image content): call a gui.* screenshot tool with "
            "screenshot_out_file=~/.device-gateway/shots/<unique-name>.png, then the "
            "image is served unauthenticated at <same-origin-as-this-endpoint>"
            "/shots/<unique-name>.png for at least 7 days."
        ),
        auth=auth_settings,
        auth_server_provider=provider,
        middleware=[audit_mw],
        lifespan=mounts.lifespan,  # spawns mounted stdio servers on startup, kills them on shutdown
    )
    mounts.attach(server)

    device.register(server, cfg, mounts)
    shell.register(server, cfg)
    fs.register(server, cfg)
    job_manager = jobs.register(server, cfg)
    skills.register(server, cfg, job_manager)

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse(
            {"ok": True, "deviceName": cfg.resolved_device_name(), "version": __version__}
        )

    _register_shots_route(server, cfg)

    if provider is not None:
        register_approval_page(server, provider, cfg.pathSecret)

    return server


_SHOT_MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
_SHOT_NAME_MAX = 128
SHOT_RETENTION_SECONDS = 7 * 24 * 3600  # opportunistic sweep on each served request


def _register_shots_route(server: MCPServer, cfg: Config) -> None:
    """Serve ~/.device-gateway/shots/ images over plain HTTP (no OAuth).

    Lets agents turn a screenshot into a viewable link even when their MCP bridge
    drops image content (e.g. Gemini's): write the file via gui.* screenshot_out_file
    and reference <mcp-origin>/shots/<name> on the same origin as the MCP endpoint.
    The dark pathSecret plus an unguessable file name are the capability; only flat
    image files are served, no traversal.
    """

    @server.custom_route(f"/{cfg.pathSecret}/shots/{{name}}", methods=["GET"])
    async def shot(request: Request) -> Response:
        name = request.path_params["name"]
        suffix = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
        if (
            not name
            or len(name) > _SHOT_NAME_MAX
            or suffix not in _SHOT_MEDIA
            or "/" in name
            or name.startswith(".")
        ):
            return Response("invalid shot name", status_code=400)
        root = paths.shots_dir()
        candidate = (root / name).resolve()
        if not candidate.is_relative_to(root.resolve()) or not candidate.is_file():
            return Response("not found", status_code=404)
        _sweep_shots(root)
        return Response(
            candidate.read_bytes(),
            media_type=_SHOT_MEDIA[suffix],
            headers={"Cache-Control": "no-store"},
        )


def _sweep_shots(root: Path) -> None:
    """Delete shot files older than SHOT_RETENTION_SECONDS; never raises."""
    try:
        cutoff = time.time() - SHOT_RETENTION_SECONDS
        for f in root.iterdir():
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
    except OSError:
        pass


def build_asgi_app(cfg: Config) -> ASGIApp:
    """Streamable HTTP ASGI app: MCP at /<pathSecret>/mcp plus auth/healthz routes.

    DNS-rebinding protection is off: the gateway is reached through a replaceable
    HTTPS edge (cloudflared/Tailscale/frp) whose Host header is not the local one;
    the dark path + OAuth are the real defenses (DESIGN.md section 5.4).
    """
    from mcp.server.transport_security import TransportSecuritySettings

    server = build_server(cfg)
    app = server.streamable_http_app(
        streamable_http_path=f"/{cfg.pathSecret}/mcp",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    provider = server._auth_server_provider  # noqa: SLF001 - no public accessor in the SDK
    if provider is not None:
        _replace_revoke_route(app, provider)
    return app


def _replace_revoke_route(app: Starlette, provider: JsonOAuthProvider) -> None:
    """Swap the SDK /revoke route for a public-client-friendly one (RFC 7009).

    The SDK's RevocationRequest requires a `client_secret` field to be present,
    but public clients (DCR with token_endpoint_auth_method=none, which is what
    Gemini registers as) have none - Google's Linked-apps unbind would get a 400.
    """

    async def revoke(request: Request) -> Response:
        form = await request.form()
        client_id = form.get("client_id")
        token_str = form.get("token")
        if not isinstance(client_id, str) or not isinstance(token_str, str) or not token_str:
            return JSONResponse(
                {"error": "invalid_request", "error_description": "token and client_id required"},
                status_code=400,
            )
        client = await provider.get_client(client_id)
        if client is None:
            return JSONResponse({"error": "unauthorized_client"}, status_code=401)
        if client.client_secret:  # confidential client must prove the secret
            secret = form.get("client_secret")
            if not isinstance(secret, str) or not hmac.compare_digest(secret, client.client_secret):
                return JSONResponse({"error": "unauthorized_client"}, status_code=401)
        token = await provider.load_access_token(token_str)
        if token is None:
            token = await provider.load_refresh_token(client, token_str)
        # RFC 7009: unknown/foreign tokens still answer 200; only revoke our own.
        if token is not None and token.client_id == client_id:
            await provider.revoke_token(token)
        return Response(
            status_code=200,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    cors = CORSMiddleware(
        request_response(revoke),
        allow_origins="*",
        allow_methods=["POST", "OPTIONS"],
    )
    for i, route in enumerate(app.routes):  # starlette matches routes in list order
        if isinstance(route, Route) and route.path == "/revoke":
            app.routes[i] = Route("/revoke", endpoint=cors, methods=["POST", "OPTIONS"])
            break
