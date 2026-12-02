"""GatewayMCPServer built on `mcp.server.MCPServer` with mounted tool routing."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any, get_type_hints

import mcp.types as types
from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.subscriptions import InMemorySubscriptionBus, ToolsListChanged
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from ..core import json_tool_result
from ..mounts.manager import MountManager


def _bind(fn: Callable[..., Any], *bound_args: Any) -> Callable[..., Any]:
    """Bind leading positional args while preserving signature, hints, and async nature."""
    p = functools.partial(fn, *bound_args)
    hints = get_type_hints(fn)
    sig = inspect.signature(p)

    if inspect.iscoroutinefunction(fn):

        async def bound(*args: Any, **kwargs: Any) -> Any:
            return await p(*args, **kwargs)
    else:

        def bound(*args: Any, **kwargs: Any) -> Any:
            return p(*args, **kwargs)

    bound.__name__ = fn.__name__
    bound.__doc__ = fn.__doc__
    bound.__signature__ = sig  # type: ignore[attr-defined]
    bound.__annotations__ = {k: hints[k] for k in (*sig.parameters, "return") if k in hints}
    return bound


def _sanitize_tool_parameters(schema: dict[str, Any]) -> dict[str, Any]:
    """Simplify Pydantic `T | None` and free-form `object` schemas for Gemini compatibility."""
    out = dict(schema)
    props = out.get("properties")
    if not isinstance(props, dict):
        return out
    required = set(out.get("required") or ())
    cleaned: dict[str, Any] = {}
    for name, raw_prop in props.items():
        if not isinstance(raw_prop, dict):
            cleaned[name] = raw_prop
            continue
        prop = dict(raw_prop)
        any_of = prop.get("anyOf")
        if name not in required and isinstance(any_of, list) and len(any_of) == 2:
            non_null = [b for b in any_of if b != {"type": "null"} and isinstance(b, dict)]
            if len(non_null) == 1 and {"type": "null"} in any_of:
                merged = dict(non_null[0])
                for meta_key in ("title", "description"):
                    if meta_key in prop and meta_key not in merged:
                        merged[meta_key] = prop[meta_key]
                if prop.get("default") is not None and "default" not in merged:
                    merged["default"] = prop["default"]
                prop = merged
        if (
            prop.get("type") == "object"
            and "properties" not in prop
            and prop.get("additionalProperties") is True
        ):
            prop.pop("additionalProperties", None)
        cleaned[name] = prop
    out["properties"] = cleaned
    return out


class _OwnerTokenVerifier(TokenVerifier):
    """Bind all Owner-approved DCR tokens to one session principal on single-owner gateway."""

    def __init__(self, inner: TokenVerifier):
        self._inner = inner

    async def verify_token(self, token: str) -> AccessToken | None:
        info = await self._inner.verify_token(token)
        return info.model_copy(update={"client_id": "owner"}) if info is not None else None


class GatewayMCPServer(MCPServer[None]):
    """Official MCPServer extended to merge mounted stdio MCP tools and structured JSON errors."""

    def __init__(self, *, mounts: MountManager, **kwargs: Any):
        self._mounts = mounts
        self._bus = InMemorySubscriptionBus()
        self._native_names: set[str] = set()
        self._error_hints: dict[str, str] = {}
        super().__init__(subscriptions=self._bus, **kwargs)
        if self._token_verifier is not None:
            self._token_verifier = _OwnerTokenVerifier(self._token_verifier)

    def register_tool(
        self,
        fn: Callable[..., Any],
        *bound_args: Any,
        name: str,
        title: str,
        description: str,
        annotations: ToolAnnotations,
        error_hint: str = "",
    ) -> None:
        target = _bind(fn, *bound_args) if bound_args else fn
        self.add_tool(
            target,
            name=name,
            title=title,
            description=description,
            annotations=annotations,
            structured_output=False,
        )
        if reg := self._tool_manager.get_tool(name):
            reg.parameters = _sanitize_tool_parameters(reg.parameters)
        self._native_names.add(name)
        if error_hint:
            self._error_hints[name] = error_hint

    async def notify_tools_changed(self) -> None:
        await self._bus.publish(ToolsListChanged())

    async def list_tools(self) -> list[types.Tool]:
        return [*(await super().list_tools()), *self._mounts.list_tools()]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[None, Any] | None = None,
    ) -> types.CallToolResult | types.InputRequiredResult:
        if self._mounts.owns_tool(name):
            return await self._mounts.call_tool(name, arguments)
        if name not in self._native_names:
            return json_tool_result({"ok": False, "error": f"unknown tool: {name}"}, is_error=True)
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as exc:
            cause = exc.__cause__
            if cause is not None and not isinstance(cause, ValidationError):
                err = f"{type(cause).__name__}: {cause}"
            else:
                err = str(exc)
            payload: dict[str, Any] = {"ok": False, "error": err}
            if hint := self._error_hints.get(name):
                payload["hint"] = hint
            return json_tool_result(payload)
