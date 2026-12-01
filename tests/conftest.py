"""Shared isolation: every test gets its own DG_HOME; the real HOME is never touched."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def dg_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "dg-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DG_HOME", str(home))
    monkeypatch.delenv("DG_CONFIG", raising=False)
    monkeypatch.delenv("DG_AUTH", raising=False)
    return home
