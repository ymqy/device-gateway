"""fs.* tools unit tests: roots, tail offset reading, surgical fs.edit, list, search."""

from __future__ import annotations

import os

from device_gateway.core.config import Config
from device_gateway.tools import fs


def _cfg(tmp_path, *roots: str) -> Config:
    cfg = Config()
    cfg.roots = [str(tmp_path / r) if r else str(tmp_path) for r in roots] or [str(tmp_path)]
    return cfg


def test_read_inside_and_outside_roots(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("hello")
    p = fs.fs_read(_cfg(tmp_path), str(tmp_path / "a.txt"))
    assert p["ok"] is True and p["content"] == "hello" and p["offset"] == 0 and not p["truncated"]

    assert "outside allowed roots" in fs.fs_read(_cfg(tmp_path), "/etc/passwd")["error"]

    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("top secret")
    esc1 = fs.fs_read(_cfg(tmp_path, "root"), str(root / "../secret.txt"))
    assert "outside allowed roots" in esc1["error"]

    (root / "esc").symlink_to("/etc")
    esc2 = fs.fs_read(_cfg(tmp_path, "root"), str(root / "esc" / "passwd"))
    assert "outside allowed roots" in esc2["error"]

    monkeypatch.setenv("HOME", str(tmp_path))
    assert fs.fs_read(Config(), "a.txt")["ok"] is True
    assert "does not exist" in fs.fs_read(_cfg(tmp_path), str(tmp_path / "nope"))["error"]
    assert "is a directory" in fs.fs_read(_cfg(tmp_path), str(tmp_path))["error"]


def test_read_offset_and_negative_tail(tmp_path):
    target = tmp_path / "log.txt"
    target.write_text("0123456789abcdefghij", encoding="utf-8")

    tail = fs.fs_read(_cfg(tmp_path), str(target), max_bytes=10, offset=-5)
    assert tail["ok"] and tail["offset"] == 15 and tail["content"] == "fghij"
    assert not tail["truncated"]

    mid = fs.fs_read(_cfg(tmp_path), str(target), max_bytes=4, offset=10)
    assert mid["ok"] and mid["offset"] == 10 and mid["content"] == "abcd" and mid["truncated"]

    far = fs.fs_read(_cfg(tmp_path), str(target), offset=-500)
    assert far["ok"] and far["offset"] == 0 and far["content"] == "0123456789abcdefghij"

    (tmp_path / "big.txt").write_bytes(b"x" * (fs.MAX_READ_BYTES + 1000))
    big = fs.fs_read(_cfg(tmp_path), str(tmp_path / "big.txt"))
    assert big["truncated"] is True and len(big["content"]) == fs.MAX_READ_BYTES


def test_write_and_surgical_edit(tmp_path):
    cfg = _cfg(tmp_path)
    p = fs.fs_write(cfg, str(tmp_path / "sub" / "a.txt"), "one\n")
    assert p["ok"] and p["bytes_written"] == 4
    fs.fs_write(cfg, str(tmp_path / "sub" / "a.txt"), "two\n", append=True)
    assert (tmp_path / "sub" / "a.txt").read_text() == "one\ntwo\n"

    outside = tmp_path.parent / "outside"
    assert "outside allowed roots" in fs.fs_write(cfg, str(outside / "x.txt"), "hi")["error"]
    assert not (outside / "x.txt").exists()

    code_file = tmp_path / "app.py"
    code_file.write_text("x = 1\ny = 2\nz = 1\n", encoding="utf-8")
    code_file.chmod(0o750)

    ambiguous = fs.fs_edit(cfg, str(code_file), "1", "9")
    assert not ambiguous["ok"] and ambiguous["matches"] == 2
    assert code_file.read_text() == "x = 1\ny = 2\nz = 1\n"

    ok = fs.fs_edit(cfg, str(code_file), "y = 2", "y = 42")
    assert ok["ok"] and ok["replacements"] == 1
    assert code_file.read_text() == "x = 1\ny = 42\nz = 1\n"
    assert code_file.stat().st_mode & 0o777 == 0o750

    all_ok = fs.fs_edit(cfg, str(code_file), "1", "7", replace_all=True)
    assert all_ok["ok"] and all_ok["replacements"] == 2
    assert code_file.read_text() == "x = 7\ny = 42\nz = 7\n"

    missing = fs.fs_edit(cfg, str(code_file), "NOPE", "X")
    assert not missing["ok"] and "not found" in missing["error"]


def test_list_and_search(tmp_path, monkeypatch):
    (tmp_path / "b.txt").write_text("12345\nNEEDLE alpha\n")
    (tmp_path / "a-dir").mkdir()
    (tmp_path / "link").symlink_to("/etc")

    lst = fs.fs_list(_cfg(tmp_path), str(tmp_path))
    by_name = {e["name"]: e for e in lst["entries"]}
    assert by_name["b.txt"]["type"] == "file" and by_name["a-dir"]["type"] == "dir"
    assert by_name["link"]["type"] == "other"
    assert fs.fs_list(_cfg(tmp_path), str(tmp_path), limit=2)["truncated"] is True

    sr = fs.fs_search(_cfg(tmp_path), "NEEDLE")
    assert sr["ok"] and sr["count"] == 1 and sr["matches"][0]["line"] == 2
    monkeypatch.setattr(fs, "_rg_binary", lambda: None)
    assert fs.fs_search(_cfg(tmp_path), "NEEDLE")["count"] == 1
    assert not fs.fs_search(_cfg(tmp_path), "")["ok"]


def test_protected_paths_denied_and_fifo_rejected(tmp_path, monkeypatch, dg_home):
    home = tmp_path / "fakehome"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("PRIVATE KEY")
    (home / ".cloudflared").mkdir(parents=True)
    (home / ".cloudflared" / "tok").write_text("CF_TOK")
    monkeypatch.setenv("HOME", str(home))
    (dg_home / "auth.json").write_text("HASHED_SECRET")

    cfg = Config(roots=[str(home), str(dg_home.parent)])
    for sp in (home / ".ssh" / "id_ed25519", home / ".cloudflared" / "tok", dg_home / "auth.json"):
        assert "protected path" in fs.fs_read(cfg, str(sp))["error"]
        assert "protected path" in fs.fs_write(cfg, str(sp), "x")["error"]
        assert "protected path" in fs.fs_edit(cfg, str(sp), "a", "b")["error"]

    assert fs.fs_search(cfg, "PRIVATE KEY", path=str(home))["count"] == 0
    (dg_home / "shots").mkdir(parents=True, exist_ok=True)
    assert fs.fs_write(cfg, str(dg_home / "shots" / "ok.png"), "img")["ok"] is True
    (dg_home / "jobs" / "logs").mkdir(parents=True, exist_ok=True)
    (dg_home / "jobs" / "logs" / "j1.log").write_text("job log line\n")
    assert fs.fs_read(cfg, str(dg_home / "jobs" / "logs" / "j1.log"))["ok"] is True
    assert not fs.fs_write(cfg, str(dg_home / "jobs" / "logs" / "j1.log"), "x")["ok"]

    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    assert "regular file" in fs.fs_read(_cfg(tmp_path), str(fifo))["error"]


def test_read_line_range_and_batch(tmp_path, dg_home, monkeypatch):
    cfg = _cfg(tmp_path)
    src = tmp_path / "lines.py"
    src.write_text("line1\nline2\nline3\nline4\nline5\nline6\n", encoding="utf-8")

    sliced = fs.fs_read(cfg, str(src), start_line=2, end_line=4)
    assert sliced["ok"] is True
    assert sliced["content"] == "line2\nline3\nline4\n"
    assert sliced["start_line"] == 2 and sliced["end_line"] == 4 and sliced["total_lines"] == 6
    assert sliced["truncated"] is False

    to_eof = fs.fs_read(cfg, str(src), start_line=5)
    assert to_eof["ok"] and to_eof["content"] == "line5\nline6\n" and to_eof["end_line"] == 6

    from_top = fs.fs_read(cfg, str(src), end_line=2)
    assert from_top["ok"] and from_top["content"] == "line1\nline2\n"
    assert from_top["start_line"] == 1

    past_end = fs.fs_read(cfg, str(src), start_line=20, end_line=25)
    assert past_end["ok"] and past_end["content"] == "" and past_end["total_lines"] == 6

    capped = fs.fs_read(cfg, str(src), start_line=1, end_line=6, max_bytes=10)
    assert capped["ok"] and capped["truncated"] is True and len(capped["content"]) <= 10

    assert not fs.fs_read(cfg, str(src), offset=4, start_line=1)["ok"]
    assert not fs.fs_read(cfg, str(src), start_line=0)["ok"]
    assert not fs.fs_read(cfg, str(src), start_line=4, end_line=2)["ok"]

    # Batch read: mixes valid files, missing file, and outside-root path safely
    f2 = tmp_path / "b.txt"
    f2.write_text("beta", encoding="utf-8")
    batch = fs.fs_read(
        cfg,
        paths=[str(src), str(f2), str(tmp_path / "missing.txt"), "/etc/passwd"],
    )
    assert batch["ok"] is True and batch["count"] == 4
    items = batch["files"]
    assert items[0]["ok"] is True and items[0]["content"].startswith("line1\n")
    assert items[1]["ok"] is True and items[1]["content"] == "beta"
    assert items[2]["ok"] is False and "does not exist" in items[2]["error"]
    assert items[3]["ok"] is False and "outside allowed roots" in items[3]["error"]

    assert not fs.fs_read(cfg, path=str(src), paths=[str(f2)])["ok"]
    assert not fs.fs_read(cfg, paths=[])["ok"]
    assert not fs.fs_read(cfg, paths=[str(f2)] * (fs.MAX_BATCH_FILES + 1))["ok"]


def test_edit_fuzzy_indent_realign_and_undo(tmp_path, dg_home):
    from device_gateway.core.db import GatewayDB
    from device_gateway.guard.snapshots import SnapshotStore

    db = GatewayDB(dg_home / "gateway.db")
    try:
        snaps = SnapshotStore(db)
        cfg = _cfg(tmp_path)
        py_file = tmp_path / "service.py"
        original = (
            "class Worker:\n"
            "    def run(self, x: int) -> int:\n"
            "        if x > 0:   \n"
            "            val = x * 2\n"
            "\n"
            "            return val\n"
            "        return 0\n"
        )
        py_file.write_text(original, encoding="utf-8")

        # Supply wrong base indent (2 spaces instead of 8) and no trailing spaces
        old_wrong_indent = "  if x > 0:\n      val = x * 2\n\n      return val"
        new_wrong_indent = "  if x > 0:\n      val = x * 10 + 1\n      return val"
        res = fs.fs_edit(
            cfg, str(py_file), old_wrong_indent, new_wrong_indent, snapshots=snaps
        )
        assert res["ok"] is True and res["replacements"] == 1
        assert res.get("match_mode") == "fuzzy_indent"
        assert res.get("snapshot_id")

        updated = py_file.read_text(encoding="utf-8")
        compile(updated, str(py_file), "exec")
        expected = "        if x > 0:\n            val = x * 10 + 1\n            return val\n"
        assert expected in updated

        # Undo restores byte-for-byte original (including trailing spaces!)
        undone = fs.fs_undo(cfg, snapshots=snaps, snapshot_id=res["snapshot_id"])
        assert undone["ok"] is True
        assert py_file.read_text(encoding="utf-8") == original

        # CRLF preservation on fuzzy edit
        crlf_file = tmp_path / "win.py"
        crlf_file.write_bytes(b"def f():\r\n    a = 1\r\n    return a\r\n")
        res_crlf = fs.fs_edit(cfg, str(crlf_file), "a = 1\nreturn a", "a = 2\nreturn a")
        assert res_crlf["ok"] is True
        assert crlf_file.read_bytes() == b"def f():\r\n    a = 2\r\n    return a\r\n"

        # Ambiguous fuzzy match across two methods must be rejected
        dup_file = tmp_path / "dup.py"
        dup_text = (
            "def f1():\n    x = 1\n    return x\n\n"
            "class C:\n    def f2(self):\n        x = 1\n        return x\n"
        )
        dup_file.write_text(dup_text, encoding="utf-8")
        amb = fs.fs_edit(cfg, str(dup_file), "x = 1\nreturn x", "x = 9\nreturn x")
        assert amb["ok"] is False and amb["matches"] == 2
        assert dup_file.read_text(encoding="utf-8") == dup_text
    finally:
        db.close()


def test_list_recursive_depth_skips_caches_and_secrets(tmp_path, dg_home, monkeypatch):
    home = tmp_path / "home"
    (home / "proj" / "src" / "pkg").mkdir(parents=True)
    (home / "proj" / "src" / "pkg" / "mod.py").write_text("x = 1\n")
    (home / "proj" / ".gitignore").write_text("*.pyc\n")
    (home / "proj" / ".git" / "objects").mkdir(parents=True)
    (home / "proj" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (home / "proj" / "node_modules" / "pkg").mkdir(parents=True)
    (home / "proj" / "node_modules" / "pkg" / "index.js").write_text("")
    (home / "proj" / ".venv" / "bin").mkdir(parents=True)
    (home / "proj" / "ext_link").symlink_to("/etc")
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("SECRET")
    monkeypatch.setenv("HOME", str(home))

    cfg = Config(roots=[str(home)])

    # depth=1 preserves legacy flat listing at root (including .gitignore)
    flat = fs.fs_list(cfg, str(home / "proj"))
    flat_names = {e["name"] for e in flat["entries"]}
    assert ".gitignore" in flat_names and "src" in flat_names and "src/pkg" not in flat_names

    # depth=3 expands nested dirs cleanly while skipping .git, node_modules, .venv, and symlinks
    tree = fs.fs_list(cfg, str(home / "proj"), depth=3)
    assert tree["ok"] is True and tree["depth"] == 3
    tree_names = {e["name"] for e in tree["entries"]}
    assert {"src", "src/pkg", "src/pkg/mod.py", ".gitignore", "ext_link"} <= tree_names
    assert not any(
        n == ".git" or n.startswith((".git/", "node_modules", ".venv")) for n in tree_names
    )

    # Walking from HOME never leaks contents inside protected ~/.ssh
    home_tree = fs.fs_list(cfg, str(home), depth=3)
    home_names = {e["name"] for e in home_tree["entries"]}
    assert not any("id_ed25519" in n or n.startswith(".ssh/") for n in home_names)

    assert not fs.fs_list(cfg, str(home / "proj"), depth=0)["ok"]
    assert not fs.fs_list(cfg, str(home / "proj"), depth=fs.MAX_TREE_DEPTH + 1)["ok"]


def test_audit_summary_for_new_fs_params():
    from device_gateway.console.presenter import format_audit_entry

    r_lines = format_audit_entry(
        {
            "tool": "fs.read",
            "ok": True,
            "args": {"path": "/a/b.py", "start_line": 10, "end_line": 30},
        }
    )
    assert "L10-30" in r_lines["summary"]

    r_batch = format_audit_entry(
        {"tool": "fs.read", "ok": True, "args": {"paths": ["/a/one.py", "/a/two.py"]}}
    )
    assert "2 个文件" in r_batch["summary"] and "one.py…" in r_batch["summary"]

    r_tree = format_audit_entry(
        {"tool": "fs.list", "ok": True, "args": {"path": "/a/proj", "depth": 3}}
    )
    assert "depth=3" in r_tree["summary"]


