"""`dg` CLI: init / serve / status / install-launchd / uninstall-launchd (M4)."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import sys
import time
from pathlib import Path

import click
import httpx2 as httpx
import uvicorn

from . import __version__, launchd, paths
from .app import auth_enabled, build_asgi_app
from .config import load_config

_CONFIG_TEMPLATE = """{{
  // DeviceGateway configuration (JSONC: comments allowed). All fields optional.
  // Docs: docs/DESIGN.md + docs/DEVELOPMENT.md in the repository.
  "host": "127.0.0.1",
  "port": 7788,
  // Public HTTPS base URL of the edge/tunnel; all OAuth/MCP URLs are derived from it.
  "publicBaseUrl": "http://127.0.0.1:7788",
  // Dark-path prefix: the MCP endpoint is <publicBaseUrl>/{{pathSecret}}/mcp
  "pathSecret": "{path_secret}",
  "deviceName": "{device_name}",
  // Allowed roots for fs.* tools (M1), e.g. ["~/dev"]
  "roots": [],
  // job.* CLI templates (M2); built-in defaults opencode/codex/claude, override here.
  // A template is a shell command containing the {{prompt}} placeholder.
  "agents": {{ "opencode": "opencode run {{prompt}}", "codex": "codex exec {{prompt}}" }},
  // skill.list scan dirs (M2)
  "skillsDirs": ["~/.agents/skills"],
  // Async jobs (M2): max concurrently running agents, the rest queue FIFO
  "jobs": {{ "maxConcurrent": 2 }},
  // Mounted stdio MCP servers (M3): the gateway spawns each command as a long-lived
  // MCP client and exposes its tools as <prefix>.<tool>. "tools" is a whitelist
  // (empty/omitted = all tools); "enabled": false parks a mount. A crashed child
  // restarts automatically (backoff, cap 60s); while down its tools return
  // {{"ok": false, "error": "mount <prefix> is restarting", "hint": ...}}.
  "mounts": {{
    "gui": {{
      "command": "cua-driver",
      "args": ["mcp"],
      "tools": ["list_apps", "list_windows", "launch_app", "get_window_state",
                "get_desktop_state", "click", "type_text", "press_key", "scroll",
                "set_value", "run_steps", "kill_app"]
    }}
  }},
  // Shell policy (M1): extra deny regexes; rm is rewritten to trash unless disabled.
  "policy": {{ "deny": [], "rewriteRmToTrash": true }},
  // Audit: record full shell command text (default: word count only)
  "logging": {{ "shellCommands": false }}
}}
"""


@click.group()
@click.version_option(__version__, prog_name="dg")
def main() -> None:
    """DeviceGateway: expose this Mac to Gemini as one MCP endpoint."""


@main.command()
@click.option("--dev", is_flag=True, help="Use ./.dev as DG_HOME (repo-local).")
def init(dev: bool) -> None:
    """Create DG_HOME with config.jsonc + auth.json (random Owner password). Idempotent."""
    if dev and not os.environ.get("DG_HOME"):
        os.environ["DG_HOME"] = str(Path.cwd() / ".dev")
    home = paths.dg_home()
    paths.ensure_dirs()
    click.echo(f"DG_HOME: {home}")

    cfg_file = paths.config_file()
    if cfg_file.exists():
        click.echo(f"config: {cfg_file} exists, left untouched")
    else:
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            _CONFIG_TEMPLATE.format(
                path_secret=secrets.token_urlsafe(12),
                device_name=socket.gethostname().split(".")[0] or "mac",
            ),
            encoding="utf-8",
        )
        click.echo(f"config: created {cfg_file}")

    auth_file = paths.auth_file()
    if auth_file.exists():
        click.echo(f"auth:   {auth_file} exists, Owner password unchanged")
    else:
        password = secrets.token_urlsafe(18)
        auth_file.parent.mkdir(parents=True, exist_ok=True)
        auth_file.write_text(json.dumps({"owner_password": password}, indent=2), encoding="utf-8")
        os.chmod(auth_file, 0o600)
        click.echo(f"auth:   created {auth_file} (0600)")
        click.echo(f"        Owner password: {password}   (needed on the browser approval page)")

    # Validate what we just wrote so init fails loudly on a bad template.
    load_config()
    click.echo("done.")


@main.command()
@click.option("--host", default=None, help="Override config host (default 127.0.0.1).")
@click.option("--port", default=None, type=int, help="Override config port (default 7788).")
def serve(host: str | None, port: int | None) -> None:
    """Run the gateway (Streamable HTTP MCP + OAuth + healthz)."""
    cfg = load_config()
    if host:
        cfg.host = host
    if port:
        cfg.port = port
    base = cfg.resolved_public_base_url()
    click.echo(f"DeviceGateway '{cfg.resolved_device_name()}' -> {base}/{cfg.pathSecret}/mcp")
    if not auth_enabled():
        click.echo("WARNING: DG_AUTH=disable - OAuth is OFF (debug only, never in production).")
    uvicorn.run(build_asgi_app(cfg), host=cfg.host, port=cfg.port, log_level="info")


@main.command("install-launchd")
@click.option(
    "--port",
    default=None,
    type=int,
    help="Append `--port N` to `dg serve` in the plist (default: config port).",
)
def install_launchd(port: int | None) -> None:
    """Install the launchd agent that keeps `dg serve` running (KeepAlive).

    Writes ~/Library/LaunchAgents/io.local.devicegateway.plist and loads it
    with launchctl bootstrap. Idempotent: a previously loaded copy is booted out
    first. The tunnel is a separate LaunchAgent (io.local.dg-tunnel; see
    docs/DEPLOYMENT.md).
    """
    try:
        plist = launchd.install(port=port)
    except launchd.LaunchdError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"plist:   {plist}")
    click.echo(f"loaded:  launchctl bootstrap gui/{os.getuid()} {launchd.LABEL}")
    click.echo(f"logs:    {launchd.logs_dir()}/dg-server.{{out,err}}.log")
    click.echo("edge:    tunnel = separate LaunchAgent io.local.dg-tunnel (docs/DEPLOYMENT.md)")


@main.command("uninstall-launchd")
def uninstall_launchd() -> None:
    """Boot out the launchd agent and delete its plist. Idempotent."""
    removed = launchd.uninstall()
    click.echo("unloaded: launchctl bootout issued" if removed else "nothing loaded to remove")
    click.echo(f"plist:   {launchd.plist_path()} {'deleted' if removed else 'not present'}")


def _live_access_token() -> str | None:
    """Longest-lived unexpired access token in oauth.json, or None.

    `dg status` has no OAuth client of its own; reusing a still-valid token
    (Gemini refreshes roughly hourly) is the cheapest way to reach device.info.
    When none is live we degrade to healthz-only and say so.
    """
    try:
        data = json.loads(paths.oauth_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    now = time.time()
    best: dict[str, object] | None = None
    for entry in data.get("access", {}).values():
        if (
            isinstance(entry, dict)
            and entry.get("expires_at", 0) > now
            and (best is None or entry["expires_at"] > best["expires_at"])
        ):
            best = entry
    return str(best["token"]) if best else None


async def _fetch_device_info(base: str, path_secret: str, token: str | None) -> dict:
    """One-shot MCP tools/call device.info over Streamable HTTP (local endpoint)."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with (
        httpx.AsyncClient(headers=headers, timeout=15) as client,
        streamable_http_client(f"{base}/{path_secret}/mcp", http_client=client) as streams,
    ):
        read, write = streams
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("device.info", {})
            return json.loads(result.content[0].text)


@main.command()
@click.option("--timeout", default=3.0, type=float, help="HTTP timeout for /healthz (seconds).")
def status(timeout: float) -> None:
    """Print local gateway status (/healthz) plus mount statuses when reachable.

    Mount statuses come from device.info over an authenticated MCP call, which
    needs a Bearer token: we reuse the longest-lived unexpired access token in
    oauth.json (issued to Gemini). With no live token we print healthz-only and
    note it; with DG_AUTH=disable no token is needed.
    """
    cfg = load_config()
    base = f"http://{cfg.host}:{cfg.port}"
    try:
        resp = httpx.get(f"{base}/healthz", timeout=timeout)
        resp.raise_for_status()
        health = resp.json()
    except Exception as exc:
        click.echo(f"gateway: NOT RUNNING at {base} ({type(exc).__name__})")
        click.echo("hint:    start it with `dg serve`, or `dg install-launchd` to keep it alive")
        sys.exit(1)

    click.echo(f"gateway: RUNNING     {base}")
    click.echo(f"device:  {health.get('deviceName')} (device-gateway {health.get('version')})")
    click.echo(f"endpoint: {cfg.resolved_public_base_url()}/{cfg.pathSecret}/mcp")

    token: str | None = None
    if auth_enabled():
        token = _live_access_token()
        if token is None:
            click.echo("mounts:  n/a - device.info needs a Bearer token and oauth.json has no")
            click.echo("         unexpired access token right now (ask a connected client, or")
            click.echo("         run an OAuth flow within the last hour and retry)")
            return
    try:
        info = asyncio.run(_fetch_device_info(base, cfg.pathSecret, token))
    except Exception as exc:
        click.echo(f"mounts:  n/a - MCP device.info call failed: {type(exc).__name__}: {exc}")
        return
    if not info.get("ok"):
        click.echo(f"mounts:  n/a - device.info returned: {info}")
        return

    click.echo(f"uptime:  {info['uptimeSeconds']}s, root disk used {info['disk']['usedPercent']}%")
    mounts = info.get("mounts") or []
    if not mounts:
        click.echo("mounts:  none configured")
        return
    click.echo("mounts:")
    for m in mounts:
        click.echo(f"  {m['name']:<12} {m['status']} ({m['toolCount']} tools)")


if __name__ == "__main__":
    main()
