"""Shared isolation: every test gets its own DG_HOME; the real HOME is never touched."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def dg_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "dg-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DG_HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("DG_CONFIG", raising=False)
    monkeypatch.delenv("DG_AUTH", raising=False)
    monkeypatch.delenv("DG_LABEL", raising=False)
    monkeypatch.delenv("DG_TUNNEL_LABEL", raising=False)
    return home


def pytest_collection_modifyitems(config, items):
    """Live tests (real opencode/codex/~/.agents/skills) only run with `-m live`."""
    if "live" in (config.getoption("markexpr") or ""):
        return
    skip_live = pytest.mark.skip(reason="live test: run explicitly with -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)
