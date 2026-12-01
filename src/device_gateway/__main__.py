"""`dg` CLI: init / serve (M0). tunnel / install-launchd / client create come in M4."""

from __future__ import annotations

import json
import os
import secrets
import socket
from pathlib import Path

import click
import uvicorn

from . import __version__, paths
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


if __name__ == "__main__":
    main()
