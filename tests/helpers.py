"""Shared test fixtures & integration helpers (gateway subprocess + OAuth + MCP)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.parse
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import httpx2 as httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from device_gateway.auth.provider import write_auth_file

SECRET = "ittestsecret"
PASSWORD = "test-owner-pw"
DEVICE = "test-mac"
FAKE_MCP_SERVER = Path(__file__).resolve().parent / "fixtures" / "fake_mcp_server.py"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def git_init_repo(repo: Path, filename: str = "app.txt", content: str = "main\n") -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init"],
        ["config", "user.email", "t@e.st"],
        ["config", "user.name", "T"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", filename], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )
    return repo


@contextlib.contextmanager
def running_gateway(home: Path, *, env_extra=None, password: str = PASSWORD, config_extra=None):
    home.mkdir(parents=True, exist_ok=True)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    config = {
        "port": port,
        "publicBaseUrl": base,
        "pathSecret": SECRET,
        "deviceName": DEVICE,
    }
    config.update(config_extra or {})
    (home / "config.jsonc").write_text(json.dumps(config), encoding="utf-8")
    write_auth_file(home / "auth.json", password)

    env = os.environ.copy()
    env["DG_HOME"] = str(home)
    env.pop("DG_CONFIG", None)
    env.pop("DG_AUTH", None)
    env.update(env_extra or {})

    log = (home / "server.log").open("wb")  # noqa: SIM115 - closed in finally
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "device_gateway", "serve"],
        env=env,
        stdout=log,
        stderr=log,
    )
    ns = SimpleNamespace(base=base, port=port, home=home, proc=proc, log_path=home / "server.log")
    try:
        wait_ready(ns)
        yield ns
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        log.close()


def wait_ready(ns: SimpleNamespace, timeout: float = 25.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        if ns.proc.poll() is not None:
            last = f"server exited early (code {ns.proc.returncode})"
            break
        try:
            r = httpx.get(f"{ns.base}/healthz", timeout=2)
            if r.status_code == 200:
                return
            last = f"status {r.status_code}"
        except Exception as exc:
            last = repr(exc)
        time.sleep(0.25)
    tail = ns.log_path.read_text(errors="replace")[-2000:] if ns.log_path.exists() else ""
    raise RuntimeError(f"server not ready after {timeout}s: {last}\n--- server log ---\n{tail}")


def oauth_register(client: httpx.Client) -> str:
    r = client.post(
        "/register",
        json={
            "redirect_uris": ["https://gemini.example/cb"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "client_name": "pytest-gemini",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["client_id"]
    assert "client_secret" not in body or body.get("client_secret") is None
    return body["client_id"]


def oauth_authorize(client: httpx.Client, client_id: str) -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    r = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://gemini.example/cb",
            "state": "state-42",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": "http://placeholder/mcp",
        },
        follow_redirects=False,
    )
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert f"/{SECRET}/approve?ticket=" in loc
    return urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["ticket"][0], verifier


def oauth_approve(client: httpx.Client, ticket: str, password: str) -> httpx.Response:
    return client.post(
        f"/{SECRET}/approve",
        data={"ticket": ticket, "password": password},
        follow_redirects=False,
    )


def oauth_token(client: httpx.Client, client_id: str, code: str, verifier: str) -> dict:
    r = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": "https://gemini.example/cb",
            "code_verifier": verifier,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def full_oauth_flow(client: httpx.Client, password: str = PASSWORD) -> tuple[dict, str]:
    client_id = oauth_register(client)
    ticket, verifier = oauth_authorize(client, client_id)
    r = oauth_approve(client, ticket, password)
    assert r.status_code == 302, r.text
    code = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["location"]).query)["code"][0]
    return oauth_token(client, client_id, code, verifier), client_id


@contextlib.asynccontextmanager
async def mcp_session(
    gw: SimpleNamespace, token: str | None = "unused", *, init: bool = True
) -> AsyncIterator[ClientSession]:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    async with (
        httpx.AsyncClient(headers=headers, timeout=30) as client,
        streamable_http_client(f"{gw.base}/{SECRET}/mcp", http_client=client) as (read, write),
        ClientSession(read, write) as session,
    ):
        if init:
            await session.initialize()
        yield session


async def call_tool_json(session: ClientSession, tool: str, args: dict) -> dict:
    result = await session.call_tool(tool, args)
    assert not result.is_error, result
    return json.loads(result.content[0].text)


def read_audit_lines(path: Path) -> list[dict]:
    audit_dir = path / "audit" if (path / "audit").is_dir() else path
    if not audit_dir.is_dir():
        return []
    return [
        json.loads(line)
        for f in sorted(audit_dir.glob("*.jsonl"))
        for line in f.read_text(encoding="utf-8").splitlines()
    ]
