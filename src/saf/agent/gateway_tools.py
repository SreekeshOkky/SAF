"""Tools that run in the gateway (brokered tools and MCP servers), seen from the agent.

The agent lists them from the gateway (again every few seconds, because an MCP
server that was down can come up later) and calls each one with a
``POST`` over the gateway's Unix socket. It never holds their credentials or
connects to an MCP server itself. Tools the gateway marks for approval are
``unapproved`` tools here, so a run pauses with a ``DeferredToolRequests``
output until a person answers.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import SchemaValidator, core_schema

from ..providers import SESSION_HEADER, TOOL_CALL_HEADER
from ..tracing import trace_headers
from .link import Link

LIST_FOR = 5.0  # seconds a tool list is used before asking the gateway again

_ANY = SchemaValidator(schema=core_schema.dict_schema())


class GatewayToolset(AbstractToolset[Any]):
    def __init__(self, link: Link, session: Any, timeout: float = 120.0):
        """``session`` is a ``ContextVar`` holding the current session id."""
        self.link = link
        self.session = session
        self.timeout = timeout
        self._defs: list[dict[str, Any]] | None = None
        self._listed = 0.0

    @property
    def id(self) -> str:
        return "saf-gateway-tools"

    def _client(self) -> httpx.AsyncClient:
        return self.link.client(self.timeout)

    async def _load(self) -> list[dict[str, Any]]:
        if self._defs is None or time.monotonic() - self._listed > LIST_FOR:
            try:
                async with self._client() as client:
                    r = await client.get("/tools")
                r.raise_for_status()
                self._defs = r.json()
            except (httpx.HTTPError, ValueError):
                if self._defs is None:
                    raise
            self._listed = time.monotonic()
        return self._defs

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        tools = {}
        for d in await self._load():
            tool_def = ToolDefinition(
                name=d["name"],
                description=d.get("description") or "",
                parameters_json_schema=d.get("parameters") or {"type": "object"},
                kind="unapproved" if d.get("approval") else "function",
            )
            tools[d["name"]] = ToolsetTool(
                toolset=self, tool_def=tool_def, max_retries=1, args_validator=_ANY
            )
        return tools

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]
    ) -> Any:
        headers = {
            **trace_headers(),
            SESSION_HEADER: self.session.get(),
            TOOL_CALL_HEADER: ctx.tool_call_id or "",
        }
        async with self._client() as client:
            r = await client.post(f"/tools/{name}", json={"args": tool_args}, headers=headers)
        try:
            data = r.json()
        except ValueError:
            data = {"error": r.text[:500]}
        if r.status_code == 200:
            return data.get("result", "")
        if r.status_code == 422:  # the tool refused or failed; let the model try again
            raise ModelRetry(str(data.get("error")))
        return f"error: {data.get('error', r.status_code)}"
