"""Unit tests for DeviceGateway v2: snapshots, fs.undo, Red/Yellow/Green zones, and brain sync."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from click.testing import CliRunner

from device_gateway.cli.main import main
from device_gateway.core import config as paths
from device_gateway.core.config import Config, PolicyConfig
from device_gateway.core.db import GatewayDB
from device_gateway.guard import paths as fs_guard
from device_gateway.guard import shell as shell_policy
from device_gateway.guard.snapshots import SnapshotStore
from device_gateway.orchestration.adapters import build_gateway_instructions, list_skills
from device_gateway.orchestration.jobs import JobManager
from device_gateway.tools import fs
from helpers import git_init_repo


def _make_fake_trash(bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    trash = bin_dir / "trash"
    trash.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, shutil, sys\n"
        "td = pathlib.Path.home() / '.Trash'\n"
        "td.mkdir(parents=True, exist_ok=True)\n"
        "for a in sys.argv[1:]:\n"
        "    if a.startswith('-'): continue\n"
        "    p = pathlib.Path(a)\n"
        "    if p.exists() or p.is_symlink():\n"
        "        shutil.move(str(p), str(td / p.name))\n",
        encoding="utf-8",
    )
    trash.chmod(0o755)
    return trash


def test_snapshots_fs_undo_and_cli_undo(dg_home: Path, tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    (home / "dev").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    fake_bin = tmp_path / "fake_bin"
    _make_fake_trash(fake_bin)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    paths.ensure_dirs()
    db = GatewayDB(paths.gateway_db())
    store = SnapshotStore(db)
    cfg = Config()

    # 1. Overwrite existing file and undo via fs_undo
    target = home / "dev" / "notes.txt"
    target.write_text("v1\n", encoding="utf-8")
    target.chmod(0o750)
    w1 = fs.fs_write(cfg, str(target), "v2\n", snapshots=store)
    assert w1["ok"] and w1["snapshot_id"].startswith("snap_")
    assert target.read_text(encoding="utf-8") == "v2\n"

    e1 = fs.fs_edit(cfg, str(target), "v2", "v3", snapshots=store)
    assert e1["ok"] and e1["snapshot_id"] != w1["snapshot_id"]
    assert target.read_text(encoding="utf-8") == "v3\n"

    u1 = fs.fs_undo(cfg, snapshots=store, snapshot_id=e1["snapshot_id"])
    assert u1["ok"] and u1["action"] == "restored_content"
    assert target.read_text(encoding="utf-8") == "v2\n"
    assert target.stat().st_mode & 0o777 == 0o750

    # Undo earlier snapshot by path
    u2 = fs.fs_undo(cfg, snapshots=store, path=str(target))
    assert u2["ok"] and target.read_text(encoding="utf-8") == "v1\n"

    # 2. Newly created file moves safely to ~/.Trash on undo (no permanent unlink)
    fresh = home / "dev" / "created.txt"
    w_new = fs.fs_write(cfg, str(fresh), "brand new\n", snapshots=store)
    assert fresh.is_file()
    res_cli = CliRunner().invoke(main, ["undo", w_new["snapshot_id"]])
    assert res_cli.exit_code == 0, res_cli.output
    assert "moved_new_file_to_trash" in res_cli.output
    assert not fresh.exists()
    assert (home / ".Trash" / "created.txt").is_file()

    # List snapshots via CLI
    list_cli = CliRunner().invoke(main, ["undo", "--list"])
    assert list_cli.exit_code == 0 and w_new["snapshot_id"] in list_cli.output
    db.close()


def test_zones_full_disk_read_symlinked_skill_and_delete_guards(
    dg_home: Path, tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    for sub in ("Library/Keychains", "Documents", "Desktop", "Downloads", "dev", ".agents/skills"):
        (home / sub).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))

    # External app dir outside HOME holding a symlinked skill + system file
    app_res = tmp_path / "ext_apps" / "Farscreen.app" / "Contents" / "Resources" / "farscreen"
    app_res.mkdir(parents=True)
    (app_res / "SKILL.md").write_text("---\nname: farscreen-space\ndescription: virt\n---\nBODY\n")
    (home / ".agents" / "skills" / "farscreen-space").symlink_to(app_res)

    outside_doc = tmp_path / "ext_readonly.txt"
    outside_doc.write_text("readable anywhere\n")
    (home / "Library" / "Keychains" / "login.keychain").write_text("SECRET")
    (home / "Documents" / "tax.txt").write_text("doc")
    (home / "Desktop" / "scratch.txt").write_text("desk")

    # Default roots=[] allows full-disk read, protects Keychains, blocks Red-zone writes
    cfg_open = Config(skillsDirs=[str(home / ".agents" / "skills")])
    assert fs.fs_read(cfg_open, str(outside_doc))["ok"] is True
    assert fs.fs_read(cfg_open, str(app_res / "SKILL.md"))["ok"] is True
    keychain = home / "Library" / "Keychains" / "login.keychain"
    assert "protected" in fs.fs_read(cfg_open, str(keychain))["error"]
    assert "red zone" in fs.fs_write(cfg_open, str(home / "Documents" / "x.txt"), "hi")["error"]
    assert fs.fs_write(cfg_open, str(home / "Desktop" / "ok.txt"), "hi")["ok"] is True

    # Explicit roots=['~/dev'] still allows registered symlinked skill, denies unrelated outside
    cfg_scoped = Config(roots=[str(home / "dev")], skillsDirs=[str(home / ".agents" / "skills")])
    assert fs.fs_read(cfg_scoped, str(app_res / "SKILL.md"))["ok"] is True
    assert "outside allowed roots" in fs.fs_read(cfg_scoped, str(outside_doc))["error"]

    # Delete target checks: Yellow Desktop file OK; anchors, Red zones, .git & repo roots denied
    assert fs_guard.check_delete_target(str(home / "Desktop" / "scratch.txt")) is None
    assert fs_guard.check_delete_target(str(home / "Desktop"))[0] == "workspace anchor"
    assert fs_guard.check_delete_target(str(home / "Downloads"))[0] == "workspace anchor"
    assert fs_guard.check_delete_target(str(home / "dev"))[0] == "workspace anchor"
    assert fs_guard.check_delete_target(str(home / "Documents" / "tax.txt"))[0] == "rm red zone"
    assert fs_guard.check_delete_target(str(home / "Library" / "foo"))[0] == "rm red zone"

    repo = git_init_repo(home / "dev" / "myrepo")
    assert fs_guard.check_delete_target(str(repo))[0] == "git repository protection"
    assert fs_guard.check_delete_target(str(repo / ".git"))[0] == "git repository protection"
    assert fs_guard.check_delete_target(str(repo / "app.txt")) is None

    # Static shell policy blocks hard-delete bypasses and Red/anchor rm
    for bad_cmd in (
        "unlink foo.txt",
        "find . -name '*.tmp' -delete",
        "git reset --hard HEAD~1",
        f"rm -rf {home / 'Desktop'}",
        f"rm -rf {home / 'Documents' / 'tax.txt'}",
    ):
        assert shell_policy.evaluate(bad_cmd, PolicyConfig(), trash_available=True).action == "deny"


def test_rm_shim_batch_circuit_breaker_and_cache_carveout(
    dg_home: Path, tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    work = home / "dev" / "proj"
    work.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    paths.ensure_dirs()
    db = GatewayDB(paths.gateway_db())
    db.close()

    fake_bin = tmp_path / "fake_bin"
    _make_fake_trash(fake_bin)
    shim = shell_policy.ensure_rm_shim()
    env = {
        **os.environ,
        "DG_HOME": str(dg_home),
        "DG_RM_MAX_FILES": "5",
        "PATH": f"{shim.parent}{os.pathsep}{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    # Bulk deletion of >5 regular files in Yellow workspace triggers circuit breaker
    bulk = work / "bulk"
    bulk.mkdir()
    for i in range(7):
        (bulk / f"f{i}.txt").write_text("x")
    denied = subprocess.run([str(shim), "-rf", str(bulk)], env=env, capture_output=True, text=True)
    assert denied.returncode != 0 and "batch limit" in denied.stderr
    assert bulk.exists()

    # Cache directory `dist` with >5 files is carved out and moves cleanly to ~/.Trash
    dist = work / "dist"
    dist.mkdir()
    for i in range(8):
        (dist / f"b{i}.js").write_text("js")
    ok_dist = subprocess.run([str(shim), "-rf", str(dist)], env=env, capture_output=True, text=True)
    assert ok_dist.returncode == 0, ok_dist.stderr
    assert not dist.exists() and (home / ".Trash" / "dist").is_dir()

    # Deleting 1 regular file inside Yellow Desktop succeeds & records trash snapshot
    (home / "Desktop").mkdir()
    desk_file = home / "Desktop" / "old.txt"
    desk_file.write_text("hi")
    ok_file = subprocess.run([str(shim), str(desk_file)], env=env, capture_output=True, text=True)
    assert ok_file.returncode == 0, ok_file.stderr
    assert not desk_file.exists() and (home / ".Trash" / "old.txt").is_file()

    # Restore trashed item via SnapshotStore
    db2 = GatewayDB(paths.gateway_db())
    try:
        res = SnapshotStore(db2).restore(path=str(desk_file))
        assert res["ok"] and res["action"] == "restored_from_trash"
        assert desk_file.read_text() == "hi"
    finally:
        db2.close()


def test_host_brain_instructions_skill_read_and_git_job_checkpoint(dg_home: Path, tmp_path: Path):
    rules = tmp_path / "AGENTS.md"
    rules.write_text("Always prefer farscreen-space for GUI windows.", encoding="utf-8")
    skills_dir = tmp_path / "skills"
    (skills_dir / "demo-skill" / "refs").mkdir(parents=True)
    (skills_dir / "demo-skill" / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo automation skill.\n---\nFULL BODY GUIDE\n",
        encoding="utf-8",
    )
    (skills_dir / "demo-skill" / "refs" / "helper.py").write_text("print(1)\n")

    cfg = Config(
        skillsDirs=[str(skills_dir)],
        rulesFiles=[str(rules)],
        agents={"echo": "echo {prompt}"},
    )
    inst = build_gateway_instructions(cfg, "BASE")
    assert "Always prefer farscreen-space" not in inst
    assert "demo-skill" not in inst
    assert "rules.read" in inst and "skill.list" in inst

    full = list_skills(cfg, name="demo-skill")
    assert full["ok"] and "FULL BODY GUIDE" in full["skill"]["content"]
    assert "refs/helper.py" in full["skill"]["files"]

    # Dirty git repo gets an invisible refs/dg-snapshots/<job_id> before write job
    repo = git_init_repo(tmp_path / "repo")
    (repo / "dirty.txt").write_text("uncommitted work\n")
    jm = JobManager(cfg, GatewayDB(paths.gateway_db()))
    try:
        res = jm.start(agent="echo", prompt="hello", cwd=str(repo), mode="workspace_write")
        assert res["ok"] and res["git_snapshot_ref"].startswith("refs/dg-snapshots/")
        chk = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", res["git_snapshot_ref"]],
            capture_output=True,
            text=True,
            check=True,
        )
        assert chk.stdout.strip()
        # Did not pollute user's `git stash list`
        st = subprocess.run(
            ["git", "-C", str(repo), "stash", "list"], capture_output=True, text=True, check=True
        )
        assert st.stdout.strip() == ""
    finally:
        jm.close()


def test_four_zone_green_git_posix_rm_symlinks_and_fallback_vault(
    dg_home: Path, tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    (home / "dev").mkdir(parents=True)
    (home / "Desktop").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    paths.ensure_dirs()
    db = GatewayDB(paths.gateway_db())
    db.close()

    # 1. Green-zone git repo with >20 files (e.g. /tmp/cloned-repo) is allowed statically & runtime
    #    Use a real /tmp subdir (cleaned up at end) to test system temp Zone.GREEN
    import uuid

    tmp_repo = Path("/tmp") / f"dg-green-repo-{uuid.uuid4().hex[:8]}"
    try:
        git_init_repo(tmp_repo)
        for i in range(25):
            (tmp_repo / f"f{i}.txt").write_text("x")
        cmd = f"rm -rf {tmp_repo} && echo ok"
        assert shell_policy.evaluate(cmd, PolicyConfig(), trash_available=True).action == "allow"

        # Also check wildcard inside Yellow Desktop is allowed statically
        assert (
            shell_policy.evaluate(
                f"rm -f {home / 'Desktop'}/*.tmp", PolicyConfig(), trash_available=True
            ).action
            == "allow"
        )

        # Fake trash that fails on a special path to exercise fallback snapshots/trash vault
        fail_bin = tmp_path / "fail_bin"
        fail_bin.mkdir()
        bad_trash = fail_bin / "trash"
        bad_trash.write_text("#!/bin/sh\nexit 5\n", encoding="utf-8")
        bad_trash.chmod(0o755)

        shim = shell_policy.ensure_rm_shim()
        env = {
            **os.environ,
            "DG_HOME": str(dg_home),
            "DG_RM_MAX_FILES": "5",
            "PATH": f"{shim.parent}{os.pathsep}{fail_bin}{os.pathsep}/usr/bin:/bin",
        }

        # 2. POSIX rm -rf <missing> exits 0 cleanly; rm <missing> without -f exits 1
        missing = tmp_repo.parent / f"dg-nope-{uuid.uuid4().hex[:6]}"
        r_rf = subprocess.run(
            [str(shim), "-rf", str(missing)], env=env, capture_output=True, text=True
        )
        assert r_rf.returncode == 0 and r_rf.stderr == ""
        r_no_f = subprocess.run([str(shim), str(missing)], env=env, capture_output=True, text=True)
        assert r_no_f.returncode == 1 and "No such file" in r_no_f.stderr

        # 3. Green-zone git repo with 25 files moves via fallback vault & exits 0
        r_green = subprocess.run(
            [str(shim), "-rf", str(tmp_repo)], env=env, capture_output=True, text=True
        )
        assert r_green.returncode == 0, r_green.stderr
        assert not tmp_repo.exists()
        assert any(p.name.endswith(tmp_repo.name) for p in paths.snapshot_trash_dir().iterdir())

        # 4. POSIX rm <dir> vs rm -d <empty_dir> vs rm -d <nonempty_dir>
        nonempty = home / "dev" / "nonempty"
        nonempty.mkdir()
        (nonempty / "a.txt").write_text("1")
        r_dir = subprocess.run([str(shim), str(nonempty)], env=env, capture_output=True, text=True)
        assert r_dir.returncode == 1 and "is a directory" in r_dir.stderr
        r_d_ne = subprocess.run(
            [str(shim), "-d", str(nonempty)], env=env, capture_output=True, text=True
        )
        assert r_d_ne.returncode == 1 and "Directory not empty" in r_d_ne.stderr
        empty_d = home / "dev" / "empty_d"
        empty_d.mkdir()
        assert subprocess.run([str(shim), "-d", str(empty_d)], env=env, check=False).returncode == 0
        assert not empty_d.exists()

        # 5. Leaf symlink pointing to Red Zone (/Applications) & broken symlink both unlink safely
        red_link = home / "dev" / "app_link"
        red_link.symlink_to("/Applications")
        broken_link = home / "dev" / "broken_link"
        broken_link.symlink_to("/nonexistent/target/abc")
        r_links = subprocess.run(
            [str(shim), str(red_link), str(broken_link)], env=env, capture_output=True, text=True
        )
        assert r_links.returncode == 0, r_links.stderr
        assert not os.path.lexists(red_link) and not os.path.lexists(broken_link)

        # 6. Restore item from fallback vault via SnapshotStore
        rest_target = home / "dev" / "vault_file.txt"
        rest_target.write_text("vaulted content")
        assert subprocess.run([str(shim), str(rest_target)], env=env, check=False).returncode == 0
        assert not rest_target.exists()
        db2 = GatewayDB(paths.gateway_db())
        try:
            res = SnapshotStore(db2).restore(path=str(rest_target))
            assert res["ok"] and res["action"] == "restored_from_trash"
            assert rest_target.read_text() == "vaulted content"
        finally:
            db2.close()
    finally:
        if os.path.lexists(tmp_repo):
            import shutil

            shutil.rmtree(tmp_repo, ignore_errors=True)


async def test_native_read_only_tool_annotations_explicitly_non_destructive(dg_home: Path):
    from mcp.types import ToolAnnotations

    from device_gateway import mounts as mounts_mod
    from device_gateway.guard.snapshots import SnapshotStore
    from device_gateway.mounts import MountManager
    from device_gateway.orchestration import adapters, jobs, rules, workflows
    from device_gateway.server import GatewayMCPServer
    from device_gateway.tools import system as sys_tools

    paths.ensure_dirs()
    cfg = Config()
    db = GatewayDB(paths.gateway_db())
    try:
        snapshots = SnapshotStore(db)
        mounts = MountManager(cfg)
        server = GatewayMCPServer(mounts=mounts, name="test-gw")
        sys_tools.register(server, cfg, mounts, db=db)
        fs.register(server, cfg, snapshots=snapshots)
        mounts_mod.register(server, mounts)
        jm = jobs.register(server, cfg, db=db)
        adapters.register_skills(server, cfg, jm)
        rules.register_rules(server, cfg)
        wm = workflows.register(server, cfg, db, jm, mounts=mounts, snapshots=snapshots)

        try:
            tools = await server.list_tools()
            expected_ro = {
                "device.info",
                "fs.read",
                "fs.list",
                "fs.search",
                "mount.tools",
                "job.wait",
                "job.status",
                "job.output",
                "job.list",
                "skill.list",
                "rules.list",
                "rules.read",
                "workflow.status",
            }
            wire_ro: set[str] = set()
            for tool in tools:
                assert tool.annotations is not None, f"{tool.name} missing annotations"
                wire = tool.annotations.model_dump(by_alias=True, exclude_none=True)
                if wire.get("readOnlyHint") is True:
                    wire_ro.add(tool.name)
                    assert wire.get("destructiveHint") is False, f"{tool.name}: {wire}"
                    assert wire.get("idempotentHint") is True, f"{tool.name}: {wire}"
            assert wire_ro == expected_ro

            # Normalization boundary check for partial annotations passed later
            server.register_tool(
                lambda: {"ok": True},
                name="custom.ro",
                title="Custom RO",
                description="Custom read-only tool",
                annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
            )
            custom = next(t for t in await server.list_tools() if t.name == "custom.ro")
            assert custom.annotations is not None
            custom_wire = custom.annotations.model_dump(by_alias=True, exclude_none=True)
            assert custom_wire["readOnlyHint"] is True
            assert custom_wire["destructiveHint"] is False
            assert custom_wire["idempotentHint"] is True
        finally:
            await wm.close()
            jm.close()
    finally:
        db.close()
