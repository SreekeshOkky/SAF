"""Build the Pydantic AI agent from the config, wired to the gateway and executor.

The agent gets a placeholder API key and a provider whose base URL is the
gateway. It never reads a secret reference. Sandboxed tools send jobs to the
executor instead of running code in this process.
"""

from __future__ import annotations

from contextvars import ContextVar
from pathlib import Path
from typing import Any

import httpx
import httpx2
from pydantic_ai import Agent, DeferredToolRequests, StructuredDict, Tool
from pydantic_ai.models import Model, infer_model
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.grok import grok_model_profile
from pydantic_ai.providers import Provider, infer_provider_class
from pydantic_ai.providers.openai import OpenAIProvider

from ..config.models import SAFConfig
from ..providers import (
    OPENAI_COMPATIBLE_ONLY,
    PLACEHOLDER_KEY,
    SESSION_HEADER,
    canonical_provider,
)
from .gateway_tools import GatewayToolset

GATEWAY_HOST = "http://saf-gateway"
EXECUTOR_HOST = "http://saf-executor"


# The session the current agent run belongs to. Sent to the gateway on every
# model call so it can enforce per-session budgets.
CURRENT_SESSION: ContextVar[str] = ContextVar("saf_session", default="default")


async def _tag_session(request: httpx2.Request) -> None:
    request.headers[SESSION_HEADER] = CURRENT_SESSION.get()


def gateway_http_client(socket: Path, timeout: float = 600.0) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.AsyncHTTPTransport(uds=str(socket)),
        timeout=httpx2.Timeout(timeout, connect=10.0),
        event_hooks={"request": [_tag_session]},
    )


def gateway_provider_factory(http_client: httpx2.AsyncClient):
    """Return a Pydantic AI provider factory that points every provider at the gateway."""

    def factory(name: str) -> Provider[Any]:
        cls = infer_provider_class(name)
        return cls(  # type: ignore[call-arg]
            base_url=f"{GATEWAY_HOST}/llm/{canonical_provider(name)}",
            api_key=PLACEHOLDER_KEY,
            http_client=http_client,
        )

    return factory


def _uses_openai_compatible_api(provider: str) -> bool:
    """True when the model must be reached through an OpenAI-compatible Chat API."""
    if provider in OPENAI_COMPATIBLE_ONLY:
        return True
    try:
        infer_provider_class(provider)
    except ValueError:  # a provider Pydantic AI doesn't know, configured in gateway.upstreams
        return True
    return False  # an ImportError (missing extra) propagates with its install hint


def build_model(config: SAFConfig, gateway_socket: Path) -> Model:
    client = gateway_http_client(gateway_socket, timeout=config.gateway.timeout)
    provider_name, model_name = config.model_name.split(":", 1)
    provider = canonical_provider(provider_name)
    if _uses_openai_compatible_api(provider):
        profile = grok_model_profile(model_name) if provider == "xai" else None
        return OpenAIChatModel(
            model_name,
            provider=OpenAIProvider(
                base_url=f"{GATEWAY_HOST}/llm/{provider}",
                api_key=PLACEHOLDER_KEY,
                http_client=client,
            ),
            profile=profile,
        )
    return infer_model(config.model_name, provider_factory=gateway_provider_factory(client))


def format_result(result: dict[str, Any]) -> str:
    parts = [f"exit code: {result.get('exit_code')}"]
    if result.get("timed_out"):
        parts.append("the run hit the time limit and was stopped")
    for stream in ("stdout", "stderr"):
        text = result.get(stream) or ""
        if text or stream == "stdout":
            note = " (cut at the output limit)" if result.get(f"{stream}_truncated") else ""
            parts.append(f"{stream}{note}:\n{text}")
    return "\n".join(parts)


def run_python_tool(config: SAFConfig, executor_socket: Path) -> Tool[Any]:
    sandbox = config.sandbox
    assert sandbox is not None and config.tools.run_python is not None
    lim = sandbox.limits
    lines = [
        "Run a Python 3 program in an isolated sandbox and return its exit code and output.",
        "Print every result you need; only stdout and stderr come back.",
        f"The sandbox has no network, {lim.memory} of memory, a {lim.timeout:g} second time limit, "
        "and a writable /tmp that is wiped after the run. Only the standard library is "
        "guaranteed to be installed. Nothing persists between runs.",
    ]
    if sandbox.mounts:
        lines.append("Read-only input files: " + ", ".join(m.dst for m in sandbox.mounts) + ".")
    if config.tools.run_python.description:
        lines.append(config.tools.run_python.description)

    async def run_python(code: str) -> str:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(executor_socket)),
            timeout=lim.timeout + 60,
        ) as client:
            response = await client.post(
                f"{EXECUTOR_HOST}/jobs", json={"code": code, "session_id": CURRENT_SESSION.get()}
            )
        if response.status_code != 200:
            return f"the sandbox could not run this code: {response.text}"
        return format_result(response.json())

    return Tool(
        run_python,
        name="run_python",
        description="\n".join(lines),
        requires_approval=config.needs_approval("run_python"),
    )


def can_pause(config: SAFConfig) -> bool:
    """True when some tool may need approval, so a run can end waiting for a person."""
    return (config.run_python_enabled and config.needs_approval("run_python")) or (
        config.has_gateway_tools
    )


def build_agent(
    config: SAFConfig,
    gateway_socket: Path,
    executor_socket: Path | None = None,
    model: Model | None = None,
) -> Agent[Any, Any]:
    """Build the agent. ``model`` overrides the gateway-wired model (used in tests)."""
    spec = {k: v for k, v in config.agent.items() if k != "model"}
    tools: list[Tool[Any]] = []
    if config.run_python_enabled:
        if executor_socket is None:
            raise ValueError("run_python is enabled but no executor socket was given")
        tools.append(run_python_tool(config, executor_socket))
    toolsets = []
    if config.has_gateway_tools:
        toolsets.append(GatewayToolset(gateway_socket, CURRENT_SESSION))
    extra: dict[str, Any] = {}
    if can_pause(config):
        schema = spec.get("output_schema")
        base = StructuredDict(schema) if schema is not None else str
        extra["output_type"] = [base, DeferredToolRequests]
    return Agent.from_spec(
        spec,
        model=model or build_model(config, gateway_socket),
        tools=tools,
        toolsets=toolsets,
        **extra,
    )
