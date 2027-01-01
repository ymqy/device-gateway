"""Active public-edge tunnel health probing and bounded self-healing.

Local ``cloudflared`` liveness (process exists, ``/ready`` metrics) is not
authoritative: half-open TCP connections through an upstream proxy can leave
the local daemon reporting healthy while Cloudflare's edge already marks the
tunnel down.  This module probes the real public endpoint through Cloudflare's
edge (via public DoH resolution + pinned IP with SNI/Host) and optionally
restarts the tunnel daemon when repeated probes fail.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx2 as httpx

from .core.config import Config

TUNNEL_LABEL = "io.local.dg-tunnel"
SYSTEMD_TUNNEL_UNIT = "dg-tunnel.service"

LOGGER = logging.getLogger("device_gateway.tunnel_health")

DEFAULT_INTERVAL = 30.0
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_RESTART_COOLDOWN = 300.0
DEFAULT_MAX_RESTARTS = 3


def _iso_now(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time()).astimezone().isoformat(
        timespec="seconds"
    )


def disabled_snapshot() -> dict[str, Any]:
    return {
        "enabled": False,
        "state": "disabled",
        "ok": None,
        "url": "",
        "checkedAt": None,
        "checkedAtEpoch": None,
        "lastOkAt": None,
        "lastOkAtEpoch": None,
        "lastError": None,
        "httpStatus": None,
        "cfRay": None,
        "ip": None,
        "consecutiveFailures": 0,
        "episodeRestarts": 0,
        "restarts": 0,
        "maxRestarts": DEFAULT_MAX_RESTARTS,
        "lastRestartAt": None,
        "lastRestartError": None,
    }


def should_monitor_tunnel(cfg: Config) -> bool:
    """Return True when this node exposes a public URL backed by a local tunnel daemon."""
    override = os.environ.get("DG_TUNNEL_MONITOR", "").strip().lower()
    if override in ("0", "false", "off", "no", "disabled"):
        return False
    if cfg.hub is not None:
        return False
    parsed = urlparse(cfg.resolved_public_base_url())
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost",):
        return False
    with contextlib.suppress(ValueError):
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            return False
    home = Path.home()
    candidates = (
        home / "Library" / "LaunchAgents" / f"{TUNNEL_LABEL}.plist",
        home / ".config" / "systemd" / "user" / SYSTEMD_TUNNEL_UNIT,
        home / ".cloudflared" / "config.yml",
        home / ".cloudflared" / "dg-tunnel.token",
    )
    return any(p.is_file() for p in candidates)


def _decode_chunked(body: bytes) -> bytes:
    out = bytearray()
    rest = body
    while rest:
        line, sep, rest = rest.partition(b"\r\n")
        if not sep:
            break
        size_raw = line.split(b";", 1)[0].strip()
        try:
            size = int(size_raw, 16)
        except ValueError:
            break
        if size <= 0:
            break
        out.extend(rest[:size])
        rest = rest[size + 2 :]
    return bytes(out)


def _parse_http_response(raw: bytes) -> tuple[int, dict[str, str], bytes]:
    text = raw.decode("iso-8859-1")
    head, _, body_text = text.partition("\r\n\r\n")
    lines = head.split("\r\n")
    status = 0
    if lines and lines[0].startswith("HTTP/"):
        parts = lines[0].split()
        if len(parts) >= 2 and parts[1].isdigit():
            status = int(parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        headers[key.strip().lower()] = val.strip()
    body = body_text.encode("iso-8859-1")
    if headers.get("transfer-encoding", "").lower() == "chunked":
        body = _decode_chunked(body)
    return status, headers, body


def restart_tunnel_service() -> tuple[bool, str]:
    """Restart the tunnel daemon via the platform service manager."""
    if sys.platform == "darwin":
        launchctl = shutil.which("launchctl") or "/bin/launchctl"
        target = f"gui/{os.getuid()}/{TUNNEL_LABEL}"
        try:
            res = subprocess.run(  # noqa: S603
                [launchctl, "kickstart", "-k", target],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"{type(exc).__name__}: {exc}"
        detail = (res.stderr or res.stdout or "").strip()
        if res.returncode != 0:
            return False, detail or f"launchctl exit {res.returncode}"
        return True, detail or "kickstarted"
    if sys.platform.startswith("linux"):
        try:
            res = subprocess.run(  # noqa: S603
                ["systemctl", "--user", "restart", SYSTEMD_TUNNEL_UNIT],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"{type(exc).__name__}: {exc}"
        detail = (res.stderr or res.stdout or "").strip()
        if res.returncode != 0:
            return False, detail or f"systemctl exit {res.returncode}"
        return True, detail or "restarted"
    return False, f"unsupported platform: {sys.platform}"


class PublicEdgeProber:
    """Probe ``<publicBaseUrl>/healthz`` through Cloudflare's public edge.

    Resolution is done through public DoH endpoints (bypassing Split-DNS and
    local fake-IP caches) and the connection is pinned to the resolved public
    IP with TLS SNI/Host set to the public hostname.  A probe only succeeds when
    the response is HTTP 200, carries a Cloudflare ``cf-ray`` header, and
    returns the gateway health JSON with ``ok: true``.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        doh_urls: tuple[str, ...] = (
            "https://1.1.1.1/dns-query",
            "https://dns.google/resolve",
        ),
    ) -> None:
        self.base_url = base_url.rstrip("/")
        parsed = urlparse(self.base_url)
        self.scheme = parsed.scheme
        self.host = parsed.hostname or ""
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.timeout = max(0.5, float(timeout))
        self._doh_urls = doh_urls
        self._cached_ips: list[str] = []
        self._cached_until = 0.0

    @property
    def url(self) -> str:
        return f"{self.base_url}/healthz"

    def _resolve(self) -> tuple[list[str], str | None]:
        if not self.host:
            return [], "missing_host"
        with contextlib.suppress(ValueError):
            ip = ipaddress.ip_address(self.host)
            if ip.is_global:
                return [str(ip)], None
            return [], "non_public_host"
        now = time.monotonic()
        if self._cached_ips and now < self._cached_until:
            return list(self._cached_ips), None
        errors: list[str] = []
        for endpoint in self._doh_urls:
            try:
                params = {"name": self.host, "type": "A"}
                if endpoint.endswith("cloudflare-dns.com/dns-query") or endpoint.endswith(
                    "1.1.1.1/dns-query"
                ):
                    headers = {"Accept": "application/dns-json"}
                else:
                    headers = {"Accept": "application/json"}
                resp = httpx.get(
                    endpoint,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                    follow_redirects=True,
                )
                if resp.status_code != 200:
                    errors.append(f"{endpoint}:http_{resp.status_code}")
                    continue
                data = resp.json()
                if int(data.get("Status") or 0) != 0:
                    errors.append(f"{endpoint}:dns_status_{data.get('Status')}")
                    continue
                ips: list[str] = []
                ttls: list[int] = []
                for ans in data.get("Answer") or []:
                    if not isinstance(ans, dict):
                        continue
                    if int(ans.get("type") or 0) != 1:
                        continue
                    raw_ip = str(ans.get("data") or "").strip()
                    try:
                        ip_obj = ipaddress.ip_address(raw_ip)
                    except ValueError:
                        continue
                    if ip_obj.version != 4 or not ip_obj.is_global:
                        continue
                    if raw_ip not in ips:
                        ips.append(raw_ip)
                    with contextlib.suppress(TypeError, ValueError):
                        ttls.append(int(ans.get("TTL") or 0))
                if ips:
                    ttl = min(ttls) if ttls else 120
                    self._cached_ips = ips
                    self._cached_until = now + max(30, min(300, ttl))
                    return list(ips), None
                errors.append(f"{endpoint}:no_public_a")
            except Exception as exc:
                errors.append(f"{endpoint}:{type(exc).__name__}")
        if self._cached_ips:
            return list(self._cached_ips), None
        return [], "dns_unavailable(" + ",".join(errors[:2]) + ")"

    def _probe_ip(self, ip: str) -> dict[str, Any]:
        checked_at = time.time()
        result: dict[str, Any] = {
            "ok": False,
            "url": self.url,
            "ip": ip,
            "httpStatus": None,
            "cfRay": None,
            "checkedAt": _iso_now(checked_at),
            "checkedAtEpoch": checked_at,
            "kind": "connect",
            "error": None,
        }
        raw_sock: socket.socket | None = None
        try:
            raw_sock = socket.create_connection((ip, self.port), timeout=self.timeout)
            if self.scheme == "https":
                ctx = ssl.create_default_context()
                sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=self.host)
                raw_sock = None
            else:
                sock = raw_sock
                raw_sock = None
            with sock:
                sock.settimeout(self.timeout)
                request = (
                    f"GET /healthz HTTP/1.1\r\n"
                    f"Host: {self.host}\r\n"
                    "User-Agent: dg-tunnel-health/1\r\n"
                    "Accept: application/json\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
                sock.sendall(request)
                chunks: list[bytes] = []
                total = 0
                while total < 16384:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    buf = b"".join(chunks)
                    if b"\r\n\r\n" not in buf:
                        continue
                    head_raw, _, body_raw = buf.partition(b"\r\n\r\n")
                    head_lines = head_raw.decode("iso-8859-1").split("\r\n")[1:]
                    hdrs: dict[str, str] = {}
                    for line in head_lines:
                        if ":" in line:
                            hk, hv = line.split(":", 1)
                            hdrs[hk.strip().lower()] = hv.strip()
                    if cl_raw := hdrs.get("content-length"):
                        with contextlib.suppress(ValueError):
                            if len(body_raw) >= int(cl_raw):
                                break
                    elif (
                        "chunked" in hdrs.get("transfer-encoding", "").lower()
                        and body_raw.endswith(b"0\r\n\r\n")
                    ):
                        break
        except TimeoutError:
            result["error"] = "timeout"
            return result
        except ssl.SSLError as exc:
            result["kind"] = "tls"
            result["error"] = f"tls_error:{exc.__class__.__name__}"
            return result
        except OSError as exc:
            result["error"] = f"connect_error:{exc.__class__.__name__}"
            return result
        finally:
            if raw_sock is not None:
                with contextlib.suppress(OSError):
                    raw_sock.close()
        raw = b"".join(chunks)
        try:
            status, headers, body = _parse_http_response(raw)
        except Exception as exc:
            result["kind"] = "parse"
            result["error"] = f"parse_error:{exc.__class__.__name__}"
            return result
        result["httpStatus"] = status
        cf_ray = headers.get("cf-ray")
        result["cfRay"] = cf_ray
        if status != 200:
            result["kind"] = "http"
            result["error"] = f"http_{status}"
            return result
        if not cf_ray:
            result["kind"] = "http"
            result["error"] = "missing_cf_ray"
            return result
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            result["kind"] = "parse"
            result["error"] = "invalid_health_json"
            return result
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            result["kind"] = "health"
            result["error"] = "health_not_ok"
            return result
        result["ok"] = True
        result["kind"] = "ok"
        result["error"] = None
        return result

    def probe(self) -> dict[str, Any]:
        ips, dns_err = self._resolve()
        now = time.time()
        if not ips:
            return {
                "ok": False,
                "url": self.url,
                "ip": None,
                "httpStatus": None,
                "cfRay": None,
                "checkedAt": _iso_now(now),
                "checkedAtEpoch": now,
                "kind": "dns",
                "error": dns_err or "dns_unavailable",
                "resolvedIps": [],
            }
        last: dict[str, Any] | None = None
        for ip in ips:
            res = self._probe_ip(ip)
            res["resolvedIps"] = list(ips)
            if res.get("ok"):
                return res
            last = res
        assert last is not None
        return last


class TunnelHealthMonitor:
    """Periodic public-edge health probe with bounded tunnel self-healing."""

    def __init__(
        self,
        cfg: Config,
        *,
        prober: Any | None = None,
        restart_fn: Callable[[], tuple[bool, str]] | None = None,
        interval: float = DEFAULT_INTERVAL,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        restart_cooldown: float = DEFAULT_RESTART_COOLDOWN,
        max_restarts: int = DEFAULT_MAX_RESTARTS,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        startup_delay: float = 0.0,
    ) -> None:
        self._cfg = cfg
        self._enabled = should_monitor_tunnel(cfg)
        public_base = cfg.resolved_public_base_url()
        self._prober = prober or PublicEdgeProber(public_base, timeout=8.0)
        self._restart_fn = restart_fn or restart_tunnel_service
        self._interval = max(0.01, float(interval))
        self._failure_threshold = max(1, int(failure_threshold))
        self._restart_cooldown = max(0.0, float(restart_cooldown))
        self._max_restarts = max(0, int(max_restarts))
        self._on_event = on_event
        self._startup_delay = max(0.0, float(startup_delay))
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._last_restart_mono = 0.0
        self._snapshot: dict[str, Any] = {
            **disabled_snapshot(),
            "enabled": self._enabled,
            "state": "starting" if self._enabled else "disabled",
            "ok": False if self._enabled else None,
            "url": self._prober.url if hasattr(self._prober, "url") else f"{public_base}/healthz",
            "maxRestarts": self._max_restarts,
        }

    @property
    def enabled(self) -> bool:
        return self._enabled

    def snapshot(self) -> dict[str, Any]:
        snap = dict(self._snapshot)
        if self._enabled and self._last_restart_mono:
            elapsed = time.monotonic() - self._last_restart_mono
            snap["cooldownRemaining"] = max(0, int(self._restart_cooldown - elapsed))
        else:
            snap["cooldownRemaining"] = 0
        return snap

    def start(self) -> None:
        if not self._enabled or self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="dg-tunnel-health")

    async def stop(self) -> None:
        task = self._task
        if task is None:
            return
        self._stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        self._task = None

    async def _run(self) -> None:
        if self._startup_delay > 0:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._startup_delay)
            if self._stop.is_set():
                return
        while not self._stop.is_set():
            with contextlib.suppress(Exception):
                await self.check_once()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)

    def _emit(self, event: str, *, ok: bool, extra: dict[str, Any] | None = None) -> None:
        if self._on_event is None:
            return
        snap = self._snapshot
        entry: dict[str, Any] = {
            "ts": _iso_now(),
            "actor": "system",
            "client": "Device Gateway",
            "tool": "system.tunnel_health",
            "args": {
                "event": event,
                "state": snap.get("state"),
                "url": snap.get("url"),
                "httpStatus": snap.get("httpStatus"),
                "error": snap.get("lastError"),
                "restarts": snap.get("restarts"),
                **(extra or {}),
            },
            "ok": ok,
            "duration_ms": 0.0,
        }
        with contextlib.suppress(Exception):
            self._on_event(entry)

    async def check_once(self) -> dict[str, Any]:
        if not self._enabled:
            return self.snapshot()
        try:
            result = await asyncio.to_thread(self._prober.probe)
        except Exception as exc:
            now = time.time()
            result = {
                "ok": False,
                "httpStatus": None,
                "cfRay": None,
                "ip": None,
                "error": f"probe_error:{type(exc).__name__}",
                "kind": "probe",
                "checkedAt": _iso_now(now),
                "checkedAtEpoch": now,
            }
        now = time.time()
        now_iso = _iso_now(now)
        snap = self._snapshot
        prev_state = str(snap.get("state") or "starting")
        snap["checkedAt"] = now_iso
        snap["checkedAtEpoch"] = now
        snap["httpStatus"] = result.get("httpStatus")
        snap["cfRay"] = result.get("cfRay")
        snap["ip"] = result.get("ip")
        if result.get("ok"):
            snap["ok"] = True
            snap["state"] = "healthy"
            snap["lastOkAt"] = now_iso
            snap["lastOkAtEpoch"] = now
            snap["lastError"] = None
            snap["consecutiveFailures"] = 0
            snap["episodeRestarts"] = 0
            if prev_state in ("unhealthy", "recovering", "failed"):
                LOGGER.info("tunnel public health recovered (previous=%s)", prev_state)
                self._emit("recovered", ok=True, extra={"previousState": prev_state})
            return self.snapshot()

        error = str(result.get("error") or "probe_failed")
        kind = str(result.get("kind") or "probe")
        snap["ok"] = False
        snap["lastError"] = error
        failures = int(snap.get("consecutiveFailures") or 0) + 1
        snap["consecutiveFailures"] = failures

        # DNS unavailability points at local/network egress rather than a dead
        # tunnel; surface it but avoid thrashing the tunnel daemon.
        if kind == "dns":
            snap["state"] = "unhealthy"
            if prev_state != "unhealthy":
                LOGGER.warning("tunnel public health probe failed: %s", error)
                self._emit("unreachable", ok=False)
            return self.snapshot()

        episode_restarts = int(snap.get("episodeRestarts") or 0)
        if episode_restarts >= self._max_restarts:
            exhausted = (
                f"{error} (auto-heal exhausted after {episode_restarts} restarts)"
            )
            if prev_state != "failed":
                snap["state"] = "failed"
                snap["lastError"] = exhausted
                LOGGER.error("tunnel public health failed; %s", exhausted)
                self._emit("failed", ok=False)
            else:
                snap["lastError"] = exhausted
            return self.snapshot()

        if failures < self._failure_threshold:
            snap["state"] = "recovering" if prev_state == "recovering" else "unhealthy"
            if prev_state == "healthy" or prev_state == "starting":
                LOGGER.warning(
                    "tunnel public health probe failed (%d/%d): %s",
                    failures,
                    self._failure_threshold,
                    error,
                )
                self._emit("unreachable", ok=False)
            return self.snapshot()

        # Threshold reached and restart budget remains: enforce cooldown.
        now_mono = time.monotonic()
        if (
            self._last_restart_mono
            and (now_mono - self._last_restart_mono) < self._restart_cooldown
        ):
            snap["state"] = "recovering" if episode_restarts else "unhealthy"
            return self.snapshot()

        self._last_restart_mono = now_mono
        snap["lastRestartAt"] = now_iso
        snap["lastRestartError"] = None
        LOGGER.warning(
            "tunnel public health unhealthy (%s); restarting tunnel daemon (%d/%d)",
            error,
            episode_restarts + 1,
            self._max_restarts,
        )
        try:
            restart_ok, restart_detail = await asyncio.to_thread(self._restart_fn)
        except Exception as exc:
            restart_ok, restart_detail = False, f"{type(exc).__name__}: {exc}"
        if restart_ok:
            snap["state"] = "recovering"
            snap["restarts"] = int(snap.get("restarts") or 0) + 1
            snap["episodeRestarts"] = episode_restarts + 1
            snap["consecutiveFailures"] = 0
            snap["lastRestartError"] = None
            self._emit(
                "restarted",
                ok=True,
                extra={"detail": restart_detail, "restartAttempt": episode_restarts + 1},
            )
        else:
            snap["state"] = "failed"
            snap["lastRestartError"] = restart_detail
            LOGGER.error("tunnel daemon restart failed: %s", restart_detail)
            self._emit("restart_failed", ok=False, extra={"detail": restart_detail})
        return self.snapshot()
