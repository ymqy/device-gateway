"""M1-4: fs provider unit tests - roots enforcement, mkdir-on-write, search limits."""

from __future__ import annotations

from device_gateway.config import Config
from device_gateway.providers import fs


def _cfg(tmp_path, *roots: str) -> Config:
    cfg = Config()
    cfg.roots = [str(tmp_path / r) if r else str(tmp_path) for r in roots] or [str(tmp_path)]
    return cfg


# --- roots enforcement -----------------------------------------------------------


def test_read_inside_root_ok(tmp_path):
    (tmp_path / "a.txt").write_text("hello")
    p = fs.fs_read(_cfg(tmp_path), str(tmp_path / "a.txt"))
    assert p["ok"] is True
    assert p["content"] == "hello"
    assert p["size_bytes"] == 5
    assert p["truncated"] is False


def test_read_outside_root_denied(tmp_path):
    p = fs.fs_read(_cfg(tmp_path), "/etc/passwd")
    assert p["ok"] is False
    assert "outside allowed roots" in p["error"]
    assert str(tmp_path) in p["hint"]


def test_read_traversal_escape_denied(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("top secret")
    p = fs.fs_read(_cfg(tmp_path, "root"), str(root / "../secret.txt"))
    assert p["ok"] is False
    assert "outside allowed roots" in p["error"]


def test_read_symlink_escape_denied(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "esc").symlink_to("/etc")
    p = fs.fs_read(_cfg(tmp_path, "root"), str(root / "esc" / "passwd"))
    assert p["ok"] is False
    assert "outside allowed roots" in p["error"]


def test_default_roots_is_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "h.txt").write_text("in home")
    assert fs.fs_read(Config(), "h.txt")["ok"] is True  # relative -> home
    assert fs.fs_read(Config(), str(tmp_path / "h.txt"))["ok"] is True
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("nope")
    assert fs.fs_read(Config(), str(outside))["ok"] is False


def test_read_missing_and_directory(tmp_path):
    cfg = _cfg(tmp_path)
    assert "does not exist" in fs.fs_read(cfg, str(tmp_path / "nope"))["error"]
    assert "is a directory" in fs.fs_read(cfg, str(tmp_path))["error"]


# --- write ------------------------------------------------------------------------


def test_write_creates_parent_dirs(tmp_path):
    p = fs.fs_write(_cfg(tmp_path), str(tmp_path / "sub" / "dir" / "a.txt"), "hi")
    assert p["ok"] is True
    assert p["bytes_written"] == 2
    assert (tmp_path / "sub" / "dir" / "a.txt").read_text() == "hi"


def test_write_outside_root_denied_and_no_file(tmp_path):
    outside = tmp_path.parent / "outside"
    p = fs.fs_write(_cfg(tmp_path), str(outside / "x.txt"), "hi")
    assert p["ok"] is False
    assert "outside allowed roots" in p["error"]
    assert not (outside / "x.txt").exists()


def test_write_overwrites_and_appends(tmp_path):
    cfg = _cfg(tmp_path)
    target = str(tmp_path / "log.txt")
    fs.fs_write(cfg, target, "one")
    fs.fs_write(cfg, target, "two", append=True)
    assert (tmp_path / "log.txt").read_text() == "onetwo"


# --- read truncation ----------------------------------------------------------------


def test_read_large_file_truncated(tmp_path):
    (tmp_path / "big.txt").write_bytes(b"x" * (fs.MAX_READ_BYTES + 1000))
    p = fs.fs_read(_cfg(tmp_path), str(tmp_path / "big.txt"))
    assert p["ok"] is True
    assert p["truncated"] is True
    assert len(p["content"]) == fs.MAX_READ_BYTES
    assert p["size_bytes"] == fs.MAX_READ_BYTES + 1000


# --- list ---------------------------------------------------------------------------


def test_list_entries(tmp_path):
    (tmp_path / "b.txt").write_text("12345")
    (tmp_path / "a-dir").mkdir()
    (tmp_path / "link").symlink_to("/etc")
    p = fs.fs_list(_cfg(tmp_path), str(tmp_path))
    assert p["ok"] is True and p["truncated"] is False
    by_name = {e["name"]: e for e in p["entries"]}
    assert by_name["b.txt"]["type"] == "file"
    assert by_name["b.txt"]["size_bytes"] == 5
    assert "T" in by_name["b.txt"]["mtime"]  # ISO timestamp
    assert by_name["a-dir"]["type"] == "dir"
    assert by_name["a-dir"]["size_bytes"] is None
    assert by_name["link"]["type"] == "other"
    assert [e["name"] for e in p["entries"]] == sorted(by_name)  # sorted


def test_list_limit_truncated(tmp_path):
    for i in range(3):
        (tmp_path / f"f{i}").write_text("")
    p = fs.fs_list(_cfg(tmp_path), str(tmp_path), limit=2)
    assert p["ok"] is True
    assert len(p["entries"]) == 2
    assert p["truncated"] is True


def test_list_outside_root_denied(tmp_path):
    assert fs.fs_list(_cfg(tmp_path, "missing-root"), "/tmp")["ok"] is False


# --- search ---------------------------------------------------------------------------


def _seed_search(root):
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "a.py").write_text("first\nNEEDLE alpha\nthird\n")
    (root / "src" / "b.py").write_text("NEEDLE beta\n")


def test_search_finds_matches(tmp_path):
    _seed_search(tmp_path)
    p = fs.fs_search(_cfg(tmp_path), "NEEDLE")
    assert p["ok"] is True
    assert p["count"] == 2
    files = {m["file"] for m in p["matches"]}
    assert files == {str(tmp_path / "src" / "a.py"), str(tmp_path / "src" / "b.py")}
    a = next(m for m in p["matches"] if m["file"].endswith("a.py"))
    assert a["line"] == 2 and a["text"] == "NEEDLE alpha"
    assert p["truncated"] is False


def test_search_default_path_is_first_root(tmp_path):
    root = tmp_path / "r1"
    _seed_search(root)
    p = fs.fs_search(_cfg(tmp_path, "r1"), "NEEDLE")  # path omitted
    assert p["ok"] is True and p["count"] == 2
    assert p["path"] == str(root)


def test_search_regex(tmp_path):
    _seed_search(tmp_path)
    (tmp_path / "c.txt").write_text("NEEDLEX\n")
    p = fs.fs_search(_cfg(tmp_path), "NEEDL[AE]")
    assert p["ok"] is True
    assert p["count"] == 3


def test_search_no_matches_is_ok(tmp_path):
    _seed_search(tmp_path)
    p = fs.fs_search(_cfg(tmp_path), "zzz-nothing")
    assert p["ok"] is True
    assert p["matches"] == [] and p["count"] == 0


def test_search_limited_to_200_lines(tmp_path):
    (tmp_path / "many.txt").write_text("hit\n" * 300)
    p = fs.fs_search(_cfg(tmp_path), "^hit$")
    assert p["ok"] is True
    assert p["count"] == 200
    assert p["truncated"] is True


def test_search_outside_root_denied(tmp_path):
    assert fs.fs_search(_cfg(tmp_path, "sub"), "x", path="/tmp")["ok"] is False


def test_search_grep_fallback(tmp_path, monkeypatch):
    _seed_search(tmp_path)
    monkeypatch.setattr(fs, "_rg_binary", lambda: None)  # simulate no ripgrep
    p = fs.fs_search(_cfg(tmp_path), "NEEDLE")
    assert p["ok"] is True
    assert p["count"] == 2


def test_search_empty_query(tmp_path):
    assert fs.fs_search(_cfg(tmp_path), "")["ok"] is False
