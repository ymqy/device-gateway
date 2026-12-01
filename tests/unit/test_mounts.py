"""Unit tests for MountManager: JSON-RPC -32601 ping & ToolAnnotations overrides."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import mcp.types as types
import pytest
from mcp.shared.exceptions import MCPError

from device_gateway.core.config import Config, MountConfig
from device_gateway.mounts.manager import ERR_METHOD_NOT_FOUND, MountManager, _Mount


@pytest.mark.asyncio
async def test_watch_survives_ping_not_found(monkeypatch):
    monkeypatch.setattr("device_gateway.mounts.manager.WATCH_INTERVAL", 0.02)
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
