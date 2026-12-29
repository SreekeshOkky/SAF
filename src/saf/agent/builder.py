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
from pydantic_ai import Agent, DeferredToolRequests, RunContext, StructuredDict, Tool
from pydantic_ai.models import Model, infer_model
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.grok import grok_model_profile
from pydantic_ai.providers import Provider, infer_provider_class
from pydantic_ai.providers.openai import OpenAIProvider

from ..config.models import SAFConfig
from ..providers import (
    PLACEHOLDER_KEY,
    SESSION_HEADER,
    TOOL_CALL_HEADER,
    canonical_provider,
    uses_openai_compatible_api,
)
from ..sandbox.files import OUTPUT_FOLDER
from ..tracing import agent_instrumentation, trace_headers
from . import capabilities
from .gateway_tools import GatewayToolset
from .history import trimming
from .link import Link, as_link

GATEWAY_HOST = "http://saf-gateway"
EXECUTOR_HOST = "http://saf-executor"


# The session the current agent run belongs to. Sent to the gateway on every
# model call so it can enforce per-session budgets.
CURRENT_SESSION: ContextVar[str] = ContextVar("saf_session", default="default")


async def _tag_session(request: httpx2.Request | httpx.Request) -> None:
    request.headers[SESSION_HEADER] = CURRENT_SESSION.get()
    request.headers.update(trace_headers())


def gateway_http_client(gateway: Path | Link, timeout: float = 600.0) -> httpx2.AsyncClient:
    link = as_link(gateway)
    assert link is not None
    return httpx2.AsyncClient(
        transport=link.httpx2_transport(),
        headers=link.headers,
        timeout=httpx2.Timeout(timeout, connect=10.0),
        event_hooks={"request": [_tag_session]},
    )


def _httpx_client(link: Link, timeout: float) -> httpx.AsyncClient:
    """The same client for the Groq SDK, which takes only ``httpx``, not ``httpx2``."""
    client = link.client(timeout)
    client.event_hooks = {"request": [_tag_session]}
    return client


def gateway_provider_factory(
    http_client: httpx2.AsyncClient | httpx.AsyncClient, base: str = GATEWAY_HOST
):
    """Return a Pydantic AI provider factory that points every provider at the gateway."""

    def factory(name: str) -> Provider[Any]:
        cls = infer_provider_class(name)
        return cls(  # type: ignore[call-arg]
            base_url=f"{base}/llm/{canonical_provider(name)}",
            api_key=PLACEHOLDER_KEY,
            http_client=http_client,
        )

    return factory


def build_model(config: SAFConfig, gateway: Path | Link) -> Model:
    link = as_link(gateway)
    assert link is not None
    provider_name, model_name = config.model_name.split(":", 1)
    provider = canonical_provider(provider_name)
    timeout = config.gateway.timeout
    if provider == "groq":
        factory = gateway_provider_factory(_httpx_client(link, timeout), link.url)
        return infer_model(config.model_name, provider_factory=factory)
    client = gateway_http_client(link, timeout=timeout)
    if uses_openai_compatible_api(provider):
        profile = grok_model_profile(model_name) if provider == "xai" else None
        return OpenAIChatModel(
            model_name,
            provider=OpenAIProvider(
                base_url=f"{link.url}/llm/{provider}",
                api_key=PLACEHOLDER_KEY,
                http_client=client,
            ),
            profile=profile,
        )
    return infer_model(
        config.model_name, provider_factory=gateway_provider_factory(client, link.url)
    )


def _file_names(files: list[dict[str, Any]], limit: int = 2000) -> str:
    """The code chose the names, so they are cut like its other output."""
    names: list[str] = []
    for f in files:
        name = f"{f['path'].partition('/')[2]} ({f['bytes']} bytes)"
        if names and sum(map(len, names)) + len(name) > limit:
            names.append(f"and {len(files) - len(names)} more")
            break
        names.append(name)
    return ", ".join(names)


def format_result(result: dict[str, Any]) -> str:
    parts = [f"exit code: {result.get('exit_code')}"]
    if result.get("timed_out"):
        parts.append("the run hit the time limit and was stopped")
    for stream in ("stdout", "stderr"):
        text = result.get(stream) or ""
        if text or stream == "stdout":
            note = " (cut at the output limit)" if result.get(f"{stream}_truncated") else ""
            parts.append(f"{stream}{note}:\n{text}")
    if files := result.get("files"):
        parts.append(f"files given to the user: {_file_names(files)}")
    if notes := result.get("file_notes"):
        parts.append("files not given to the user:\n" + "\n".join(notes))
    return "\n".join(parts)


def run_python_tool(config: SAFConfig, executor: Path | Link) -> Tool[Any]:
    """``executor`` is the executor's socket, or in the cluster profile the gateway,
    which checks the call and queues it for the executor pool."""
    link = as_link(executor, EXECUTOR_HOST)
    assert link is not None
    sandbox = config.sandbox
    assert sandbox is not None and config.tools.run_python is not None
    lim = sandbox.limits
    installed = (
        f"Installed besides the standard library: {', '.join(sandbox.packages)}."
        if sandbox.packages
        else "Only the standard library is guaranteed to be installed."
    )
    lines = [
        "Run a Python 3 program in an isolated sandbox and return its exit code and output.",
        "Print every result you need; only stdout and stderr come back.",
        f"The sandbox has no network, {lim.memory} of memory, a {lim.timeout:g} second time limit, "
        f"and a writable /tmp that is wiped after the run. {installed} "
        "Nothing persists between runs.",
    ]
    if sandbox.files:
        lines[1] = (
            "Print every result you need to see. To give the user a file, such as a chart or a "
            f"CSV, write it to {OUTPUT_FOLDER} (at most {sandbox.files.max_files} files and "
            f"{sandbox.files.max_bytes} bytes per run). The user gets the files; you get only "
            "their names, and later runs cannot read them."
        )
    if sandbox.mounts:
        lines.append("Read-only input files: " + ", ".join(m.dst for m in sandbox.mounts) + ".")
    if config.tools.run_python.description:
        lines.append(config.tools.run_python.description)

    # In the cluster profile the gateway may wait for a second executor to run it.
    wait = lim.timeout + 90 if link.socket is not None else config.job_wait + 30

    async def run_python(ctx: RunContext[Any], code: str) -> str:
        headers = {
            **trace_headers(),
            SESSION_HEADER: CURRENT_SESSION.get(),
            TOOL_CALL_HEADER: ctx.tool_call_id or "",
        }
        async with link.client(timeout=wait) as client:
            response = await client.post(
                "/jobs", json={"code": code, "session_id": CURRENT_SESSION.get()}, headers=headers
            )
        if response.status_code != 200:
            try:
                reason = response.json()["error"]
            except (ValueError, KeyError, TypeError):
                reason = response.text or f"HTTP {response.status_code}"
            return f"the sandbox could not run this code: {reason}"
        return format_result(response.json())

    return Tool(
        run_python,
        name="run_python",
        description="\n".join(lines),
        requires_approval=config.needs_approval("run_python"),
    )


def can_pause(config: SAFConfig) -> bool:
    """True when some tool may need approval, so a run can end waiting for a person."""
    return (
        (config.run_python_enabled and config.needs_approval("run_python"))
        or config.has_gateway_tools
        or bool(config.agent.get("capabilities"))  # some, like Permissions, ask as well
    )


def build_agent(
    config: SAFConfig,
    gateway_socket: Path | Link,
    executor_socket: Path | Link | None = None,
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
        toolsets.append(GatewayToolset(as_link(gateway_socket), CURRENT_SESSION))
    extra: dict[str, Any] = {}
    if can_pause(config):
        schema = spec.get("output_schema")
        base = StructuredDict(schema) if schema is not None else str
        extra["output_type"] = [base, DeferredToolRequests]
    model = model or build_model(config, gateway_socket)
    # These come after the spec's own, so a capability there that shortens chats is asked first.
    added: list[Any] = []
    if config.history is not None:
        added += trimming(config.history, model, capabilities.names_in(spec))
    if config.tracing is not None:
        link = as_link(gateway_socket)
        assert link is not None
        added.append(agent_instrumentation(config, link, CURRENT_SESSION.get))
    return Agent.from_spec(
        spec,
        model=model,
        tools=tools,
        toolsets=toolsets,
        capabilities=added,
        capability_namespace=capabilities.namespace(),
        **extra,
    )
