"""Shot drop-zone HTTP route: /<pathSecret>/shots/<name> (screenshot-as-link workaround).

SMOKE S6: serves flat image files from DG_HOME/shots without OAuth, rejects bad
names and traversal, 404s unknown files, and sweeps files past retention.
"""

from __future__ import annotations

import os
import time

import httpx2 as httpx
import pytest

from test_integration import SECRET, running_gateway

# 1x1 transparent PNG
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63fcffffff7f030007060802fe8c48330000000049454e44ae426082"
)


@pytest.fixture()
def gw(dg_home):
    with running_gateway(dg_home) as ns:
        (dg_home / "shots").mkdir(exist_ok=True)
        yield ns


def _get(ns, path: str) -> httpx.Response:
    return httpx.get(f"{ns.base}{path}", timeout=5)


def test_shot_served_without_auth(gw, dg_home):
    (dg_home / "shots" / "abc.png").write_bytes(PNG)
    r = _get(gw, f"/{SECRET}/shots/abc.png")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content == PNG
    assert r.headers["cache-control"] == "no-store"


def test_shot_unknown_is_404(gw):
    assert _get(gw, f"/{SECRET}/shots/nope.png").status_code == 404


def test_shot_requires_path_secret(gw, dg_home):
    (dg_home / "shots" / "abc.png").write_bytes(PNG)
    assert _get(gw, "/shots/abc.png").status_code == 404


@pytest.mark.parametrize(
    "name",
    ["config.jsonc", "a.txt", ".hidden", "x.png%2F..%2F..%2Fconfig.jsonc"],
)
def test_shot_bad_names_rejected(gw, dg_home, name):
    (dg_home / "shots" / "config.jsonc").write_bytes(b"secret")
    r = _get(gw, f"/{SECRET}/shots/{name}")
    assert r.status_code in (400, 404)
    assert b"secret" not in r.content


def test_shot_sweep_removes_old_files(gw, dg_home):
    old = dg_home / "shots" / "old.png"
    old.write_bytes(PNG)
    stale = time.time() - 8 * 24 * 3600
    os.utime(old, (stale, stale))
    fresh = dg_home / "shots" / "fresh.png"
    fresh.write_bytes(PNG)
    assert _get(gw, f"/{SECRET}/shots/fresh.png").status_code == 200
    assert not old.exists()
    assert fresh.exists()
