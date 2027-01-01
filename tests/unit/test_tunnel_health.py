"""Unit tests for active public-edge tunnel health probing and bounded self-healing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from device_gateway.core.config import Config
from device_gateway.tunnel_health import (
    PublicEdgeProber,
    TunnelHealthMonitor,
    _decode_chunked,
    _parse_http_response,
    should_monitor_tunnel,
)


def _enable_tunnel_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    cf = home / ".cloudflared"
    cf.mkdir(parents=True, exist_ok=True)
    (cf / "config.yml").write_text("tunnel: demo\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("DG_TUNNEL_MONITOR", raising=False)
    return home


def test_parse_http_response_and_chunked():
    raw = (
        b"HTTP/1.1 200 OK\r\n"
        b"Server: cloudflare\r\n"
        b"cf-ray: abc123-NRT\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: 52\r\n\r\n"
        b'{"ok":true,"deviceName":"macmini","version":"0.5.2"}'
    )
    status, headers, body = _parse_http_response(raw)
    assert status == 200
    assert headers["cf-ray"] == "abc123-NRT"
    assert json.loads(body)["ok"] is True

    chunked = b"6\r\n{\"ok\":\r\n5\r\ntrue}\r\n0\r\n\r\n"
    assert _decode_chunked(chunked) == b'{"ok":true}'


def test_doh_resolution_rejects_fake_ip_and_tailnet(monkeypatch):
    class Resp:
        status_code = 200

        def json(self):
            return {
                "Status": 0,
                "Answer": [
                    {"name": "dg.example.com", "type": 1, "TTL": 60, "data": "198.18.0.66"},
                    {"name": "dg.example.com", "type": 1, "TTL": 60, "data": "100.64.10.5"},
                    {"name": "dg.example.com", "type": 1, "TTL": 60, "data": "104.21.86.166"},
                    {"name": "dg.example.com", "type": 1, "TTL": 60, "data": "172.67.222.98"},
                ],
            }

    monkeypatch.setattr("device_gateway.tunnel_health.httpx.get", lambda *a, **k: Resp())
    prober = PublicEdgeProber("https://dg.example.com")
    ips, err = prober._resolve()
    assert err is None
    assert ips == ["104.21.86.166", "172.67.222.98"]


def test_probe_requires_cf_ray_and_falls_back_across_ips(monkeypatch):
    prober = PublicEdgeProber("https://dg.example.com")
    monkeypatch.setattr(prober, "_resolve", lambda: (["104.21.86.166", "172.67.222.98"], None))
    calls: list[str] = []

    def fake_probe_ip(ip: str) -> dict[str, Any]:
        calls.append(ip)
        if ip == "104.21.86.166":
            return {"ok": False, "error": "missing_cf_ray", "kind": "http", "ip": ip}
        return {
            "ok": True,
            "error": None,
            "kind": "ok",
            "ip": ip,
            "cfRay": "ray",
            "httpStatus": 200,
        }

    monkeypatch.setattr(prober, "_probe_ip", fake_probe_ip)
    res = prober.probe()
    assert res["ok"] is True and res["ip"] == "172.67.222.98"
    assert calls == ["104.21.86.166", "172.67.222.98"]

    monkeypatch.setattr(prober, "_resolve", lambda: ([], "dns_unavailable(test)"))
    res2 = prober.probe()
    assert res2["ok"] is False and res2["kind"] == "dns"


def test_should_monitor_tunnel_requires_remote_url_and_tunnel_artifacts(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    cfg_remote = Config(publicBaseUrl="https://dg.example.com", pathSecret="secret")
    assert should_monitor_tunnel(cfg_remote) is False
    _enable_tunnel_home(tmp_path, monkeypatch)
    assert should_monitor_tunnel(cfg_remote) is True
    assert (
        should_monitor_tunnel(Config(publicBaseUrl="http://127.0.0.1:7788", pathSecret="secret"))
        is False
    )


@pytest.mark.asyncio
async def test_monitor_restarts_and_recovers(tmp_path, monkeypatch):
    _enable_tunnel_home(tmp_path, monkeypatch)
    cfg = Config(publicBaseUrl="https://dg.example.com", pathSecret="secret", deviceName="mac")
    events: list[dict[str, Any]] = []
    restart_calls: list[int] = []
    state = {"ok": False}

    class FakeProber:
        url = "https://dg.example.com/healthz"

        def probe(self):
            if state["ok"]:
                return {
                    "ok": True,
                    "httpStatus": 200,
                    "cfRay": "ray-ok",
                    "ip": "104.21.86.166",
                    "error": None,
                    "kind": "ok",
                }
            return {
                "ok": False,
                "httpStatus": 530,
                "cfRay": None,
                "ip": "104.21.86.166",
                "error": "http_530",
                "kind": "http",
            }

    def fake_restart() -> tuple[bool, str]:
        restart_calls.append(1)
        return True, "kickstarted"

    mon = TunnelHealthMonitor(
        cfg,
        prober=FakeProber(),
        restart_fn=fake_restart,
        failure_threshold=2,
        restart_cooldown=0.0,
        max_restarts=2,
        on_event=events.append,
    )

    snap = await mon.check_once()
    assert snap["state"] == "unhealthy" and snap["consecutiveFailures"] == 1
    assert restart_calls == []
    assert [e["args"]["event"] for e in events] == ["unreachable"]

    snap = await mon.check_once()
    assert snap["state"] == "recovering" and snap["restarts"] == 1
    assert len(restart_calls) == 1
    assert [e["args"]["event"] for e in events] == ["unreachable", "restarted"]

    state["ok"] = True
    snap = await mon.check_once()
    assert snap["state"] == "healthy" and snap["ok"] is True
    assert snap["lastError"] is None and snap["lastOkAt"]
    assert [e["args"]["event"] for e in events][-1] == "recovered"


@pytest.mark.asyncio
async def test_monitor_marks_failed_after_max_restarts(tmp_path, monkeypatch):
    _enable_tunnel_home(tmp_path, monkeypatch)
    cfg = Config(publicBaseUrl="https://dg.example.com", pathSecret="secret", deviceName="mac")
    restart_calls: list[int] = []
    events: list[dict[str, Any]] = []

    class AlwaysFailProber:
        url = "https://dg.example.com/healthz"

        def probe(self):
            return {
                "ok": False,
                "httpStatus": 530,
                "cfRay": None,
                "ip": "104.21.86.166",
                "error": "http_530",
                "kind": "http",
            }

    def fake_restart() -> tuple[bool, str]:
        restart_calls.append(1)
        return True, "kickstarted"

    mon = TunnelHealthMonitor(
        cfg,
        prober=AlwaysFailProber(),
        restart_fn=fake_restart,
        failure_threshold=1,
        restart_cooldown=0.0,
        max_restarts=2,
        on_event=events.append,
    )
    s1 = await mon.check_once()
    assert s1["state"] == "recovering" and s1["restarts"] == 1
    s2 = await mon.check_once()
    assert s2["state"] == "recovering" and s2["restarts"] == 2
    s3 = await mon.check_once()
    assert s3["state"] == "failed" and s3["restarts"] == 2
    assert len(restart_calls) == 2
    assert "auto-heal exhausted" in str(s3["lastError"])
    assert any(e["args"]["event"] == "failed" for e in events)


@pytest.mark.asyncio
async def test_monitor_dns_failure_visible_without_restart(tmp_path, monkeypatch):
    _enable_tunnel_home(tmp_path, monkeypatch)
    cfg = Config(publicBaseUrl="https://dg.example.com", pathSecret="secret", deviceName="mac")
    restart_calls: list[int] = []

    class DnsFailProber:
        url = "https://dg.example.com/healthz"

        def probe(self):
            return {
                "ok": False,
                "httpStatus": None,
                "cfRay": None,
                "ip": None,
                "error": "dns_unavailable(1.1.1.1:TimeoutException)",
                "kind": "dns",
            }

    mon = TunnelHealthMonitor(
        cfg,
        prober=DnsFailProber(),
        restart_fn=lambda: (restart_calls.append(1) or (True, "unexpected")),
        failure_threshold=1,
        restart_cooldown=0.0,
        max_restarts=2,
    )
    snap = await mon.check_once()
    assert snap["state"] == "unhealthy"
    assert "dns_unavailable" in str(snap["lastError"])
    assert restart_calls == []
