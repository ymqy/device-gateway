"""Unit tests for MountManager: JSON-RPC -32601 ping & ToolAnnotations overrides."""

from __future__ import annotations

import asyncio
import ctypes
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import mcp.types as types
import pytest
from mcp.shared.exceptions import MCPError

from device_gateway.core.config import Config, MountConfig
from device_gateway.mounts import ERR_METHOD_NOT_FOUND, MountManager, _Mount


@pytest.mark.asyncio
async def test_watch_survives_ping_not_found(monkeypatch):
    monkeypatch.setattr("device_gateway.mounts.WATCH_INTERVAL", 0.02)
    mgr = MountManager(Config())
    mount = _Mount(prefix="noping", cfg=MountConfig(command="echo"))
    session = MagicMock()
    session.send_ping = AsyncMock(side_effect=MCPError(ERR_METHOD_NOT_FOUND, "Method not found"))

    watch_task = asyncio.create_task(mgr._watch(mount, session))
    await asyncio.sleep(0.15)
    assert not watch_task.done()
    mount.dead.set()
    await asyncio.wait_for(watch_task, timeout=1.0)


@pytest.mark.asyncio
async def test_sync_tools_applies_annotation_overrides():
    cfg = Config(
        mounts={
            "ext": MountConfig(
                command="echo",
                readOnlyTools=["list_items"],
                destructiveTools=["drop_item"],
            )
        }
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["ext"]
    raw_tools = [
        types.Tool(name="list_items", description="list", input_schema={"type": "object"}),
        types.Tool(name="drop_item", description="drop", input_schema={"type": "object"}),
        types.Tool(
            name="keep_src",
            description="keep",
            input_schema={"type": "object"},
            annotations=types.ToolAnnotations(read_only_hint=True),
        ),
    ]
    session = MagicMock()
    session.list_tools = AsyncMock(return_value=SimpleNamespace(tools=raw_tools))
    await mgr._sync_tools(mount, session)

    by_name = {t.name: t for t in mount.tools}
    assert by_name["ext.list_items"].annotations.read_only_hint is True
    assert by_name["ext.list_items"].annotations.destructive_hint is False
    assert by_name["ext.drop_item"].annotations.destructive_hint is True
    assert by_name["ext.drop_item"].annotations.read_only_hint is False
    assert by_name["ext.keep_src"].annotations.read_only_hint is True
    assert by_name["ext.keep_src"].annotations.destructive_hint is False


def test_stdio_params_disclaim_toggle(monkeypatch):
    mount_on = _Mount(prefix="gui", cfg=MountConfig(command="~/bin/lcu", args=["mcp"]))
    mount_off = _Mount(
        prefix="gui", cfg=MountConfig(command="lcu", args=["mcp"], disclaim=False)
    )

    monkeypatch.setattr("device_gateway.mounts.sys.platform", "darwin")
    p_on = MountManager._stdio_params(mount_on)
    assert p_on.command == sys.executable
    assert p_on.args[0:2] == ["-m", "device_gateway.mounts"]
    assert p_on.args[2].endswith("/bin/lcu") and not p_on.args[2].startswith("~")
    assert p_on.args[3:] == ["mcp"]
    p_off = MountManager._stdio_params(mount_off)
    assert p_off.command == "lcu"
    assert p_off.args == ["mcp"]

    monkeypatch.setattr("device_gateway.mounts.sys.platform", "linux")
    p_linux = MountManager._stdio_params(mount_on)
    assert p_linux.command.endswith("/bin/lcu") and not p_linux.command.startswith("~")
    assert p_linux.args == ["mcp"]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_disclaim_spawns_self_responsible_process():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.responsibility_get_pid_responsible_for_pid.argtypes = [ctypes.c_int]
    lib.responsibility_get_pid_responsible_for_pid.restype = ctypes.c_int

    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "device_gateway.mounts", "/bin/sleep", "0.4"]
    )
    try:
        time.sleep(0.15)
        rpid = lib.responsibility_get_pid_responsible_for_pid(proc.pid)
        assert rpid == proc.pid
    finally:
        assert proc.wait(timeout=5) == 0


def test_disclaim_preserves_venv_for_python_sys_executable():
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "device_gateway.mounts",
            sys.executable,
            "-c",
            "import mcp; print('ok')",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "ok"


def test_gateway_instructions_guide_lcu_gui_and_reset():
    from device_gateway.server import _INSTRUCTIONS

    assert "gui.js" in _INSTRUCTIONS
    assert "gui.js_reset" in _INSTRUCTIONS
    assert "cua.getState()" in _INSTRUCTIONS


@pytest.mark.asyncio
async def test_sync_tools_appends_description_note():
    cfg = Config(
        mounts={
            "gui": MountConfig(
                command="lcu",
                args=["mcp"],
                descriptionNote="auto-resets after 5 min idle",
            )
        }
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    session = MagicMock()
    session.list_tools = AsyncMock(
        return_value=SimpleNamespace(
            tools=[types.Tool(name="js", description="Run JS", input_schema={"type": "object"})]
        )
    )
    await mgr._sync_tools(mount, session)
    assert "[gateway note] auto-resets after 5 min idle" in mount.tools[0].description


@pytest.mark.asyncio
async def test_mount_auto_resets_after_idle_gap(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("device_gateway.mounts.time.monotonic", lambda: now[0])

    cfg = Config(
        mounts={
            "gui": MountConfig(
                command="lcu",
                args=["mcp"],
                resetTool="js_reset",
                idleResetSeconds=300,
            )
        }
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    calls: list[tuple[str, dict]] = []

    async def fake_call_tool(name: str, arguments: dict):
        calls.append((name, arguments))
        return types.CallToolResult(content=[types.TextContent(type="text", text="ok")])

    session = MagicMock()
    session.call_tool = AsyncMock(side_effect=fake_call_tool)
    mount.session = session
    mount.all_tool_map = {"gui.js": "js", "gui.js_reset": "js_reset"}
    mount.tool_map = dict(mount.all_tool_map)

    # First call: clean mount -> no pre-reset
    await mgr.call(mount, "js", {"code": "1"})
    assert calls == [("js", {"code": "1"})]

    # Call within idle window (100s < 300s) -> no pre-reset
    now[0] = 200.0
    await mgr.call(mount, "js", {"code": "2"})
    assert calls == [("js", {"code": "1"}), ("js", {"code": "2"})]

    # Call past idle window (200 + 305 >= 300) -> auto-resets first
    now[0] = 505.0
    await mgr.call(mount, "js", {"code": "3"})
    assert calls == [
        ("js", {"code": "1"}),
        ("js", {"code": "2"}),
        ("js_reset", {}),
        ("js", {"code": "3"}),
    ]

    # Explicit reset clears dirty flag, so subsequent idle call does NOT double-reset
    now[0] = 510.0
    await mgr.call(mount, "js_reset", {})
    now[0] = 900.0
    await mgr.call(mount, "js", {"code": "4"})
    assert calls[-2:] == [("js_reset", {}), ("js", {"code": "4"})]


def test_disclaim_resolve_mount_executable_expands_tilde(tmp_path, monkeypatch):
    from device_gateway.mounts import resolve_mount_executable

    monkeypatch.setenv("HOME", str(tmp_path))
    exe = tmp_path / "my-lcu"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    assert resolve_mount_executable("~/my-lcu") == str(exe)


@pytest.mark.asyncio
async def test_watch_releases_idle_without_another_gui_call(monkeypatch):
    monkeypatch.setattr("device_gateway.mounts.WATCH_INTERVAL", 0.01)
    cfg = Config(
        mounts={"gui": MountConfig(command="lcu", resetTool="js_reset", idleResetSeconds=300)}
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    session = MagicMock()
    session.call_tool = AsyncMock(return_value=types.CallToolResult(content=[]))
    session.send_ping = AsyncMock(side_effect=MCPError(ERR_METHOD_NOT_FOUND, "No ping"))
    mount.session = session
    mount.status = "connected"
    mount.all_tool_map = {"gui.js": "js", "gui.js_reset": "js_reset"}
    await mgr.call(mount, "js", {"code": "1"})
    mount.last_used_at = time.monotonic() - 301
    async with mount.lock:
        task = asyncio.create_task(mgr._watch(mount, session))
        await asyncio.sleep(0.04)
        assert session.call_tool.await_count == 1
        assert not (await mgr.release())["ok"]
    try:
        await asyncio.sleep(0.08)
        assert session.call_tool.await_count == 2
        session.call_tool.assert_awaited_with("js_reset", {})
        assert mgr.statuses()[0]["sessionState"] == "released"
    finally:
        mount.dead.set()
        await asyncio.wait_for(task, timeout=1)


@pytest.mark.asyncio
async def test_failed_reset_keeps_dirty_and_manual_release_retries():
    cfg = Config(
        mounts={"gui": MountConfig(command="lcu", resetTool="js_reset", idleResetSeconds=300)}
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    mount.status = "connected"
    session = MagicMock()
    session.call_tool = AsyncMock(
        side_effect=[
            types.CallToolResult(content=[]),
            types.CallToolResult(content=[], is_error=True),
            types.CallToolResult(content=[]),
        ]
    )
    mount.session = session
    mount.all_tool_map = {"gui.js": "js", "gui.js_reset": "js_reset"}
    await mgr.call(mount, "js", {"code": "1"})
    assert not (await mgr.release())["ok"]
    assert mount.dirty
    assert (await mgr.release())["ok"]
    assert not mount.dirty


@pytest.mark.asyncio
async def test_cancelled_gui_call_stays_dirty():
    cfg = Config(
        mounts={"gui": MountConfig(command="lcu", resetTool="js_reset", idleResetSeconds=300)}
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    session = MagicMock()
    session.call_tool = AsyncMock(side_effect=asyncio.CancelledError)
    mount.session = session
    with pytest.raises(asyncio.CancelledError):
        await mgr.call(mount, "js", {"code": "1"})
    assert mount.dirty
    assert mount.last_used_at is not None


@pytest.mark.asyncio
async def test_console_release_routes_exact_node():
    from device_gateway.console.routes import handle_console_action

    local = MagicMock()
    local.release = AsyncMock(return_value={"ok": True})
    registry = MagicMock()
    registry.control_remote_task = AsyncMock(return_value={"ok": True})
    for node in ("macmini", "macbook"):
        ok, err = await handle_console_action(
            action="release_gui",
            form={"node_name": node, "session_revision": "nonce"},
            db=MagicMock(),
            job_manager=MagicMock(),
            workflow_manager=MagicMock(),
            mounts=local,
            node_registry=registry,
            hub_self_name="macmini",
        )
        assert ok and not err
    local.release.assert_awaited_once_with("gui", expected_revision="nonce")
    registry.control_remote_task.assert_awaited_once_with(
        "macbook", "release_gui", "nonce", timeout=125.0
    )


@pytest.mark.asyncio
async def test_inflight_call_status_and_release():
    cfg = Config(
        mounts={"gui": MountConfig(command="lcu", resetTool="js_reset", idleResetSeconds=300)}
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    mount.status = "connected"
    mount.all_tool_map = {"gui.js": "js", "gui.js_reset": "js_reset"}
    entered = asyncio.Event()
    exit_call = asyncio.Event()

    async def call(name, args):
        entered.set()
        await exit_call.wait()
        return types.CallToolResult(content=[])

    session = MagicMock()
    session.call_tool = AsyncMock(side_effect=call)
    mount.session = session
    task = asyncio.create_task(mgr.call(mount, "js", {"code": "1"}))
    await entered.wait()
    try:
        assert mgr.statuses()[0]["sessionState"] == "busy"
        assert mgr.statuses()[0]["releaseInSeconds"] is None
        assert not (await mgr.release())["ok"]
    finally:
        exit_call.set()
        await task
    assert mgr.statuses()[0]["sessionState"] == "idle"


@pytest.mark.asyncio
async def test_gui_task_handle_prevents_stale_or_cross_task_reset():
    import json

    cfg = Config(
        mounts={"gui": MountConfig(command="lcu", resetTool="js_reset", idleResetSeconds=30)}
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    session = MagicMock()
    session.list_tools = AsyncMock(
        return_value=SimpleNamespace(
            tools=[
                types.Tool(
                    name="js",
                    input_schema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                ),
                types.Tool(
                    name="js_reset",
                    input_schema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                ),
            ]
        )
    )
    session.call_tool = AsyncMock(return_value=types.CallToolResult(content=[]))
    mount.session = session
    mount.status = "connected"
    await mgr._sync_tools(mount, session)
    assert "gui_session_id" in mgr.inspect_tools(tool_name="gui.js")["input_schema"]["properties"]
    first = await mgr.call_tool("gui.session_begin", {})
    a = json.loads(first.content[0].text)["gui_session_id"]
    assert (await mgr.call_tool("gui.session_begin", {})).is_error
    assert (await mgr.call_tool("gui.js", {"code": "1"})).is_error
    assert (await mgr.call_tool("gui.js_reset", {})).is_error
    assert not (await mgr.call_tool("gui.js", {"code": "1", "gui_session_id": a})).is_error
    session.call_tool.assert_awaited_with("js", {"code": "1"})
    assert not (await mgr.call_tool("gui.js_reset", {"gui_session_id": a})).is_error
    second = await mgr.call_any("gui.session_begin")
    b = json.loads(second.content[0].text)["gui_session_id"]
    assert a != b
    assert (await mgr.call_any("gui.js_reset", {"gui_session_id": a})).is_error
    assert mount.gui_session_id == b
    assert not (await mgr.call_tool("gui.js", {"code": "2", "gui_session_id": b})).is_error
    mount.last_used_at = time.monotonic() - 301
    assert (await mgr.call_tool("gui.js", {"code": "must not run", "gui_session_id": b})).is_error
    session.call_tool.assert_awaited_with("js_reset", {})
    assert mount.gui_session_id is None


def test_gui_session_handle_not_in_audit_args():
    from device_gateway.server import summarize_args

    args = {"gui_session_id": "example-secret", "code": "1"}
    assert "example-secret" not in str(summarize_args("gui.js", args, False))
    assert "example-secret" not in str(
        summarize_args("mount.call", {"tool": "gui.js", "arguments": args}, False)
    )


@pytest.mark.asyncio
async def test_cancelled_request_keeps_gui_busy_until_downstream_returns():
    cfg = Config(mounts={"gui": MountConfig(command="lcu", resetTool="js_reset")})
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    mount.status = "connected"
    mount.all_tool_map = {"gui.js": "js", "gui.js_reset": "js_reset"}
    started, finish = asyncio.Event(), asyncio.Event()

    async def downstream(name, args):
        if name == "js":
            started.set()
            await finish.wait()
        return types.CallToolResult(content=[])

    session = MagicMock()
    session.call_tool = AsyncMock(side_effect=downstream)
    mount.session = session
    call = asyncio.create_task(mgr.call(mount, "js", {"code": "a"}))
    await started.wait()
    assert (await mgr.call(mount, "js", {"code": "must not run"})).is_error
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert mount.lock.locked()
    assert not (await mgr.release())["ok"]
    finish.set()
    await asyncio.gather(*list(mgr._gui_calls), return_exceptions=True)
    assert (await mgr.release())["ok"]
    assert [c.args[0] for c in session.call_tool.await_args_list] == ["js", "js_reset"]


@pytest.mark.asyncio
async def test_stale_console_revision_and_application_reset_failure():
    cfg = Config(mounts={"gui": MountConfig(command="lcu", resetTool="js_reset")})
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    mount.status = "connected"
    mount.all_tool_map = {"gui.js": "js", "gui.js_reset": "js_reset"}
    session = MagicMock()
    session.call_tool = AsyncMock(return_value=types.CallToolResult(content=[]))
    mount.session = session
    await mgr.call(mount, "js", {"code": "a"})
    rev = mount.revision
    assert (await mgr.release(expected_revision=rev))["ok"]
    await mgr.call(mount, "js", {"code": "b"})
    assert not (await mgr.release(expected_revision=rev))["ok"]
    session.call_tool.return_value = types.CallToolResult(
        content=[types.TextContent(type="text", text='{"ok":false,"error":"failed"}')]
    )
    assert not (await mgr.release(expected_revision=mount.revision))["ok"]
    assert mount.dirty


@pytest.mark.asyncio
async def test_cancellation_during_pre_reset_does_not_dispatch_js():
    cfg = Config(
        mounts={"gui": MountConfig(command="lcu", resetTool="js_reset", idleResetSeconds=30)}
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["gui"]
    mount.all_tool_map = {"gui.js": "js", "gui.js_reset": "js_reset"}
    started, finish = asyncio.Event(), asyncio.Event()

    async def downstream(name, args):
        if name == "js_reset":
            started.set()
            await finish.wait()
        return types.CallToolResult(content=[])

    session = MagicMock()
    session.call_tool = AsyncMock(side_effect=downstream)
    mount.session = session
    mount.dirty = True
    mount.last_used_at = time.monotonic() - 31
    call = asyncio.create_task(mgr.call(mount, "js", {"code": "must not run"}))
    await started.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    finish.set()
    await asyncio.gather(*list(mgr._gui_calls), return_exceptions=True)
    assert [c.args[0] for c in session.call_tool.await_args_list] == ["js_reset"]


@pytest.mark.asyncio
async def test_custom_mount_reset_preserves_arguments():
    cfg = Config(mounts={"custom": MountConfig(command="fake", resetTool="reset")})
    mgr = MountManager(cfg)
    mount = mgr._mounts["custom"]
    session = MagicMock()
    session.call_tool = AsyncMock(return_value=types.CallToolResult(content=[]))
    mount.session = session
    await mgr.call(mount, "reset", {"target": "fixture"})
    session.call_tool.assert_awaited_once_with("reset", {"target": "fixture"})


def test_remote_mount_config_validation():
    remote = MountConfig(
        url="http://100.64.1.186:8765/mcp",
        headers={"Authorization": "Bearer secret-token"},
        readOnlyTools=["screenshot"],
    )
    assert remote.is_remote is True
    assert MountConfig(command="lcu", args=["mcp"]).is_remote is False

    with pytest.raises(ValueError, match="either command or url"):
        MountConfig()
    with pytest.raises(ValueError, match="both command and url"):
        MountConfig(command="lcu", url="http://100.64.1.186:8765/mcp")
    with pytest.raises(ValueError, match="absolute http"):
        MountConfig(url="ws://100.64.1.186:8765/mcp")
    with pytest.raises(ValueError, match="args and env"):
        MountConfig(url="http://100.64.1.186:8765/mcp", args=["--foo"])
    with pytest.raises(ValueError, match="headers are only valid"):
        MountConfig(command="lcu", headers={"Authorization": "Bearer x"})


@pytest.mark.asyncio
async def test_remote_http_mount_opens_streamable_http_transport(monkeypatch):
    import contextlib

    captured: dict[str, object] = {}

    @contextlib.asynccontextmanager
    async def fake_http_client(headers=None):
        captured["headers"] = headers
        yield "fake-client"

    @contextlib.asynccontextmanager
    async def fake_streamable(url, *, http_client=None):
        captured["url"] = url
        captured["http_client"] = http_client
        yield ("read-stream", "write-stream")

    monkeypatch.setattr("device_gateway.mounts.create_mcp_http_client", fake_http_client)
    monkeypatch.setattr("device_gateway.mounts.streamable_http_client", fake_streamable)

    cfg = Config(
        mounts={
            "android": MountConfig(
                url="http://100.64.1.186:8765/mcp",
                headers={"Authorization": "Bearer phone-token"},
            )
        }
    )
    mgr = MountManager(cfg)
    mount = mgr._mounts["android"]
    async with mgr._open_transport(mount) as streams:
        assert streams == ("read-stream", "write-stream")

    assert captured == {
        "headers": {"Authorization": "Bearer phone-token"},
        "url": "http://100.64.1.186:8765/mcp",
        "http_client": "fake-client",
    }


async def test_oauth_refresh_auth_rotates_and_persists_tokens(tmp_path, monkeypatch):
    import json

    import httpx2

    from device_gateway.core.config import MountOAuthConfig
    from device_gateway.mounts import _OAuthRefreshAuth

    token_file = tmp_path / "oauth" / "android.json"
    token_file.parent.mkdir(parents=True)
    token_file.write_text(
        json.dumps(
            {
                "access_token": "old-access",
                "refresh_token": "old-refresh",
                "expires_at": 1.0,
            }
        ),
        encoding="utf-8",
    )

    refresh_calls: list[dict[str, str]] = []

    def refresh_handler(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == "https://phone.example.ts.net/oauth/token"
        form = dict(p.split("=", 1) for p in request.content.decode().split("&"))
        refresh_calls.append(form)
        return httpx2.Response(
            200,
            json={
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_in": 3600,
            },
        )

    orig_async_client = httpx2.AsyncClient

    def fake_async_client(**kwargs):
        kwargs["transport"] = httpx2.MockTransport(refresh_handler)
        return orig_async_client(**kwargs)

    monkeypatch.setattr("device_gateway.mounts.httpx2.AsyncClient", fake_async_client)

    auth = _OAuthRefreshAuth(
        MountOAuthConfig(
            tokenUrl="https://phone.example.ts.net/oauth/token",
            clientId="cid-1",
            tokenFile=str(token_file),
        )
    )

    seen_auth: list[str] = []

    def mcp_handler(request: httpx2.Request) -> httpx2.Response:
        seen_auth.append(request.headers.get("Authorization", ""))
        return httpx2.Response(200, json={"ok": True})

    async with orig_async_client(transport=httpx2.MockTransport(mcp_handler), auth=auth) as client:
        resp = await client.post("https://phone.example.ts.net/mcp", json={})
        assert resp.status_code == 200

    assert seen_auth == ["Bearer new-access"]
    assert refresh_calls == [
        {"grant_type": "refresh_token", "refresh_token": "old-refresh", "client_id": "cid-1"}
    ]
    saved = json.loads(token_file.read_text(encoding="utf-8"))
    assert saved["access_token"] == "new-access"
    assert saved["refresh_token"] == "new-refresh"
    assert saved["expires_at"] > 1.0


async def test_virtual_remote_node_registration_and_dispatch(tmp_path):
    import mcp.types as types
    import pytest

    from device_gateway.core import json_tool_result
    from device_gateway.core.config import Config, RemoteNodeConfig
    from device_gateway.core.db import GatewayDB
    from device_gateway.nodes import NodeRegistry

    cfg = Config(
        remoteNodes={
            "android": RemoteNodeConfig(
                url="https://droidbridge.tail.ts.net/mcp",
                resolveIp="100.64.1.106",
                osName="Android",
                readOnlyTools=["context"],
            )
        }
    )
    assert "android" in cfg.remoteNodes
    with pytest.raises(ValueError):
        Config(remoteNodes={"bad node!": RemoteNodeConfig(url="https://example.com/mcp")})

    db = GatewayDB(tmp_path / "gw.db")
    try:
        reg = NodeRegistry(db)
        seen_calls: list[tuple[str, dict, str]] = []

        async def handler(tool_name: str, args: dict, hub_mode: str) -> types.CallToolResult:
            seen_calls.append((tool_name, args, hub_mode))
            return json_tool_result({"ok": True, "tool": tool_name})

        tool = types.Tool(
            name="context",
            description="Device context",
            input_schema={"type": "object", "properties": {}},
            annotations=types.ToolAnnotations(read_only_hint=True),
        )
        await reg.register_virtual_node(
            "android",
            version="DroidBridge 0.9.9",
            tools=[tool],
            read_only_tools={"context"},
            device_info={
                "os": {"platform": "Android", "productVersion": ""},
                "hostname": "android",
            },
            call_handler=handler,
            rule_files=["~/rules/android.md"],
            instructions="REMOTE-MCP-RULES",
        )

        assert reg.is_online("android")
        assert reg.is_virtual_node("android")
        assert reg.get_virtual_rule_sources("android") == (
            ["~/rules/android.md"],
            "REMOTE-MCP-RULES",
        )
        assert reg.is_remote_tool_read_only("android", "context", {})
        snap = {n["name"]: n for n in reg.fleet_snapshot()}
        assert snap["android"]["online"] is True
        assert snap["android"]["os"]["platform"] == "Android"
        assert snap["android"]["tool_count"] == 1

        res = await reg.call_tool(
            "android", "context", {"action": "status"}, hub_effective_mode="normal"
        )
        assert not res.is_error
        assert seen_calls == [("context", {"action": "status"}, "normal")]

        # Gateway meta-tools (device.info / mount.tools / mount.call) work on virtual nodes
        assert reg.is_remote_tool_read_only("android", "device.info", {})
        assert reg.is_remote_tool_read_only("android", "mount.tools", {})
        assert reg.is_remote_tool_read_only("android", "mount.call", {"tool": "context"})
        info_res = await reg.call_tool("android", "device.info", {}, hub_effective_mode="normal")
        assert "android" in info_res.content[0].text and "context" in info_res.content[0].text
        tools_res = await reg.call_tool(
            "android", "mount.tools", {"tool": "context"}, hub_effective_mode="normal"
        )
        assert "inputSchema" in tools_res.content[0].text
        call_res = await reg.call_tool(
            "android",
            "mount.call",
            {"tool": "context", "arguments": {"action": "ping"}},
            hub_effective_mode="normal",
        )
        assert not call_res.is_error
        assert seen_calls[-1] == ("context", {"action": "ping"}, "normal")

        await reg.unregister_virtual_node("android")
        assert not reg.is_online("android")
    finally:
        db.close()
