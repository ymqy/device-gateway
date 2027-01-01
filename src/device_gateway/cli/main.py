"""Unified `dg` CLI: lifecycle, service & tunnel daemon, Web Console unlock, and snapshots."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import copy
import json
import os
import platform
import re
import secrets
import shutil
import ssl
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import click
import httpx2 as httpx
import json5
import uvicorn
import uvicorn.config

from .. import __version__
from ..auth import read_auth_file, write_auth_file
from ..core import config as paths
from ..core.config import ConfigError, config_json_schema, default_init_config, load_config
from ..core.db import HUB_LEASE_MODES, HUB_NODE_MODES, SAFETY_MODES, GatewayDB
from ..core.utils import atomic_write
from ..guard.snapshots import SnapshotStore
from ..orchestration.adapters import scan_profiles, template_binary
from ..server import auth_enabled, build_asgi_app
from ..tls import HotReloadSSLManager, TlsError, cert_expiry_info, ensure_certificate
from ..tunnel_health import PublicEdgeProber
from . import service

_TTL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _parse_ttl_seconds(raw: str) -> int:
    val = str(raw).strip().lower()
    if not val:
        raise click.BadParameter("duration must not be empty")
    m = re.fullmatch(r"(\d+)\s*([smhd]?)", val)
    if not m:
        raise click.BadParameter(f"invalid duration {raw!r} (examples: 900, 15m, 1h)")
    return int(m.group(1)) * _TTL_UNITS[m.group(2) or "s"]


def _parse_hub_target(raw_target: str, explicit_secret: str | None) -> tuple[str, str]:
    clean = raw_target.strip().rstrip("/")
    parsed = urlparse(clean if "://" in clean else f"https://{clean}")
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise click.ClickException(f"Invalid Hub URL {raw_target!r} (expected http(s)://host[/<pathSecret>]).")
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    segs = [s for s in parsed.path.split("/") if s]
    if explicit_secret and explicit_secret.strip():
        return base_url, explicit_secret.strip()
    if segs:
        return base_url, segs[0]
    raise click.ClickException(
        "Hub pathSecret missing: pass `https://<hub-domain>/<pathSecret>` "
        "or `--path-secret <secret>`."
    )


def _default_local_node_name() -> str:
    host = platform.node().split(".", 1)[0].strip().lower()
    clean = re.sub(r"[^a-z0-9_-]+", "-", host).strip("-_")
    return clean[:64] if clean else "node"


def _pbcopy(text: str) -> bool:
    pb = Path("/usr/bin/pbcopy")
    if sys.platform != "darwin" or not pb.is_file():
        return False
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        res = subprocess.run(  # noqa: S603
            [str(pb)],
            input=text,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    return False


def _open_target(target: str) -> bool:
    opener = Path("/usr/bin/open") if sys.platform == "darwin" else None
    cmd = [str(opener), target] if opener and opener.is_file() else None
    if cmd is None and (xdg := shutil.which("xdg-open")):
        cmd = [xdg, target]
    if cmd is None:
        return False
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        return subprocess.run(cmd, capture_output=True, timeout=10, check=False).returncode == 0  # noqa: S603
    return False


def _init_home(
    *,
    domain: str | None = None,
    token_raw: str | None = None,
    port: int | None = None,
    copy_password: bool = False,
) -> None:
    if migrated := paths.migrate_legacy_home():
        click.echo(f"migrated: ~/.device-gateway -> {migrated}")
    home = paths.dg_home()
    paths.ensure_dirs()
    click.echo(f"DG_HOME: {home}")
    paths.schema_file().write_text(json.dumps(config_json_schema(), indent=2), encoding="utf-8")
    click.echo(f"schema:  {paths.schema_file()}")

    cfg_file = paths.config_file()
    if cfg_file.exists():
        click.echo(f"config:  {cfg_file} exists, left untouched")
    else:
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        payload = default_init_config(secrets.token_urlsafe(12))
        atomic_write(cfg_file, json.dumps(payload, indent=2) + "\n", mode=0o600)
        click.echo(f"config:  created {cfg_file}")

    norm_host: str | None = None
    if domain:
        norm_host = _apply_domain_to_config(domain, port)
        click.echo(f"domain:  https://{norm_host} (updated {cfg_file})")

    auth_file = paths.auth_file()
    if auth_file.exists():
        click.echo(f"auth:    {auth_file} exists, Owner password unchanged")
    else:
        password = secrets.token_urlsafe(18)
        write_auth_file(auth_file, password)
        copied = " [copied to clipboard]" if (copy_password and _pbcopy(password)) else ""
        click.echo(f"auth:    created {auth_file} (0600, scrypt)")
        click.echo(f"         Owner password: {password}{copied}")

    cfg = load_config()
    if norm_host or (token_raw and token_raw.strip()):
        written = service.configure_tunnel_files(
            hostname=norm_host,
            token_raw=token_raw,
            local_host=cfg.host,
            local_port=port or cfg.port,
        )
        if tf := written.get("token_file"):
            click.echo(f"token:   {tf} (0600)")
        if cy := written.get("config_yml"):
            click.echo(f"tunnel:  {cy} ({norm_host} -> {cfg.host}:{port or cfg.port})")


def _apply_domain_to_config(domain: str, port: int | None) -> str:
    hostname = service.normalize_domain(domain)
    cfg_file = paths.config_file()
    raw_obj: dict[str, Any] = {}
    if cfg_file.is_file():
        loaded = json5.loads(cfg_file.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_obj = dict(loaded)
    else:
        raw_obj = default_init_config(secrets.token_urlsafe(12))
    raw_obj["publicBaseUrl"] = f"https://{hostname}"
    if not str(raw_obj.get("deviceName") or "").strip():
        raw_obj["deviceName"] = hostname.split(".", 1)[0]
    if port is not None:
        raw_obj["port"] = int(port)
    atomic_write(cfg_file, json.dumps(raw_obj, indent=2) + "\n", mode=0o600)
    return hostname


def _has_remote_public_url(cfg: Any) -> bool:
    if not cfg.publicBaseUrl or "://" not in cfg.publicBaseUrl:
        return False
    with contextlib.suppress(service.ServiceError):
        host = service.normalize_domain(cfg.publicBaseUrl)
        return host not in ("127.0.0.1", "localhost")
    return False


def _should_manage_tunnel(explicit: bool | None, *, cfg: Any | None = None) -> bool:
    if explicit is not None:
        return explicit
    if cfg is not None and getattr(cfg, "hub", None) is not None:
        return False
    if service.tunnel_service_file_path().is_file():
        return True
    if cfg is not None and _has_remote_public_url(cfg):
        return (
            service.tunnel_config_path().is_file()
            or service.resolve_tunnel_token_file() is not None
            or bool(service.resolve_tunnel_token())
        )
    return False


@click.group()
@click.version_option(__version__, prog_name="dg")
def main() -> None:
    """DeviceGateway: expose this Mac to Gemini as one MCP endpoint."""


@main.command()
@click.option("--dev", is_flag=True, help="Use ./.dev as DG_HOME (repo-local).")
@click.option(
    "--domain",
    default=None,
    help="Public domain (e.g. `mac.example.com`); writes publicBaseUrl & tunnel config.yml.",
)
@click.option(
    "--token-stdin",
    is_flag=True,
    help="Read Cloudflare Tunnel token from stdin (writes 0600 ~/.cloudflared/dg-tunnel.token).",
)
@click.option("--copy", "copy_pw", is_flag=True, help="Copy newly generated password to clipboard.")
def init(dev: bool, domain: str | None, token_stdin: bool, copy_pw: bool) -> None:
    """Configure DG_HOME (`config.jsonc` + `auth.json`) and optional Cloudflare tunnel files."""
    if dev and not os.environ.get("DG_HOME"):
        os.environ["DG_HOME"] = str(Path.cwd() / ".dev")
    tok_raw: str | None = None
    if token_stdin:
        tok_raw = sys.stdin.readline().strip()
    elif (
        domain
        and not dev
        and sys.stdin.isatty()
        and service.resolve_tunnel_token_file() is None
        and not service.resolve_tunnel_token()
    ):
        tok_raw = click.prompt(
            "Cloudflare Tunnel token (Enter to skip if already configured)",
            hide_input=True,
            default="",
            show_default=False,
        )
    try:
        _init_home(domain=domain, token_raw=tok_raw, copy_password=copy_pw)
    except service.ServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo("done. Start the service with `dg up` (or foreground `dg serve`).")


@main.command()
@click.option("--port", default=None, type=int, help="Override gateway listen port.")
@click.option(
    "--tunnel/--no-tunnel",
    default=None,
    help="Start or skip cloudflared tunnel (auto-detected from config by default).",
)
def up(port: int | None, tunnel: bool | None) -> None:
    """Start DeviceGateway (and configured tunnel) as background launchd service(s)."""
    paths.migrate_legacy_home()
    if not paths.config_file().is_file() or not paths.auth_file().is_file():
        raise click.ClickException(
            f"DG_HOME is not initialized ({paths.dg_home()}); run `dg init` first."
        )
    cfg = load_config()
    with_tunnel = _should_manage_tunnel(tunnel, cfg=cfg)
    retired_tunnel = False
    try:
        if (
            cfg.hub is not None
            and tunnel is None
            and service.tunnel_service_file_path().is_file()
        ):
            retired_tunnel = service.uninstall_tunnel_only()
        svc_file = service.install(port=port)
        tunnel_svc = service.install_tunnel() if with_tunnel else None
    except service.ServiceError as exc:
        raise click.ClickException(str(exc)) from exc

    eff_port = port or cfg.port
    local_base = f"http://{cfg.host}:{eff_port}"
    pub_base = (
        f"http://{cfg.host}:{eff_port}"
        if port and not cfg.publicBaseUrl
        else cfg.resolved_public_base_url()
    )
    if sys.platform == "darwin":
        click.echo(f"app:      {service.app_bundle_path()}")
    click.echo(f"gateway:  {svc_file} (KeepAlive)")
    if tunnel_svc is not None:
        click.echo(f"tunnel:   {tunnel_svc} (KeepAlive)")
    elif retired_tunnel:
        click.echo("tunnel:   retired local tunnel daemon (joined Hub outbound mode)")
    if cfg.hub is not None:
        click.echo(
            f"hub:      {cfg.hub.url}/{cfg.hub.pathSecret}/nodes/{cfg.hub.nodeName}/mcp"
            f"  [maxMode={cfg.hub.maxMode}]"
        )
    click.echo(f"endpoint: {pub_base}/{cfg.pathSecret}/mcp")
    click.echo(f"console:  {local_base}/{cfg.pathSecret}/audit  (run `dg open` for instant login)")
    click.echo(f"logs:     {service.logs_dir()}")


@main.command()
@click.option(
    "--tunnel/--no-tunnel",
    default=None,
    help="Also stop tunnel LaunchAgent (auto-detected when installed).",
)
def down(tunnel: bool | None) -> None:
    """Stop running launchd service(s) without deleting configuration."""
    inc_tn = _should_manage_tunnel(tunnel)
    try:
        res = service.stop(include_tunnel=inc_tn)
    except service.ServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    gw_state = "stopped" if res.get(service.LABEL) else "not running"
    click.echo(f"gateway: {gw_state} ({service.LABEL})")
    if inc_tn:
        tn_state = "stopped" if res.get(service.TUNNEL_LABEL) else "not running"
        click.echo(f"tunnel:  {tn_state} ({service.TUNNEL_LABEL})")


@main.command()
@click.option(
    "--tunnel/--no-tunnel",
    default=None,
    help="Also restart tunnel LaunchAgent (auto-detected when installed).",
)
def restart(tunnel: bool | None) -> None:
    """Restart running launchd service(s) via kickstart."""
    inc_tn = _should_manage_tunnel(tunnel)
    try:
        restarted = service.restart(include_tunnel=inc_tn)
    except service.ServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    for label in restarted:
        click.echo(f"restarted: {label}")


@main.command()
@click.option("--remove-app", is_flag=True, help="Also remove the libexec TCC helper bundle.")
@click.option(
    "--tunnel/--no-tunnel",
    default=None,
    help="Also remove tunnel LaunchAgent plist (auto-detected when installed).",
)
def uninstall(remove_app: bool, tunnel: bool | None) -> None:
    """Unload LaunchAgent(s) and remove plist(s) (keeps DG_HOME config & audit data)."""
    inc_tn = _should_manage_tunnel(tunnel)
    try:
        removed = service.uninstall(remove_app=remove_app, include_tunnel=inc_tn)
    except service.ServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo("unloaded: service disabled" if removed else "nothing loaded to remove")
    click.echo(
        f"service: {service.service_file_path()} {'removed' if removed else 'not present'}"
    )
    if inc_tn:
        click.echo(f"tunnel:  {service.tunnel_service_file_path()} removed if present")
    if remove_app and sys.platform == "darwin":
        click.echo(f"app:     {service.app_bundle_path()} removed if present")


@main.command("install-launchd", hidden=True)
@click.option("--port", default=None, type=int, help="Append `--port N` to `dg serve`.")
def install_launchd(port: int | None) -> None:
    """Alias for `dg up` (gateway LaunchAgent installation)."""
    try:
        plist = service.install(port=port)
    except service.ServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"app:     {service.app_bundle_path()}")
    click.echo(f"plist:   {plist}\nloaded:  launchctl bootstrap gui/{os.getuid()} {service.LABEL}")
    click.echo(f"logs:    {service.logs_dir()}/dg-server.{{out,err}}.log")


@main.command("uninstall-launchd", hidden=True)
@click.option("--remove-app", is_flag=True, help="Also remove the libexec TCC helper bundle.")
def uninstall_launchd(remove_app: bool) -> None:
    """Alias for `dg uninstall`."""
    removed = service.uninstall(remove_app=remove_app)
    click.echo("unloaded: launchctl bootout issued" if removed else "nothing loaded to remove")
    click.echo(f"plist:   {service.plist_path()} {'deleted' if removed else 'not present'}")
    if remove_app:
        click.echo(f"app:     {service.app_bundle_path()} removed if present")


@main.command("set-password")
@click.option("--dev", is_flag=True, help="Use ./.dev as DG_HOME (repo-local).")
@click.option("--generate", is_flag=True, help="Generate and print a new random Owner password.")
@click.option("--stdin", "from_stdin", is_flag=True, help="Read password from stdin (first line).")
@click.option("--copy", "copy_pw", is_flag=True, help="Copy generated password to clipboard.")
def set_password(dev: bool, generate: bool, from_stdin: bool, copy_pw: bool) -> None:
    """Set or rotate the Owner password in auth.json (effective immediately)."""
    if dev and not os.environ.get("DG_HOME"):
        os.environ["DG_HOME"] = str(Path.cwd() / ".dev")
    if generate and from_stdin:
        raise click.ClickException("Use either --generate or --stdin, not both.")

    if generate:
        password = secrets.token_urlsafe(18)
    elif from_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = click.prompt(
            "New Owner password",
            hide_input=True,
            confirmation_prompt="Repeat password",
            default="",
            show_default=False,
        )

    if not password:
        raise click.ClickException("Owner password must not be empty.")

    auth_path = paths.auth_file()
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    write_auth_file(auth_path, password)
    click.echo(f"auth:   updated {auth_path} (0600, scrypt; live immediately)")
    if generate:
        copied = " [copied to clipboard]" if (copy_pw and _pbcopy(password)) else ""
        click.echo(f"        Owner password: {password}{copied}")


def _uvicorn_log_config() -> dict[str, Any]:
    cfg = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    datefmt = "%Y-%m-%d %H:%M:%S%z"
    cfg["formatters"]["default"]["fmt"] = "%(asctime)s %(levelprefix)s %(message)s"
    cfg["formatters"]["default"]["datefmt"] = datefmt
    cfg["formatters"]["access"]["fmt"] = (
        '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'
    )
    cfg["formatters"]["access"]["datefmt"] = datefmt
    cfg["root"] = {"handlers": ["default"], "level": "INFO"}
    return cfg


class _LifespanPassthroughApp:
    """Forwards HTTP/WebSocket traffic to `app` while letting the primary server own lifespan."""

    def __init__(self, app: Any):
        self._app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        else:
            await self._app(scope, receive, send)


async def _serve_dual_listeners(
    app: Any,
    *,
    host: str,
    http_port: int,
    tls_port: int,
    ssl_ctx: ssl.SSLContext,
    log_cfg: dict[str, Any],
) -> None:
    primary = uvicorn.Server(
        uvicorn.Config(app, host=host, port=http_port, log_level="info", log_config=log_cfg)
    )
    secondary_cfg = uvicorn.Config(
        _LifespanPassthroughApp(app),
        host=host,
        port=tls_port,
        log_level="info",
        log_config=log_cfg,
    )
    secondary_cfg.load()
    secondary_cfg.ssl = ssl_ctx
    secondary = uvicorn.Server(secondary_cfg)
    secondary.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    t1 = asyncio.create_task(primary.serve())
    t2 = asyncio.create_task(secondary.serve())
    done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
    primary.should_exit = True
    secondary.should_exit = True
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    for d in done:
        d.result()


@main.command()
@click.option("--host", default=None, help="Override config host (default 127.0.0.1).")
@click.option("--port", default=None, type=int, help="Override config port (default 7788).")
def serve(host: str | None, port: int | None) -> None:
    """Run the gateway in the foreground (Streamable HTTP MCP + OAuth + Web Console)."""
    cfg = load_config()
    if host:
        cfg.host = host
    if port:
        cfg.port = port
    base = cfg.resolved_public_base_url()
    label = f"DeviceGateway {cfg.deviceName!r}" if cfg.deviceName else "DeviceGateway"
    click.echo(f"{label} -> {base}/{cfg.pathSecret}/mcp")
    if cfg.console.url:
        plane = " (Tailnet-only)" if cfg.console.tailnetOnly else ""
        click.echo(f"Console -> {cfg.console.url}/{plane}")
    if not auth_enabled():
        click.echo("WARNING: DG_AUTH=disable - OAuth is OFF (debug only, never in production).")

    app = build_asgi_app(cfg)
    log_cfg = _uvicorn_log_config()
    cert_p, key_p = cfg.resolved_tls_cert_path(), cfg.resolved_tls_key_path()
    if cfg.console.tlsPort > 0 and cert_p.is_file() and key_p.is_file():
        ssl_mgr = HotReloadSSLManager(cert_p, key_p)
        asyncio.run(
            _serve_dual_listeners(
                app,
                host=cfg.host,
                http_port=cfg.port,
                tls_port=cfg.console.tlsPort,
                ssl_ctx=ssl_mgr.ssl_context,
                log_cfg=log_cfg,
            )
        )
        return

    uvicorn.run(
        app,
        host=cfg.host,
        port=cfg.port,
        log_level="info",
        log_config=log_cfg,
    )


@main.command()
@click.option("--timeout", default=3.0, type=float, help="HTTP timeout in seconds.")
@click.option("--public", "check_public", is_flag=True, help="Also probe publicBaseUrl/healthz.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def status(timeout: float, check_public: bool, as_json: bool) -> None:
    """Print local gateway health, safety mode, tunnel state, mounts, and active jobs."""
    cfg = load_config()
    base = f"http://{cfg.host}:{cfg.port}"
    tn = service.tunnel_status()
    try:
        resp = httpx.get(f"{base}/healthz", timeout=timeout)
        resp.raise_for_status()
        health = resp.json()
    except Exception as exc:
        if as_json:
            click.echo(
                json.dumps(
                    {"running": False, "base": base, "error": type(exc).__name__, "tunnel": tn}
                )
            )
        else:
            click.echo(f"gateway: NOT RUNNING at {base} ({type(exc).__name__})")
            click.echo("hint:    start it with `dg up` (daemon) or `dg serve` (foreground)")
        sys.exit(1)

    info: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        info = httpx.get(f"{base}/{cfg.pathSecret}/status", timeout=timeout).json()

    public_probe: dict[str, Any] | None = None
    if check_public:
        pub = cfg.resolved_public_base_url()
        try:
            probe_res = PublicEdgeProber(pub, timeout=max(timeout, 8.0)).probe()
            public_probe = {
                "url": probe_res.get("url") or f"{pub}/healthz",
                "ok": bool(probe_res.get("ok")),
                "code": probe_res.get("httpStatus"),
                "error": probe_res.get("error"),
                "cfRay": probe_res.get("cfRay"),
                "ip": probe_res.get("ip"),
            }
        except Exception as exc:
            public_probe = {"url": f"{pub}/healthz", "ok": False, "error": type(exc).__name__}

    tunnel_health = info.get("tunnelHealth") if isinstance(info, dict) else None
    safety_mode = info.get("safetyMode")
    if not safety_mode and paths.gateway_db().is_file():
        db = GatewayDB(paths.gateway_db())
        try:
            safety_mode = db.get_safety_mode()
        finally:
            db.close()
    safety_mode = safety_mode or "normal"

    if as_json:
        click.echo(
            json.dumps(
                {
                    "running": True,
                    "base": base,
                    "endpoint": f"{cfg.resolved_public_base_url()}/{cfg.pathSecret}/mcp",
                    "safetyMode": safety_mode,
                    "health": health,
                    "status": info,
                    "tunnel": tn,
                    "tunnelHealth": tunnel_health,
                    "publicProbe": public_probe,
                },
                indent=2,
            )
        )
        return

    click.echo(f"gateway: RUNNING     {base}  [mode={safety_mode}]")
    click.echo(f"device:  {health.get('deviceName')} (device-gateway {health.get('version')})")
    click.echo(f"endpoint: {cfg.resolved_public_base_url()}/{cfg.pathSecret}/mcp")
    tn_label = (
        "running"
        if tn["running"]
        else (
            "not needed (joined Hub)"
            if cfg.hub is not None
            else ("installed (stopped)" if tn["installed"] else "not installed")
        )
    )
    if isinstance(tunnel_health, dict) and tunnel_health.get("enabled"):
        th_state = str(tunnel_health.get("state") or "unknown")
        if th_state == "healthy":
            th_detail = tunnel_health.get("cfRay") or tunnel_health.get("ip") or ""
            tn_label = f"HEALTHY (public edge{', ' + th_detail if th_detail else ''})"
        elif th_state == "starting":
            tn_label = "starting (public probe pending)"
        else:
            th_err = tunnel_health.get("lastError") or th_state
            th_http = tunnel_health.get("httpStatus")
            code_suffix = f" HTTP {th_http}" if th_http and str(th_http) not in str(th_err) else ""
            th_restarts = int(tunnel_health.get("restarts") or 0)
            restart_suffix = f", auto-restarts={th_restarts}" if th_restarts else ""
            tn_label = f"{th_state.upper()}{code_suffix} ({th_err}){restart_suffix}"
    click.echo(f"tunnel:  {tn_label}")
    if hub_link := info.get("hubLink"):
        l_state = "CONNECTED" if hub_link.get("connected") else "RECONNECTING"
        click.echo(
            f"hub:     {l_state} -> {hub_link.get('hubUrl')}"
            f" (node={hub_link.get('nodeName')}, maxMode={hub_link.get('maxMode')})"
        )
    if hub_nodes := info.get("hubNodes"):
        on_list = [str(n["name"]) for n in hub_nodes if n.get("online")]
        all_list = [str(n["name"]) for n in hub_nodes]
        click.echo(
            f"nodes:   {len(on_list)}/{len(all_list)} online ({', '.join(all_list)})"
        )
    if public_probe is not None:
        err_or_code = public_probe.get("error") or public_probe.get("code")
        p_state = "OK" if public_probe.get("ok") else f"UNREACHABLE ({err_or_code})"
        click.echo(f"public:  {p_state}  {public_probe['url']}")
    if not info.get("ok"):
        if info:
            click.echo(f"status:  n/a ({info})")
        return
    click.echo(f"uptime:  {info['uptimeSeconds']}s, root disk used {info['disk']['usedPercent']}%")
    j = info.get("jobs") or {}
    click.echo(f"jobs:    running={j.get('running', 0)}, queued={j.get('queued', 0)}")
    if w := info.get("workflows"):
        click.echo(
            f"workflows: running={w.get('running', 0)}, completed={w.get('completed', 0)}"
        )
    if not (mounts := info.get("mounts") or []):
        click.echo("mounts:  none configured")
        return
    click.echo("mounts:")
    for m in mounts:
        cnt = int(m.get("toolCount") or 0)
        total = int(m.get("totalToolCount") or cnt)
        detail = f"{total} tools, {cnt} pinned" if total > cnt else f"{cnt} tools"
        click.echo(f"  {m['name']:<12} {m['status']} ({detail})")


def _doctor_check_lcu(cmd: str, prefix: str, report: Any) -> None:
    try:
        st = subprocess.run(  # noqa: S603
            [cmd, "status", "--json"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError as exc:
        report("FAIL", f"mount.{prefix}", f"{cmd} failed: {exc}")
        return
    if st.returncode != 0:
        detail = (st.stderr or st.stdout).strip() or f"exit {st.returncode}"
        report("FAIL", f"mount.{prefix}", f"{cmd} status failed: {detail}")
        return
    try:
        status_obj = json.loads(st.stdout)
    except ValueError:
        report("FAIL", f"mount.{prefix}", f"{cmd} status returned invalid JSON")
        return

    ver = str(status_obj.get("lcu_version") or "?")
    app_info = status_obj.get("app") if isinstance(status_obj.get("app"), dict) else {}
    app_path = str(app_info.get("path") or "")
    app_ver = str(app_info.get("version") or "?")
    if not app_path or not Path(app_path).exists():
        report("FAIL", f"mount.{prefix}", f"LCU v{ver} missing ChatGPT.app at {app_path or '?'}")
        return

    apps_summary = ""
    try:
        ap = subprocess.run(  # noqa: S603
            [cmd, "apps", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if ap.returncode == 0:
            apps_obj = json.loads(ap.stdout)
            apps_list = apps_obj.get("apps") if isinstance(apps_obj.get("apps"), list) else None
            if apps_list is not None:
                apps_summary = f", {len(apps_list)} approved apps"
    except (OSError, ValueError):
        pass

    report("OK", f"mount.{prefix}", f"{cmd} (v{ver}, ChatGPT {app_ver}{apps_summary})")


@main.command()
@click.option(
    "--grant",
    is_flag=True,
    help="Ensure DeviceGateway.app exists and trigger macOS Automation consent dialog.",
)
@click.option(
    "--open",
    "open_pane",
    type=click.Choice(sorted(service.PRIVACY_PANES)),
    default=None,
    help="Open a macOS System Settings -> Privacy & Security pane.",
)
def doctor(grant: bool, open_pane: str | None) -> None:
    """Verify config, credentials, CLIs, tunnel, TCC permissions, and gateway health."""
    if open_pane is not None:
        try:
            uri = service.open_privacy_pane(open_pane)
        except service.ServiceError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"opened: {open_pane} ({uri})")
        if not grant:
            return

    errors = 0

    def report(level: str, label: str, detail: str) -> None:
        nonlocal errors
        if level == "FAIL":
            errors += 1
        pad = " " * max(1, 5 - len(level))
        click.echo(f"[{level}]{pad}{label}: {detail}")

    if grant:
        try:
            perms = service.grant_tcc_permissions()
            summary = ", ".join(f"{k}={v}" for k, v in perms.items())
            report("OK", "tcc.grant", f"{service.app_bundle_path()} ({summary})")
        except service.ServiceError as exc:
            report("FAIL", "tcc.grant", str(exc))

    cfg, cfg_path = None, paths.config_file()
    try:
        cfg = load_config(cfg_path)
        msg = f"{cfg_path}" if cfg_path.exists() else f"{cfg_path} missing (defaults)"
        report("OK", "config", msg)
    except ConfigError as exc:
        report("FAIL", "config", str(exc))

    auth_path = paths.auth_file()
    if not auth_path.exists():
        report("WARN", "auth", f"{auth_path} missing (run `dg init` or `dg up`)")
    elif read_auth_file(auth_path) is None:
        report("FAIL", "auth", f"invalid or non-scrypt {auth_path}")
    else:
        mode = auth_path.stat().st_mode & 0o777
        report(
            "OK" if mode == 0o600 else "WARN",
            "auth",
            f"{auth_path} ({oct(mode)}, scrypt)",
        )

    rg_bin = shutil.which("rg")
    report("OK" if rg_bin else "WARN", "rg", rg_bin or "not found (fs.search uses Python fallback)")

    if cfg is not None:
        if cfg.policy.rewriteRmToTrash:
            t = shutil.which("trash") or (
                "/usr/bin/trash"
                if (not service.is_linux() and os.path.isfile("/usr/bin/trash"))
                else None
            )
            if t:
                report("OK", "trash", t)
            elif service.is_linux():
                report("OK", "trash", f"snapshot trash vault ({paths.snapshot_trash_dir()})")
            else:
                report("FAIL", "trash", "missing on PATH")
        for prefix, m in cfg.mounts.items():
            if not m.enabled:
                report("OK", f"mount.{prefix}", "disabled")
            elif m.is_remote:
                report("OK", f"mount.{prefix}", f"remote ({m.url.strip()})")
            else:
                expanded = os.path.expanduser(m.command)
                cmd = shutil.which(expanded) or (
                    expanded
                    if os.path.isfile(expanded) and os.access(expanded, os.X_OK)
                    else None
                )
                if not cmd:
                    report("FAIL", f"mount.{prefix}", f"not found: {m.command}")
                elif Path(cmd).name == "lcu":
                    _doctor_check_lcu(cmd, prefix, report)
                else:
                    report("OK", f"mount.{prefix}", cmd)
        for rname, rnode in cfg.remoteNodes.items():
            if not rnode.enabled:
                report("OK", f"remoteNode.{rname}", "disabled")
            else:
                extra = f" via {rnode.resolveIp.strip()}" if rnode.resolveIp.strip() else ""
                report("OK", f"remoteNode.{rname}", f"{rnode.url.strip()}{extra}")
        agents = [
            n
            for n, tmpl in sorted(cfg.resolved_agents().items())
            if shutil.which(template_binary(tmpl))
        ]
        report("OK" if agents else "WARN", "agents", ", ".join(agents) or "none found on PATH")
        profs = [p.name for p in scan_profiles(cfg)]
        if profs:
            report("OK", "profiles", ", ".join(profs))

        th: dict[str, Any] | None = None
        with contextlib.suppress(Exception):
            base_local = f"http://{cfg.host}:{cfg.port}"
            sr = httpx.get(f"{base_local}/{cfg.pathSecret}/status", timeout=2.0)
            if sr.status_code == 200:
                body = sr.json()
                if isinstance(body, dict) and isinstance(body.get("tunnelHealth"), dict):
                    th = body["tunnelHealth"]
        tn = service.tunnel_status()
        if isinstance(th, dict) and th.get("enabled"):
            th_state = str(th.get("state") or "unknown")
            if th_state == "healthy":
                th_detail = th.get("cfRay") or th.get("ip") or ""
                report(
                    "OK",
                    "tunnel",
                    f"public edge healthy{(' (' + str(th_detail) + ')') if th_detail else ''}",
                )
            elif th_state == "starting":
                report("WARN", "tunnel", "public edge probe pending")
            else:
                th_err = th.get("lastError") or th_state
                th_restarts = int(th.get("restarts") or 0)
                extra = f", auto-restarts={th_restarts}" if th_restarts else ""
                lvl = "FAIL" if th_state in ("unhealthy", "failed") else "WARN"
                report(lvl, "tunnel", f"PUBLIC UNREACHABLE [{th_state}] {th_err}{extra}")
        elif tn["running"]:
            report("OK", "tunnel", f"running ({tn['binary'] or 'cloudflared'})")
        elif tn["installed"]:
            cfg_note = tn["config"] if tn["configExists"] else "no ~/.cloudflared/config.yml"
            report("WARN", "tunnel", f"stopped ({tn['binary']}; {cfg_note})")
        else:
            report("WARN", "tunnel", "cloudflared not installed (optional for remote access)")

        if sys.platform == "darwin" and not grant:
            if service.app_executable_path().is_file():
                perms = service.probe_automation_permissions(("com.apple.finder",), prompt=False)
                finder_st = perms.get("com.apple.finder", "unknown")
                lvl = "OK" if finder_st == "authorized" else "WARN"
                hint = (
                    " (run `dg doctor --grant` or `dg doctor --open automation`)"
                    if finder_st in ("not_determined", "denied")
                    else ""
                )
                report(lvl, "tcc.automation", f"com.apple.finder={finder_st}{hint}")
            else:
                report("WARN", "tcc.app", "DeviceGateway.app not built yet (run `dg up`)")

        base = f"http://{cfg.host}:{cfg.port}"
        try:
            httpx.get(f"{base}/healthz", timeout=2.0).raise_for_status()
            report("OK", "server", f"running at {base}")
        except Exception:
            report("WARN", "server", f"not reachable at {base}")

    if errors:
        sys.exit(1)


@main.command()
@click.option("-f", "--follow", is_flag=True, help="Follow live log output (`tail -f`).")
@click.option("--tunnel", is_flag=True, help="Show cloudflared tunnel logs instead.")
@click.option("--all", "show_all", is_flag=True, help="Show both gateway and tunnel logs.")
@click.option("-n", "--lines", default=80, type=int, help="Number of tail lines to display.")
def logs(follow: bool, tunnel: bool, show_all: bool, lines: int) -> None:
    """View or follow gateway and cloudflared tunnel logs."""
    ldir = service.logs_dir()
    names: list[str] = []
    if show_all or not tunnel:
        names.extend(["dg-server.out.log", "dg-server.err.log"])
    if show_all or tunnel:
        names.extend(["dg-tunnel.out.log", "dg-tunnel.err.log"])
    files = [ldir / name for name in names if (ldir / name).is_file()]
    if not files:
        click.echo(f"no log files found in {ldir}")
        return
    if follow:
        tail_bin = shutil.which("tail") or "/usr/bin/tail"
        with contextlib.suppress(KeyboardInterrupt):
            subprocess.run(  # noqa: S603
                [tail_bin, "-n", str(max(1, lines)), "-f", *(str(f) for f in files)],
                check=False,
            )
        return
    for idx, fpath in enumerate(files):
        if len(files) > 1:
            if idx:
                click.echo("")
            click.echo(f"==> {fpath} <==")
        with fpath.open("r", encoding="utf-8", errors="replace") as fh:
            tail_lines = collections.deque(fh, maxlen=max(1, lines))
        for ln in tail_lines:
            click.echo(ln, nl=False)


@main.command("open")
@click.option("--home", "open_home", is_flag=True, help="Reveal DG_HOME directory in Finder.")
@click.option("--copy-url", is_flag=True, help="Copy the public MCP endpoint URL to clipboard.")
@click.option("--no-browser", is_flag=True, help="Print one-time unlock URL without opening it.")
def open_cmd(open_home: bool, copy_url: bool, no_browser: bool) -> None:
    """Open the Web Console with instant passwordless local unlock (or DG_HOME / MCP URL)."""
    if open_home:
        home = paths.dg_home()
        paths.ensure_dirs()
        opened = False if no_browser else _open_target(str(home))
        suffix = " (opened)" if opened else ""
        click.echo(f"{home}{suffix}")
        return

    cfg = load_config()
    if copy_url:
        mcp_url = f"{cfg.resolved_public_base_url()}/{cfg.pathSecret}/mcp"
        copied = " [copied to clipboard]" if _pbcopy(mcp_url) else ""
        click.echo(f"{mcp_url}{copied}")
        return

    paths.ensure_dirs()
    db = GatewayDB(paths.gateway_db())
    try:
        issued = db.issue_pairing_code(ttl_seconds=60)
    finally:
        db.close()
    code = str(issued["code"])
    if cfg.console.url:
        console_base = cfg.console.url.rstrip("/")
        unlock_url = f"{console_base}/?unlock={code}"
        shown_url = f"{console_base}/"
    else:
        unlock_url = f"http://{cfg.host}:{cfg.port}/{cfg.pathSecret}/audit?unlock={code}"
        shown_url = f"http://{cfg.host}:{cfg.port}/{cfg.pathSecret}/audit"
    if no_browser or not _open_target(unlock_url):
        click.echo(unlock_url)
    else:
        click.echo(f"opened Web Console: {shown_url}")


@main.command()
@click.option("--console", is_flag=True, help="Print Web Console URL instead of MCP endpoint URL.")
@click.option("--copy", "copy_clip", is_flag=True, help="Copy the URL to macOS clipboard.")
def url(console: bool, copy_clip: bool) -> None:
    """Print (and optionally copy) the MCP endpoint URL or Web Console URL."""
    cfg = load_config()
    if console:
        target = (
            f"{cfg.console.url.rstrip('/')}/"
            if cfg.console.url
            else f"{cfg.resolved_public_base_url()}/{cfg.pathSecret}/audit"
        )
    else:
        target = f"{cfg.resolved_public_base_url()}/{cfg.pathSecret}/mcp"
    copied = " [copied to clipboard]" if (copy_clip and _pbcopy(target)) else ""
    click.echo(f"{target}{copied}")


@main.command()
@click.option("--ttl", default=90, type=int, help="One-time pairing code lifetime in seconds.")
@click.option("--copy", "copy_clip", is_flag=True, help="Copy pairing code to macOS clipboard.")
def pair(ttl: int, copy_clip: bool) -> None:
    """Issue a short-lived one-time pairing code (`XXXX-XXXX`) for `/approve` or `/audit` login."""
    cfg = load_config()
    paths.ensure_dirs()
    eff_ttl = max(15, min(ttl, 600))
    db = GatewayDB(paths.gateway_db())
    try:
        issued = db.issue_pairing_code(ttl_seconds=eff_ttl)
    finally:
        db.close()
    code = str(issued["code"])
    copied = " [copied to clipboard]" if (copy_clip and _pbcopy(code)) else ""
    click.echo(f"pairing code: {code}{copied}  (expires in {eff_ttl}s, single-use)")
    click.echo(f"console:      {cfg.resolved_public_base_url()}/{cfg.pathSecret}/audit")


@main.command()
@click.argument("target_mode", required=False, type=click.Choice(list(SAFETY_MODES)))
def mode(target_mode: str | None) -> None:
    """Get or set global gateway safety mode (`normal`, `read_only`, `paused`)."""
    paths.ensure_dirs()
    db = GatewayDB(paths.gateway_db())
    try:
        if target_mode is None:
            click.echo(db.get_safety_mode())
            return
        updated = db.set_safety_mode(target_mode)
        click.echo(f"safety mode: {updated} (effective immediately)")
    finally:
        db.close()


@main.command()
@click.argument("snapshot_id", required=False, default="")
@click.option("--path", "target_path", default="", help="Target latest snapshot for this path.")
@click.option("--list", "list_only", is_flag=True, help="List recent snapshots without restoring.")
@click.option("--diff", "show_diff", is_flag=True, help="Show unified diff against current file.")
def undo(snapshot_id: str, target_path: str, list_only: bool, show_diff: bool) -> None:
    """List, diff, or restore reversible file snapshots captured before fs.write / fs.edit / rm."""
    paths.ensure_dirs()
    db = GatewayDB(paths.gateway_db())
    try:
        if list_only or (not snapshot_id and not target_path):
            rows = db.recent_snapshots(25)
            if not rows:
                click.echo("no snapshots recorded yet.")
                return
            for r in rows:
                state = "restored" if r.get("restored_at") is not None else "pending"
                click.echo(f"{r['id']}  {r['op']:<8}  {state:<8}  {r['path']}")
            return
        store = SnapshotStore(db)
        if show_diff:
            dres = store.diff(snapshot_id=snapshot_id, path=target_path)
            if not dres.get("ok"):
                raise click.ClickException(str(dres.get("error") or "diff failed"))
            diff_text = str(dres.get("diff") or "")
            click.echo(diff_text.rstrip("\n") if diff_text else "(no differences)")
            return
        res = store.restore(snapshot_id=snapshot_id, path=target_path)
        if not res.get("ok"):
            raise click.ClickException(str(res.get("error") or "restore failed"))
        click.echo(f"{res['action']}: {res['path']} ({res['snapshot_id']})")
    finally:
        db.close()


@main.command()
@click.argument("hub_target")
@click.option(
    "--name",
    "node_name",
    default=None,
    help="Node identifier registered on Hub (defaults to deviceName or hostname).",
)
@click.option(
    "--token",
    "enroll_token",
    default=None,
    help="One-time `dg node token` enrollment code.",
)
@click.option("--token-stdin", is_flag=True, help="Read one-time enrollment code from stdin.")
@click.option(
    "--path-secret",
    default=None,
    help="Hub pathSecret (optional when included in HUB_TARGET URL path).",
)
@click.option(
    "--max-mode",
    type=click.Choice(["normal", "read_only", "paused"]),
    default="normal",
    show_default=True,
    help="Local permission ceiling enforced by this node (Hub cannot override).",
)
@click.option("--dev", is_flag=True, help="Use ./.dev as DG_HOME (repo-local).")
def join(
    hub_target: str,
    node_name: str | None,
    enroll_token: str | None,
    token_stdin: bool,
    path_secret: str | None,
    max_mode: str,
    dev: bool,
) -> None:
    """Enroll this machine into a unified-domain Hub (`config.jsonc` only; run `dg up` next)."""
    if dev and not os.environ.get("DG_HOME"):
        os.environ["DG_HOME"] = str(Path.cwd() / ".dev")
    if enroll_token and token_stdin:
        raise click.ClickException("Use either --token or --token-stdin, not both.")

    hub_base_url, hub_secret = _parse_hub_target(hub_target, path_secret)

    if not paths.config_file().is_file() or not paths.auth_file().is_file():
        _init_home()
    else:
        paths.ensure_dirs()

    cfg_file = paths.config_file()
    raw_obj: dict[str, Any] = {}
    if cfg_file.is_file():
        loaded = json5.loads(cfg_file.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_obj = dict(loaded)

    resolved_name = (
        (node_name or "").strip()
        or str(raw_obj.get("deviceName") or "").strip()
        or _default_local_node_name()
    )
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", resolved_name):
        raise click.ClickException(
            f"Invalid node name {resolved_name!r}; expected [A-Za-z0-9][A-Za-z0-9_-]*."
        )

    code = enroll_token or ""
    if token_stdin:
        code = sys.stdin.readline().strip()
    elif not code and sys.stdin.isatty():
        code = click.prompt("Hub enrollment code (`dg node token`)", hide_input=True).strip()
    if not code:
        raise click.ClickException(
            "Enrollment code is required (`--token <code>` or `--token-stdin`)."
        )

    enroll_url = f"{hub_base_url}/{hub_secret}/nodes/enroll"
    req_body = {
        "code": code,
        "node_name": resolved_name,
        "meta": {
            "platform": "macOS" if platform.system() == "Darwin" else platform.system(),
            "arch": platform.machine(),
            "version": __version__,
            "max_mode": max_mode,
        },
    }
    try:
        resp = httpx.post(enroll_url, json=req_body, timeout=15.0)
    except Exception as exc:
        raise click.ClickException(
            f"Failed to reach Hub at {hub_base_url}: {type(exc).__name__}: {exc}"
        ) from exc

    try:
        data = resp.json()
    except ValueError as exc:
        raise click.ClickException(
            f"Hub returned HTTP {resp.status_code} (non-JSON); check Hub URL and pathSecret."
        ) from exc

    if resp.status_code != 200 or not isinstance(data, dict) or not data.get("ok"):
        err_msg = data.get("error") if isinstance(data, dict) else None
        raise click.ClickException(
            str(err_msg or f"Hub enrollment failed (HTTP {resp.status_code}).")
        )

    node_token = str(data.get("node_token") or "")
    hub_mode = str(data.get("hub_mode") or "read_only")
    if len(node_token) < 16:
        raise click.ClickException("Hub returned an invalid node token.")

    if not str(raw_obj.get("deviceName") or "").strip():
        raw_obj["deviceName"] = resolved_name
    raw_obj["hub"] = {
        "url": hub_base_url,
        "pathSecret": hub_secret,
        "nodeName": resolved_name,
        "nodeToken": node_token,
        "maxMode": max_mode,
    }
    atomic_write(cfg_file, json.dumps(raw_obj, indent=2) + "\n", mode=0o600)

    click.echo(
        f"enrolled: {resolved_name} -> {hub_base_url} "
        f"(hubMode={hub_mode}, maxMode={max_mode})"
    )
    click.echo(f"config:   updated {cfg_file} (0600)")
    click.echo(f"isolated: {hub_base_url}/{hub_secret}/nodes/{resolved_name}/mcp")
    click.echo("done. Start or apply the outbound worker link with `dg up`.")


@main.command()
def leave() -> None:
    """Disconnect this machine's config from a Hub (`hub` block removed from `config.jsonc`)."""
    cfg_file = paths.config_file()
    if not cfg_file.is_file():
        click.echo(f"config not found: {cfg_file}")
        return
    loaded = json5.loads(cfg_file.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict) or "hub" not in loaded:
        click.echo("this gateway is not joined to a Hub.")
        return
    raw_obj = dict(loaded)
    prev = raw_obj.pop("hub", None)
    atomic_write(cfg_file, json.dumps(raw_obj, indent=2) + "\n", mode=0o600)
    prev_url = prev.get("url") if isinstance(prev, dict) else "Hub"
    click.echo(f"left Hub ({prev_url}); updated {cfg_file}. Run `dg restart` to apply.")


@main.group("node")
def node_group() -> None:
    """Manage fleet worker nodes, enrollment tokens, Hub modes, and time-bounded unlock leases."""


@node_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def node_list(as_json: bool) -> None:
    """List enrolled worker nodes, online status, Hub mode, leases, and isolated endpoints."""
    cfg = load_config()
    paths.ensure_dirs()
    live_by_name: dict[str, dict[str, Any]] = {}
    local_base = f"http://{cfg.host}:{cfg.port}"
    with contextlib.suppress(Exception):
        st = httpx.get(f"{local_base}/{cfg.pathSecret}/status", timeout=2.0).json()
        if isinstance(st, dict) and isinstance(st.get("hubNodes"), list):
            for item in st["hubNodes"]:
                if isinstance(item, dict) and item.get("name"):
                    live_by_name[str(item["name"])] = item

    db = GatewayDB(paths.gateway_db())
    try:
        rows = db.list_hub_nodes()
    finally:
        db.close()

    merged: list[dict[str, Any]] = []
    pub = cfg.resolved_public_base_url()
    for r in rows:
        name = str(r["name"])
        live = live_by_name.get(name, {})
        meta = r.get("meta") if isinstance(r.get("meta"), dict) else {}
        entry = {
            **r,
            "online": bool(live.get("online", False)),
            "max_mode": str(live.get("max_mode") or meta.get("max_mode") or "normal"),
            "tool_count": int(live.get("tool_count") or meta.get("tool_count") or 0),
            "endpoint": f"{pub}/{cfg.pathSecret}/nodes/{name}/mcp",
        }
        merged.append(entry)

    if as_json:
        click.echo(json.dumps(merged, indent=2))
        return

    if not merged:
        click.echo("no worker nodes enrolled yet (issue one with `dg node token --name <node>`).")
        return

    for item in merged:
        st_lbl = "ONLINE " if item["online"] else "offline"
        mode_lbl = str(item["effective_mode"])
        if item.get("lease_active"):
            rem = int(item.get("lease_remaining_seconds") or 0)
            mode_lbl = f"{mode_lbl} (lease {rem}s, base={item['hub_mode']})"
        click.echo(
            f"{item['name']:<16} {st_lbl}  hub={mode_lbl:<26} "
            f"nodeMax={item['max_mode']:<10} tools={item['tool_count']:<3} "
            f"{item['endpoint']}"
        )


@node_group.command("token")
@click.option(
    "--name",
    "node_name",
    required=True,
    help="Node name to authorize (`[A-Za-z0-9_-]+`).",
)
@click.option(
    "--mode",
    "hub_mode",
    type=click.Choice(sorted(HUB_NODE_MODES)),
    default="read_only",
    show_default=True,
    help="Initial Hub access mode assigned to this node upon enrollment.",
)
@click.option(
    "--ttl",
    default="5m",
    show_default=True,
    help="Enrollment code lifetime (e.g. `300`, `5m`, `1h`).",
)
@click.option("--copy", "copy_clip", is_flag=True, help="Copy enrollment code to clipboard.")
def node_token(node_name: str, hub_mode: str, ttl: str, copy_clip: bool) -> None:
    """Issue a single-use enrollment token for `dg join` on a worker machine."""
    ttl_sec = _parse_ttl_seconds(ttl)
    cfg = load_config()
    paths.ensure_dirs()
    db = GatewayDB(paths.gateway_db())
    try:
        try:
            issued = db.issue_node_enrollment(
                node_name, hub_mode=hub_mode, ttl_seconds=ttl_sec
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        db.close()

    code = str(issued["code"])
    copied = " [copied to clipboard]" if (copy_clip and _pbcopy(code)) else ""
    hub_target = f"{cfg.resolved_public_base_url()}/{cfg.pathSecret}"
    click.echo(
        f"enrollment code: {code}{copied}  "
        f"(node={issued['node_name']}, mode={hub_mode}, expires in {issued['ttl_seconds']}s)"
    )
    click.echo(f"run on worker:   dg join {hub_target} --name {issued['node_name']} --token {code}")


@node_group.command("mode")
@click.argument("node_name")
@click.argument("hub_mode", type=click.Choice(sorted(HUB_NODE_MODES)))
def node_mode(node_name: str, hub_mode: str) -> None:
    """Set a node's persistent Hub mode (`locked`, `read_only`, `normal`)."""
    paths.ensure_dirs()
    hub_self = load_config().resolved_node_name()
    db = GatewayDB(paths.gateway_db())
    try:
        if node_name.strip() == hub_self:
            updated = db.set_hub_self_mode(hub_mode)
        else:
            updated = db.set_hub_node_mode(node_name, hub_mode)
    finally:
        db.close()
    if updated is None:
        raise click.ClickException(f"Unknown node {node_name!r}.")
    click.echo(f"node {node_name}: hub_mode={updated['hub_mode']} (effective immediately)")


@node_group.command("unlock")
@click.argument("node_name")
@click.option(
    "--ttl",
    default="15m",
    show_default=True,
    help="Temporary lease duration (e.g. `15m`, `1h`, `900`).",
)
@click.option(
    "--mode",
    "lease_mode",
    type=click.Choice(sorted(HUB_LEASE_MODES)),
    default="normal",
    show_default=True,
    help="Temporary unlocked mode during lease.",
)
@click.option("--revoke", is_flag=True, help="Immediately revoke an active lease.")
def node_unlock(node_name: str, ttl: str, lease_mode: str, revoke: bool) -> None:
    """Grant (or `--revoke`) a time-bounded unlock lease on a `locked` / `read_only` node."""
    paths.ensure_dirs()
    hub_self = load_config().resolved_node_name()
    is_self = node_name.strip() == hub_self
    db = GatewayDB(paths.gateway_db())
    try:
        if revoke:
            if is_self:
                db.clear_hub_self_lease()
                base_m = str(db.get_hub_self_policy()["effective_mode"])
            else:
                if not db.clear_hub_node_lease(node_name):
                    raise click.ClickException(f"Unknown node {node_name!r}.")
                base_m = db.effective_hub_node_mode(node_name) or "locked"
            click.echo(f"node {node_name}: lease revoked (reverted to {base_m})")
            return
        ttl_sec = _parse_ttl_seconds(ttl)
        if is_self:
            updated = db.set_hub_self_lease(lease_mode=lease_mode, ttl_seconds=ttl_sec)
        else:
            updated = db.set_hub_node_lease(
                node_name, lease_mode=lease_mode, ttl_seconds=ttl_sec
            )
    finally:
        db.close()
    if updated is None:
        raise click.ClickException(f"Unknown node {node_name!r}.")
    click.echo(
        f"node {node_name}: unlocked as {lease_mode} for {updated['lease_remaining_seconds']}s "
        f"(auto-reverts to {updated['hub_mode']})"
    )


@node_group.command("lock")
@click.argument("node_name")
def node_lock(node_name: str) -> None:
    """Immediately lock a node on the Hub and clear any active lease."""
    paths.ensure_dirs()
    hub_self = load_config().resolved_node_name()
    db = GatewayDB(paths.gateway_db())
    try:
        if node_name.strip() == hub_self:
            updated = db.set_hub_self_mode("locked")
        else:
            updated = db.set_hub_node_mode(node_name, "locked")
    finally:
        db.close()
    if updated is None:
        raise click.ClickException(f"Unknown node {node_name!r}.")
    click.echo(f"node {node_name}: locked (effective immediately)")


@node_group.command("remove")
@click.argument("node_name")
def node_remove(node_name: str) -> None:
    """Remove an enrolled worker node from the Hub registry."""
    paths.ensure_dirs()
    db = GatewayDB(paths.gateway_db())
    try:
        deleted = db.delete_hub_node(node_name)
    finally:
        db.close()
    if not deleted:
        raise click.ClickException(f"Unknown node {node_name!r}.")
    click.echo(f"removed node: {node_name}")


@main.group("tls")
def tls_group() -> None:
    """Manage built-in ACME DNS-01 TLS certificates for the Tailscale-only Web Console."""


@tls_group.command("issue")
@click.option(
    "--domain",
    required=True,
    help="Console TLS domain (e.g. `dg.example.com` for single-domain Split-Horizon).",
)
@click.option(
    "--token-file",
    required=True,
    help="Path to 0600 file containing Cloudflare DNS API token.",
)
@click.option(
    "--port",
    "tls_port",
    default=7789,
    show_default=True,
    type=int,
    help="Local TLS port.",
)
@click.option(
    "--tailnet-only/--no-tailnet-only",
    default=True,
    show_default=True,
    help="Block public/Cloudflare access to Console and /approve.",
)
@click.option("--email", default="", help="Optional ACME contact email.")
def tls_issue(
    domain: str, token_file: str, tls_port: int, tailnet_only: bool, email: str
) -> None:
    """Issue/renew Let's Encrypt cert via Cloudflare DNS-01 and update `console` config."""
    clean_host = service.normalize_domain(domain)
    paths.ensure_dirs()
    cfg = load_config()
    try:
        res = ensure_certificate(
            domain=clean_host,
            cloudflare_token_file=token_file,
            cert_path=cfg.resolved_tls_cert_path(),
            key_path=cfg.resolved_tls_key_path(),
            email=email,
        )
    except TlsError as exc:
        raise click.ClickException(str(exc)) from exc

    cfg_file = paths.config_file()
    raw_obj: dict[str, Any] = {}
    if cfg_file.is_file():
        loaded = json5.loads(cfg_file.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_obj = dict(loaded)
    else:
        raw_obj = default_init_config(secrets.token_urlsafe(12))
    raw_obj["console"] = {
        "url": f"https://{clean_host}",
        "tailnetOnly": tailnet_only,
        "tlsPort": int(tls_port),
        "cloudflareTokenFile": token_file,
        **({"acmeEmail": email} if email else {}),
    }
    atomic_write(cfg_file, json.dumps(raw_obj, indent=2) + "\n", mode=0o600)
    action = "issued" if res.get("renewed") else "reused"
    click.echo(f"tls:     {action} {res['cert_path']} ({res.get('days_remaining')}d remaining)")
    click.echo(f"console: https://{clean_host}/ (tlsPort={tls_port}, tailnetOnly={tailnet_only})")


@tls_group.command("status")
def tls_status() -> None:
    """Print local Console TLS certificate validity and Console plane settings."""
    cfg = load_config()
    cert_p = cfg.resolved_tls_cert_path()
    info = cert_expiry_info(cert_p)
    click.echo(f"console.url:         {cfg.console.url or '(unset)'}")
    click.echo(f"console.tailnetOnly: {cfg.console.tailnetOnly}")
    click.echo(f"console.tlsPort:     {cfg.console.tlsPort}")
    if info is None:
        click.echo(f"certificate:         not present ({cert_p})")
        return
    click.echo(
        f"certificate:         {cert_p} (domains={info['domains']}, "
        f"{info['days_remaining']}d remaining)"
    )


if __name__ == "__main__":
    main()
