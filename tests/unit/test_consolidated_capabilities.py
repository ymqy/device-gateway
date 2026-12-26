"""Tests for consolidated CLI, Web Console, safety_mode, egress scrubbing, OCR, and Code Mode."""

from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

import httpx2 as httpx
import pytest
from click.testing import CliRunner

from device_gateway.cli import service
from device_gateway.cli.main import main
from device_gateway.core import config as paths
from device_gateway.core.config import Config, PolicyConfig
from device_gateway.core.db import GatewayDB
from device_gateway.guard import shell as shell_guard
from device_gateway.guard.snapshots import SnapshotStore
from device_gateway.mounts import MountManager
from device_gateway.orchestration.jobs import JobManager
from device_gateway.orchestration.workflows import WorkflowManager
from device_gateway.tools import fs
from device_gateway.tools.system import MAX_OUTPUT_BYTES, run_shell
from helpers import (
    FAKE_MCP_SERVER,
    PASSWORD,
    SECRET,
    call_tool_json,
    full_oauth_flow,
    mcp_session,
    oauth_approve,
    oauth_authorize,
    oauth_register,
    running_gateway,
)

FAKE_LAUNCHCTL = """#!/bin/sh
echo "launchctl $*" >> "$LAUNCHCTL_LOG"
exit 0
"""


@pytest.fixture
def fake_service_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("launchctl", FAKE_LAUNCHCTL),
        ("cloudflared", "#!/bin/sh\nexit 0\n"),
    ):
        f = bin_dir / name
        f.write_text(body, encoding="utf-8")
        f.chmod(0o755)
    home = tmp_path / "home"
    cf_dir = home / ".cloudflared"
    cf_dir.mkdir(parents=True)
    (cf_dir / "config.yml").write_text("tunnel: demo\n", encoding="utf-8")
    (cf_dir / "demo.token").write_text("cf-tunnel-tok-123\n", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("LAUNCHCTL_LOG", str(tmp_path / "launchctl.log"))
    monkeypatch.setenv("HOME", str(home))
    return tmp_path


def test_shell_path_guards_redirections_and_spillover(
    dg_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = tmp_path / "home"
    for sub in (".ssh", ".cloudflared", "Documents", "dev/proj/ro", "dev/proj/blocked"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    (home / ".ssh" / "id_ed25519").write_text("SECRET", encoding="utf-8")
    (home / ".cloudflared" / "demo.token").write_text("CF_SECRET", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))

    paths.ensure_dirs()
    db = GatewayDB(paths.gateway_db())
    try:
        db.upsert_path_rule(str((home / "dev" / "proj" / "ro").resolve()), "read")
        db.upsert_path_rule(str((home / "dev" / "proj" / "blocked").resolve()), "none")
    finally:
        db.close()

    pol = PolicyConfig()
    # Direct reads of Zone.SECRET or AccessLevel.NONE are denied statically
    assert shell_guard.evaluate("cat ~/.ssh/id_ed25519", pol).action == "deny"
    assert shell_guard.evaluate("head ~/.cloudflared/demo.token", pol).action == "deny"
    assert (
        shell_guard.evaluate(f"ls {home / 'dev' / 'proj' / 'blocked'}", pol).rule
        == "directory rule"
    )

    # Output redirections and `tee` into SECRET, RED, or READ-only directories are denied
    assert shell_guard.evaluate("echo hi > ~/.ssh/authorized_keys", pol).action == "deny"
    assert shell_guard.evaluate("echo hi >> ~/Documents/notes.txt", pol).rule == "red zone write"
    ro_target = home / "dev" / "proj" / "ro" / "out.txt"
    assert shell_guard.evaluate(f"echo hi > {ro_target}", pol).rule == "directory rule"
    assert shell_guard.evaluate(f"echo hi | tee {ro_target}", pol).rule == "directory rule"

    # Literal echo/printf text mentioning ~/.ssh (without redirection) and >300-char inline scripts
    assert shell_guard.evaluate('echo "See ~/.ssh/config example"', pol).action == "allow"
    long_inline = "x" * 350
    res_long = run_shell(
        Config(), f"python3 -c \"print(len('{long_inline}'))\"", cwd=str(home / "dev")
    )
    assert res_long["ok"] and res_long["stdout"].strip() == "350"

    # Large stdout spills full copy to DG_HOME/outputs/ while capping inline stdout
    big = run_shell(Config(), "python3 -c \"print('A' * 90000)\"", cwd=str(home / "dev"))
    assert big["ok"] and big["stdout_truncated"] is True
    assert len(big["stdout"].encode("utf-8")) == MAX_OUTPUT_BYTES
    spill = Path(big["full_output_path"])
    assert spill.is_file() and spill.stat().st_size >= 90000


def test_snapshot_diff_and_cli_undo_diff(
    dg_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ws = tmp_path / "ws"
    ws.mkdir()
    paths.ensure_dirs()
    db = GatewayDB(paths.gateway_db())
    store = SnapshotStore(db)
    cfg = Config(roots=[str(ws)])
    target = ws / "hello.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")

    ed = fs.fs_edit(cfg, str(target), "b = 2", "b = 99", snapshots=store)
    assert ed["ok"]
    diff_res = store.diff(snapshot_id=ed["snapshot_id"])
    assert diff_res["ok"]
    assert "-b = 2" in diff_res["diff"] and "+b = 99" in diff_res["diff"]
    db.close()

    cli_diff = CliRunner().invoke(main, ["undo", ed["snapshot_id"], "--diff"])
    assert cli_diff.exit_code == 0, cli_diff.output
    assert "-b = 2" in cli_diff.output and "+b = 99" in cli_diff.output


def test_unified_cli_lifecycle_tunnel_logs_mode_pair_and_url(
    dg_home: Path, fake_service_env: Path
):
    runner = CliRunner()

    # `dg up` before `dg init` fails fast (strict separation between configuration & runtime)
    uninit = runner.invoke(main, ["up"])
    assert uninit.exit_code != 0 and "dg init" in uninit.output

    # `dg init` configures DG_HOME without starting services; `dg up --tunnel` starts them
    legacy_app = fake_service_env / "home" / "Applications" / "DeviceGateway.app"
    legacy_app.mkdir(parents=True)
    assert runner.invoke(main, ["init"]).exit_code == 0
    res_up = runner.invoke(main, ["up", "--port", "7791", "--tunnel"])
    assert res_up.exit_code == 0, res_up.output
    assert not legacy_app.exists()
    assert service.app_bundle_path() == dg_home / "libexec" / "DeviceGateway.app"
    assert service.app_executable_path().is_file()
    assert service.plist_path().is_file()
    assert service.tunnel_plist_path().is_file()
    tn_pl = plistlib.loads(service.tunnel_plist_path().read_bytes())
    assert tn_pl["Label"] == service.TUNNEL_LABEL
    expected_tok_file = str(fake_service_env / "home" / ".cloudflared" / "demo.token")
    assert tn_pl["EnvironmentVariables"]["TUNNEL_TOKEN_FILE"] == expected_tok_file
    assert "cf-tunnel-tok-123" not in service.tunnel_plist_path().read_text(encoding="utf-8")

    # `dg restart` and `dg down` auto-detect the installed tunnel without needing `--tunnel`
    assert runner.invoke(main, ["restart"]).exit_code == 0
    assert runner.invoke(main, ["down"]).exit_code == 0

    # `dg mode`
    assert runner.invoke(main, ["mode"]).output.strip() == "normal"
    assert runner.invoke(main, ["mode", "read_only"]).exit_code == 0
    assert runner.invoke(main, ["mode"]).output.strip() == "read_only"
    assert runner.invoke(main, ["mode", "normal"]).exit_code == 0

    # `dg pair` & `dg url` & `dg open --no-browser`
    pair_res = runner.invoke(main, ["pair", "--ttl", "60"])
    assert pair_res.exit_code == 0
    m = re.search(r"pairing code:\s+([A-Z0-9]{4}-[A-Z0-9]{4})", pair_res.output)
    assert m is not None

    url_res = runner.invoke(main, ["url"])
    assert url_res.exit_code == 0 and "/mcp" in url_res.output
    url_con = runner.invoke(main, ["url", "--console"])
    assert url_con.exit_code == 0 and "/audit" in url_con.output

    open_res = runner.invoke(main, ["open", "--no-browser"])
    assert open_res.exit_code == 0 and "?unlock=" in open_res.output

    # `dg logs`
    ldir = service.logs_dir()
    ldir.mkdir(parents=True, exist_ok=True)
    (ldir / "dg-server.out.log").write_text("server-line-1\nserver-line-2\n", encoding="utf-8")
    (ldir / "dg-tunnel.out.log").write_text("tunnel-line-1\n", encoding="utf-8")
    logs_srv = runner.invoke(main, ["logs", "-n", "5"])
    assert "server-line-2" in logs_srv.output and "tunnel-line-1" not in logs_srv.output
    logs_tn = runner.invoke(main, ["logs", "--tunnel"])
    assert "tunnel-line-1" in logs_tn.output

    # `dg uninstall --tunnel --remove-app`
    assert runner.invoke(main, ["uninstall", "--tunnel", "--remove-app"]).exit_code == 0
    assert not service.plist_path().exists()
    assert not service.tunnel_plist_path().exists()
    assert not service.app_bundle_path().exists()


@pytest.mark.asyncio
async def test_code_mode_workflow_primitives_and_mode_guards(dg_home: Path, tmp_path: Path):
    ws = tmp_path / "code_ws"
    ws.mkdir()
    (ws / "alpha.txt").write_text("hello NEEDLE_42\n", encoding="utf-8")

    paths.ensure_dirs()
    cfg = Config(
        roots=[str(ws)],
        mounts={"fake": {"command": sys.executable, "args": [str(FAKE_MCP_SERVER)]}},
    )
    db = GatewayDB(paths.gateway_db())
    snaps = SnapshotStore(db)
    mounts = MountManager(cfg)
    await mounts.start()
    jm = JobManager(cfg, db=db)
    jm.start_worker()
    wm = WorkflowManager(cfg, db, jm, mounts=mounts, snapshots=snaps)
    try:
        # Wait briefly for fake stdio mount
        for _ in range(40):
            if any(m["status"] == "connected" for m in mounts.statuses()):
                break
            import asyncio

            await asyncio.sleep(0.1)

        script = """
listing = await fs_list(".", depth=1)
hits = await fs_search("NEEDLE_42", path=".")
read_before = await fs_read("alpha.txt")
w = await fs_write("beta.txt", "line1\\nline2\\n")
e = await fs_edit("beta.txt", "line2", "line2_edited")
read_after = await fs_read("beta.txt")
mc = await mount_call("fake.alpha", {"text": "cm-ok"})
return {
    "entries": len(listing["entries"]),
    "hits": hits["count"],
    "before": read_before["content"].strip(),
    "snap": e.get("snapshot_id", ""),
    "after": read_after["content"].strip(),
    "mount_echo": mc.get("echo"),
}
"""
        run_ok = await wm.run(
            script=script, cwd=str(ws), mode="workspace_write", wait_seconds=15.0
        )
        assert run_ok["ok"] and run_ok["state"] == "completed", run_ok
        res = run_ok["result"]
        assert res["hits"] == 1
        assert res["before"] == "hello NEEDLE_42"
        assert res["after"] == "line1\nline2_edited"
        assert res["snap"].startswith("snap_")
        assert res["mount_echo"] == "cm-ok"

        # read_only workflow rejects fs_write
        ro_fail = await wm.run(
            script='return await fs_write("x.txt", "blocked")',
            cwd=str(ws),
            mode="read_only",
            wait_seconds=5.0,
        )
        assert ro_fail["state"] == "failed" and "workspace_write" in (ro_fail.get("error") or "")
    finally:
        await wm.close()
        jm.close()
        await mounts.stop()
        db.close()


@pytest.mark.asyncio
async def test_safety_mode_egress_scrubbing_pairing_unlock_and_static_routes_e2e(
    dg_home: Path, tmp_path: Path
):
    ws = tmp_path / "e2e_ws"
    ws.mkdir()
    secret_env = ws / "app.env"
    secret_env.write_text(
        "OPENAI_API_KEY=sk-proj-supersecretkey1234567890\n"
        "GH_TOK=ghp_abcdefghijklmnopqrstuvwxyz123456\n"
        "-----BEGIN PRIVATE KEY-----\nMIIBVwIBADANBgkqhkiG9w0BAQEFAASCAT8wggE7\n"
        "-----END PRIVATE KEY-----\n",
        encoding="utf-8",
    )

    with running_gateway(dg_home, config_extra={"roots": [str(ws)]}) as gw, httpx.Client(
        base_url=gw.base
    ) as c:
        # 1. Pairing code from `dg pair` approves OAuth flow without Owner password
        pair_out = CliRunner().invoke(main, ["pair", "--ttl", "90"]).output
        code1 = re.search(r"([A-Z0-9]{4}-[A-Z0-9]{4})", pair_out).group(1)
        cid = oauth_register(c)
        ticket, verifier = oauth_authorize(c, cid)
        app_resp = oauth_approve(c, ticket, code1)
        assert app_resp.status_code == 302
        # Single-use: reusing code1 fails with 401
        _, _ = oauth_authorize(c, cid)
        assert c.post(f"/{SECRET}/audit", data={"password": code1}).status_code == 401

        # 2. Local `?unlock=` from `dg open --no-browser` grants session on loopback, blocks proxy
        unlock_url = CliRunner().invoke(main, ["open", "--no-browser"]).output.strip()
        unlock_code = unlock_url.split("unlock=", 1)[1]
        proxied = c.get(
            f"/{SECRET}/audit",
            params={"unlock": unlock_code},
            headers={"CF-Connecting-IP": "198.51.100.7"},
            follow_redirects=False,
        )
        assert proxied.status_code == 200 and "dg_audit" not in proxied.cookies
        loopback_unlock = c.get(
            f"/{SECRET}/audit", params={"unlock": unlock_code}, follow_redirects=False
        )
        assert loopback_unlock.status_code == 303

        # 3. Static asset ETag caching + `/api/state` JSON signature + `/diff` route
        css_r = c.get(f"/{SECRET}/audit/static/console.css")
        assert css_r.status_code == 200 and "etag" in css_r.headers
        css_304 = c.get(
            f"/{SECRET}/audit/static/console.css",
            headers={"If-None-Match": css_r.headers["etag"]},
        )
        assert css_304.status_code == 304
        st_api = c.get(f"/{SECRET}/audit/api/state")
        assert st_api.status_code == 200 and st_api.json()["ok"] is True

        # 4. Egress secret scrubbing + global safety_mode (`read_only` & `paused`) over MCP
        tokens, _ = full_oauth_flow(c, PASSWORD)
        async with mcp_session(gw, tokens["access_token"]) as session:
            leaked = await call_tool_json(session, "fs.read", {"path": str(secret_env)})
            assert "supersecretkey1234567890" not in leaked["content"]
            assert "abcdefghijklmnopqrstuvwxyz123456" not in leaked["content"]
            assert "MIIBVwIBADANBgkqhkiG9w0BAQEFAASCAT8wggE7" not in leaked["content"]
            assert "[REDACTED PRIVATE KEY]" in leaked["content"]

            wr_ok = await call_tool_json(
                session, "fs.write", {"path": str(ws / "m.txt"), "content": "v1\n"}
            )
            assert wr_ok["ok"]
            ed_ok = await call_tool_json(
                session,
                "fs.edit",
                {"path": str(ws / "m.txt"), "old_text": "v1", "new_text": "v2"},
            )
            diff_http = c.get(
                f"/{SECRET}/audit/diff", params={"snapshot_id": ed_ok["snapshot_id"]}
            )
            assert diff_http.status_code == 200 and "+v2" in diff_http.json()["diff"]

            # Switch to `read_only` via Web Console POST -> reads allowed, writes denied
            r_ro = c.post(
                f"/{SECRET}/audit",
                data={"action": "set_safety_mode", "mode": "read_only"},
                follow_redirects=False,
            )
            assert r_ro.status_code == 303
            dev_ro = await call_tool_json(session, "device.info", {})
            assert dev_ro["safetyMode"] == "read_only"
            wr_blocked = await call_tool_json(
                session, "fs.write", {"path": str(ws / "m.txt"), "content": "v3\n"}
            )
            assert not wr_blocked["ok"] and wr_blocked["rule"] == "safety_mode:read_only"

            # Switch to `paused` via `dg mode paused` -> all MCP tool calls blocked immediately
            assert CliRunner().invoke(main, ["mode", "paused"]).exit_code == 0
            dev_paused = await call_tool_json(session, "device.info", {})
            assert not dev_paused["ok"] and dev_paused["rule"] == "safety_mode:paused"

            # `dg status --json` reports `safetyMode == "paused"`
            st_cli = CliRunner().invoke(main, ["status", "--json"])
            assert st_cli.exit_code == 0
            assert json.loads(st_cli.output)["safetyMode"] == "paused"

            assert CliRunner().invoke(main, ["mode", "normal"]).exit_code == 0
            assert (await call_tool_json(session, "device.info", {}))["ok"] is True


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Vision OCR only")
def test_fs_read_apple_vision_ocr_on_macos(
    dg_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    img_path = tmp_path / "ocr_sample.png"
    gen_swift = """
import CoreGraphics
import CoreText
import Foundation
import ImageIO
import UniformTypeIdentifiers
let w = 520, h = 120
let cs = CGColorSpaceCreateDeviceRGB()
let ctx = CGContext(
    data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
    space: cs, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
)!
ctx.setFillColor(red: 1, green: 1, blue: 1, alpha: 1)
ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
let font = CTFontCreateWithName("Helvetica-Bold" as CFString, 40, nil)
let attrs: [NSAttributedString.Key: Any] = [
    NSAttributedString.Key(kCTFontAttributeName as String): font,
    NSAttributedString.Key(kCTForegroundColorAttributeName as String):
        CGColor(red: 0, green: 0, blue: 0, alpha: 1),
]
let line = CTLineCreateWithAttributedString(
    NSAttributedString(string: "GATEWAY VISION 2026", attributes: attrs)
)
ctx.textPosition = CGPoint(x: 24, y: 42)
CTLineDraw(line, ctx)
let cg = ctx.makeImage()!
let url = URL(fileURLWithPath: CommandLine.arguments[1]) as CFURL
let dest = CGImageDestinationCreateWithURL(url, UTType.png.identifier as CFString, 1, nil)!
CGImageDestinationAddImage(dest, cg, nil)
CGImageDestinationFinalize(dest)
"""
    rendered = subprocess.run(
        ["/usr/bin/swift", "-e", gen_swift, str(img_path)],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    if rendered.returncode != 0:
        pytest.skip(f"swift image render unavailable: {rendered.stderr}")

    cfg = Config(roots=[str(tmp_path)])
    res = fs.fs_read(cfg, str(img_path), ocr=True)
    assert res["ok"] is True, res
    assert res["ocr"] is True
    assert "GATEWAY" in res["content"].upper() and "2026" in res["content"]
    assert paths.ocr_bin_path().is_file()

    # Protected Zone.SECRET image path must still be rejected before OCR runs
    secret_ssh = tmp_path / "fakehome" / ".ssh"
    secret_ssh.mkdir(parents=True)
    secret_img = secret_ssh / "key.png"
    secret_img.write_bytes(img_path.read_bytes())
    monkeypatch.setenv("HOME", str(tmp_path / "fakehome"))
    denied = fs.fs_read(cfg, str(secret_img), ocr=True)
    assert not denied["ok"] and "protected" in denied["error"]


def test_xdg_default_home_and_legacy_auto_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_service_env: Path
):
    home = fake_service_env / "home"
    monkeypatch.delenv("DG_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert paths.dg_home() == home / ".config" / "device-gateway"

    custom_xdg = tmp_path / "xdg-cfg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(custom_xdg))
    assert paths.dg_home() == custom_xdg / "device-gateway"
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    # Legacy ~/.device-gateway auto-migrates cleanly into ~/.config/device-gateway on `dg init`
    legacy = home / ".device-gateway"
    (legacy / "runtime").mkdir(parents=True)
    (legacy / "jobs" / "logs").mkdir(parents=True)
    (legacy / "config.jsonc").write_text('{"port": 7788}\n', encoding="utf-8")
    db = GatewayDB(legacy / "gateway.db")
    db.insert_job(
        {
            "id": "j1",
            "agent": "shell",
            "skill": None,
            "prompt": "echo ok",
            "cwd": None,
            "state": "done",
            "log_path": str(legacy / "jobs" / "logs" / "j1.log"),
            "created_at": 1.0,
        }
    )
    db.close()

    res = CliRunner().invoke(main, ["init"])
    assert res.exit_code == 0, res.output
    assert not legacy.exists()
    target = home / ".config" / "device-gateway"
    assert (target / "config.jsonc").is_file()
    assert not (target / "runtime").exists()
    db_after = GatewayDB(target / "gateway.db")
    try:
        j = db_after.get_job("j1")
        assert j is not None and j["log_path"] == str(target / "jobs" / "logs" / "j1.log")
    finally:
        db_after.close()


def test_init_configures_domain_and_tunnel_strictly_decoupled_from_up(
    dg_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import base64

    bin_dir = tmp_path / "fresh_bin"
    bin_dir.mkdir()
    for name, body in (
        ("launchctl", FAKE_LAUNCHCTL),
        ("cloudflared", "#!/bin/sh\nexit 0\n"),
    ):
        f = bin_dir / name
        f.write_text(body, encoding="utf-8")
        f.chmod(0o755)
    fresh_home = tmp_path / "fresh_home"
    fresh_home.mkdir()
    lctl_log = tmp_path / "fresh_launchctl.log"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("LAUNCHCTL_LOG", str(lctl_log))
    monkeypatch.setenv("HOME", str(fresh_home))

    tunnel_uuid = "11111111-2222-3333-4444-555555555555"
    b64_tok = base64.b64encode(
        json.dumps({"a": "acct", "t": tunnel_uuid, "s": "secret"}).encode("utf-8")
    ).decode("ascii")
    pasted = f"sudo cloudflared service install {b64_tok}\n"

    # 1. `dg init` ONLY writes config files; never invokes launchctl or compiles app bundle
    res_init = CliRunner().invoke(
        main,
        ["init", "--domain", "my-mac.example.com", "--token-stdin"],
        input=pasted,
    )
    assert res_init.exit_code == 0, res_init.output
    assert not lctl_log.exists()
    assert not service.app_bundle_path().exists()

    cfg = json.loads((dg_home / "config.jsonc").read_text(encoding="utf-8"))
    assert cfg["publicBaseUrl"] == "https://my-mac.example.com"
    assert cfg["deviceName"] == "my-mac"
    tok_file = fresh_home / ".cloudflared" / "dg-tunnel.token"
    assert tok_file.is_file() and (tok_file.stat().st_mode & 0o777) == 0o600
    cfg_yml = (fresh_home / ".cloudflared" / "config.yml").read_text(encoding="utf-8")
    assert f"tunnel: {tunnel_uuid}" in cfg_yml and "hostname: my-mac.example.com" in cfg_yml

    # 2. Plain `dg up` (zero config flags!) reads config and starts gateway + tunnel
    res_up = CliRunner().invoke(main, ["up"])
    assert res_up.exit_code == 0, res_up.output
    assert "https://my-mac.example.com/" in res_up.output
    assert service.plist_path().is_file() and service.tunnel_plist_path().is_file()
