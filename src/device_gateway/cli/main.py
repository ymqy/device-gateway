"""Unified `dg` CLI: lifecycle, service & tunnel daemon, Web Console unlock, and snapshots."""

from __future__ import annotations

import collections
import contextlib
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
import json5
import uvicorn
import uvicorn.config

from .. import __version__
from ..auth import read_auth_file, write_auth_file
from ..core import config as paths
from ..core.config import ConfigError, config_json_schema, default_init_config, load_config
from ..core.db import SAFETY_MODES, GatewayDB
from ..core.utils import atomic_write
from ..guard.snapshots import SnapshotStore
from ..orchestration.adapters import scan_profiles, template_binary
from ..server import auth_enabled, build_asgi_app
from . import service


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
    if service.tunnel_plist_path().is_file():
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
    try:
        plist = service.install(port=port)
        tunnel_plist = service.install_tunnel() if with_tunnel else None
    except service.ServiceError as exc:
        raise click.ClickException(str(exc)) from exc

    eff_port = port or cfg.port
    local_base = f"http://{cfg.host}:{eff_port}"
    pub_base = (
        f"http://{cfg.host}:{eff_port}"
        if port and not cfg.publicBaseUrl
        else cfg.resolved_public_base_url()
    )
    click.echo(f"app:      {service.app_bundle_path()}")
    click.echo(f"gateway:  {plist} (KeepAlive)")
    if tunnel_plist is not None:
        click.echo(f"tunnel:   {tunnel_plist} (KeepAlive)")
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
@click.option("--remove-app", is_flag=True, help="Also remove ~/Applications/DeviceGateway.app.")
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
    click.echo("unloaded: launchctl bootout issued" if removed else "nothing loaded to remove")
    click.echo(f"plist:   {service.plist_path()} {'removed' if removed else 'not present'}")
    if inc_tn:
        click.echo(f"tunnel:  {service.tunnel_plist_path()} removed if present")
    if remove_app:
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
@click.option("--remove-app", is_flag=True, help="Also remove ~/Applications/DeviceGateway.app.")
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
    if not auth_enabled():
        click.echo("WARNING: DG_AUTH=disable - OAuth is OFF (debug only, never in production).")
    uvicorn.run(
        build_asgi_app(cfg),
        host=cfg.host,
        port=cfg.port,
        log_level="info",
        log_config=_uvicorn_log_config(),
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
            pr = httpx.get(f"{pub}/healthz", timeout=timeout)
            public_probe = {
                "url": f"{pub}/healthz",
                "ok": pr.status_code == 200,
                "code": pr.status_code,
            }
        except Exception as exc:
            public_probe = {"url": f"{pub}/healthz", "ok": False, "error": type(exc).__name__}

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
        else ("installed (stopped)" if tn["installed"] else "not installed")
    )
    click.echo(f"tunnel:  {tn_label}")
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
                "/usr/bin/trash" if os.path.isfile("/usr/bin/trash") else None
            )
            report("OK" if t else "FAIL", "trash", t or "missing on PATH")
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

        tn = service.tunnel_status()
        if tn["running"]:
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
    unlock_url = f"http://{cfg.host}:{cfg.port}/{cfg.pathSecret}/audit?unlock={code}"
    if no_browser or not _open_target(unlock_url):
        click.echo(unlock_url)
    else:
        click.echo(f"opened Web Console: http://{cfg.host}:{cfg.port}/{cfg.pathSecret}/audit")


@main.command()
@click.option("--console", is_flag=True, help="Print Web Console URL instead of MCP endpoint URL.")
@click.option("--copy", "copy_clip", is_flag=True, help="Copy the URL to macOS clipboard.")
def url(console: bool, copy_clip: bool) -> None:
    """Print (and optionally copy) the MCP endpoint URL or Web Console URL."""
    cfg = load_config()
    suffix = "audit" if console else "mcp"
    target = f"{cfg.resolved_public_base_url()}/{cfg.pathSecret}/{suffix}"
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


if __name__ == "__main__":
    main()
