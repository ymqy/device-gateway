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
