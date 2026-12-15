"""`dg` CLI: init / set-password / serve / status / doctor / install-launchd / uninstall-launchd."""

from __future__ import annotations

import copy
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import click
import httpx2 as httpx
import uvicorn
import uvicorn.config

from .. import __version__
from ..auth.provider import read_auth_file, write_auth_file
from ..core import paths
from ..core.config import ConfigError, config_json_schema, default_init_config, load_config
from ..core.db import GatewayDB
from ..guard.snapshots import SnapshotStore
from ..orchestration.adapters import template_binary
from ..orchestration.profiles import scan_profiles
from ..server.app import auth_enabled, build_asgi_app
from . import launchd


@click.group()
@click.version_option(__version__, prog_name="dg")
def main() -> None:
    """DeviceGateway: expose this Mac to Gemini as one MCP endpoint."""


@main.command()
@click.option("--dev", is_flag=True, help="Use ./.dev as DG_HOME (repo-local).")
def init(dev: bool) -> None:
    """Create DG_HOME with config.jsonc + schema + hashed auth.json. Idempotent."""
    if dev and not os.environ.get("DG_HOME"):
        os.environ["DG_HOME"] = str(Path.cwd() / ".dev")
    home = paths.dg_home()
    paths.ensure_dirs()
    click.echo(f"DG_HOME: {home}")
    paths.schema_file().write_text(json.dumps(config_json_schema(), indent=2), encoding="utf-8")
    click.echo(f"schema: {paths.schema_file()}")

    cfg_file = paths.config_file()
    if cfg_file.exists():
        click.echo(f"config: {cfg_file} exists, left untouched")
    else:
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        payload = default_init_config(secrets.token_urlsafe(12))
        cfg_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        click.echo(f"config: created {cfg_file}")

    auth_file = paths.auth_file()
    if auth_file.exists():
        click.echo(f"auth:   {auth_file} exists, Owner password unchanged")
    else:
        password = secrets.token_urlsafe(18)
        write_auth_file(auth_file, password)
        click.echo(f"auth:   created {auth_file} (0600, scrypt)")
        click.echo(f"        Owner password: {password}   (needed on the browser approval page)")

    load_config()
    click.echo("done.")


@main.command("set-password")
@click.option("--dev", is_flag=True, help="Use ./.dev as DG_HOME (repo-local).")
@click.option(
    "--generate",
    is_flag=True,
    help="Generate and print a new random Owner password.",
)
@click.option(
    "--stdin",
    "from_stdin",
    is_flag=True,
    help="Read new Owner password from stdin (first line).",
)
def set_password(dev: bool, generate: bool, from_stdin: bool) -> None:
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
        click.echo(f"        Owner password: {password}")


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
    label = f"DeviceGateway {cfg.deviceName!r}" if cfg.deviceName else "DeviceGateway"
    click.echo(f"{label} -> {base}/{cfg.pathSecret}/mcp")
    if not auth_enabled():
        click.echo("WARNING: DG_AUTH=disable - OAuth is OFF (debug only, never in production).")
    uvicorn.run(
        build_asgi_app(cfg),
        host=cfg.host,
        port=cfg.port,
        log_level="info",
        log_config=_uvicorn_log_config(),
    )


@main.command("install-launchd")
@click.option("--port", default=None, type=int, help="Append `--port N` to `dg serve`.")
def install_launchd(port: int | None) -> None:
    """Install the launchd agent that keeps `dg serve` running (KeepAlive)."""
    try:
        plist = launchd.install(port=port)
    except launchd.LaunchdError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"app:     {launchd.app_bundle_path()}")
    click.echo(f"plist:   {plist}\nloaded:  launchctl bootstrap gui/{os.getuid()} {launchd.LABEL}")
    click.echo(f"logs:    {launchd.logs_dir()}/dg-server.{{out,err}}.log")


@main.command("uninstall-launchd")
@click.option("--remove-app", is_flag=True, help="Also remove ~/Applications/DeviceGateway.app.")
def uninstall_launchd(remove_app: bool) -> None:
    """Boot out the agent and delete its plist. Idempotent."""
    removed = launchd.uninstall(remove_app=remove_app)
    click.echo("unloaded: launchctl bootout issued" if removed else "nothing loaded to remove")
    click.echo(f"plist:   {launchd.plist_path()} {'deleted' if removed else 'not present'}")
    if remove_app:
        click.echo(f"app:     {launchd.app_bundle_path()} removed if present")


@main.command()
@click.option("--timeout", default=3.0, type=float, help="HTTP timeout in seconds.")
def status(timeout: float) -> None:
    """Print local gateway status (/healthz) plus live mounts and jobs (loopback only)."""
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
    try:
        info = httpx.get(f"{base}/{cfg.pathSecret}/status", timeout=timeout).json()
    except Exception as exc:
        click.echo(f"status:  n/a ({type(exc).__name__}: {exc})")
        return
    if not info.get("ok"):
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
            apps_list = apps_obj.get("apps") if isinstance(apps_obj, dict) else None
            if isinstance(apps_list, list):
                apps_summary = f", {len(apps_list)} approved apps"
    except (OSError, ValueError):
        pass

    report("OK", f"mount.{prefix}", f"{cmd} (v{ver}, ChatGPT {app_ver}{apps_summary})")


@main.command()
def doctor() -> None:
    """Verify config, credentials, external CLIs (trash, mounts, agents), and gateway health."""
    errors = 0

    def report(level: str, label: str, detail: str) -> None:
        nonlocal errors
        if level == "FAIL":
            errors += 1
        pad = " " * max(1, 5 - len(level))
        click.echo(f"[{level}]{pad}{label}: {detail}")

    cfg, cfg_path = None, paths.config_file()
    try:
        cfg = load_config(cfg_path)
        msg = f"{cfg_path}" if cfg_path.exists() else f"{cfg_path} missing (defaults)"
        report("OK", "config", msg)
    except ConfigError as exc:
        report("FAIL", "config", str(exc))

    auth_path = paths.auth_file()
    if not auth_path.exists():
        report("WARN", "auth", f"{auth_path} missing (run `dg init`)")
    elif read_auth_file(auth_path) is None:
        report("FAIL", "auth", f"invalid or non-scrypt {auth_path}")
    else:
        mode = auth_path.stat().st_mode & 0o777
        report(
            "OK" if mode == 0o600 else "WARN",
            "auth",
            f"{auth_path} ({oct(mode)}, scrypt)",
        )

    if cfg is not None:
        if cfg.policy.rewriteRmToTrash:
            t = shutil.which("trash")
            report("OK" if t else "FAIL", "trash", t or "missing on PATH (`brew install trash`)")
        for prefix, m in cfg.mounts.items():
            if not m.enabled:
                report("OK", f"mount.{prefix}", "disabled")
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
        agents = [
            n
            for n, tmpl in sorted(cfg.resolved_agents().items())
            if shutil.which(template_binary(tmpl))
        ]
        report("OK" if agents else "WARN", "agents", ", ".join(agents) or "none found on PATH")
        profs = [p.name for p in scan_profiles(cfg)]
        if profs:
            report("OK", "profiles", ", ".join(profs))
        base = f"http://{cfg.host}:{cfg.port}"
        try:
            httpx.get(f"{base}/healthz", timeout=2.0).raise_for_status()
            report("OK", "server", f"running at {base}")
        except Exception:
            report("WARN", "server", f"not reachable at {base}")

    if errors:
        sys.exit(1)


@main.command()
@click.argument("snapshot_id", required=False, default="")
@click.option(
    "--path", "target_path", default="", help="Restore latest snapshot for this file path."
)
@click.option(
    "--list", "list_only", is_flag=True, help="List recent snapshots instead of restoring."
)
def undo(snapshot_id: str, target_path: str, list_only: bool) -> None:
    """List or restore reversible file snapshots captured before fs.write / fs.edit / rm."""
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
        res = SnapshotStore(db).restore(snapshot_id=snapshot_id, path=target_path)
        if not res.get("ok"):
            raise click.ClickException(str(res.get("error") or "restore failed"))
        click.echo(f"{res['action']}: {res['path']} ({res['snapshot_id']})")
    finally:
        db.close()


if __name__ == "__main__":
    main()
