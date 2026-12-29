"""The lethal-trifecta check.

An agent that has (1) access to private data, (2) exposure to content someone
else wrote and (3) a way to send data out can be steered by that content into
sending the data out. See Simon Willison's "The lethal trifecta for AI agents".

``check`` looks at what the config gives the agent and says which of the three
it has. A tool that needs a person's approval does not count as a way out,
because a person sees each call before it runs.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..agent.capabilities import names_in as capability_names
from ..agent.capabilities import on_host
from .models import SAFConfig

# Pydantic AI capabilities that read the web (untrusted content) and can put
# data in a URL the model picks (a way out).
WEB_CAPABILITIES = (
    "WebFetch",
    "WebSearch",
    "web_fetch",
    "web_search",
    "XSearch",
    # pydantic-ai-harness
    "BrowserUse",
    "CDPBrowser",
    "ExaAgent",
    "ExaSearch",
    "FirecrawlSearch",
    "KeenableSearch",
    "PlaywrightBrowser",
    "YouResearch",
    "YouSearch",
)
# Capabilities that can do all three on their own: accounts on other services, MCP
# servers the agent connects to itself, and (in the local profile) this machine.
SERVICE_CAPABILITIES = (
    "MCP",
    "ComputerUse",
    "GitHub",
    "GoogleWorkspace",
    "Linear",
    "Notion",
    "Slack",
    "StackOne",
)


@dataclass
class Trifecta:
    private_data: list[str] = field(default_factory=list)
    untrusted_content: list[str] = field(default_factory=list)
    outbound: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return bool(self.private_data and self.untrusted_content and self.outbound)

    def warning(self) -> str:
        return (
            "lethal trifecta: this agent can read private data ("
            + ", ".join(self.private_data)
            + "), reads content others wrote ("
            + ", ".join(self.untrusted_content)
            + ") and can send data out ("
            + ", ".join(self.outbound)
            + "). Injected text could make it leak the data. Require approval for the "
            "outbound tools (approvals.ask), or remove one of the three."
        )


def _all_approved(config: SAFConfig, server: str, tools: list[str] | None) -> bool:
    """True only if every tool the server can expose needs approval. Tool names are
    known only when the server is running, so a pattern must cover all of
    ``<server>_...`` (like ``*`` or ``<server>_*``), unless ``tools`` names each one."""
    if tools and not any(c in t for t in tools for c in "*?["):
        return all(config.needs_approval(f"{server}_{t}") for t in tools)
    prefix = f"{server}_"
    return any(
        p.endswith("*") and not any(c in p[:-1] for c in "*?[") and prefix.startswith(p[:-1])
        for p in config.approval_patterns
    )


def check(config: SAFConfig) -> Trifecta:
    t = Trifecta()
    if config.sandbox is not None and config.sandbox.mounts and config.run_python_enabled:
        t.private_data.append("sandbox.mounts")

    gh = config.tools.github
    if gh is not None:
        reads = [s for s in gh.allow if s.endswith(".read")]
        if reads:
            t.private_data.append("GitHub " + ", ".join(reads))
        if "issues.read" in gh.allow or "pulls.read" in gh.allow:
            t.untrusted_content.append("GitHub issues and pull requests")
        if "issues.write" in gh.allow:
            writes = [
                n for n in ("github_comment", "github_create_issue") if not config.needs_approval(n)
            ]
            if writes:
                t.outbound.append(", ".join(writes) + " without approval")

    if config.tools.graph is not None:
        t.private_data.append("the infrastructure graph")
    if config.tools.registry is not None:
        # Earlier sessions wrote these scripts; with saving unapproved, an injected
        # prompt could have written them.
        if not config.needs_approval("registry_save"):
            t.untrusted_content.append("registry scripts saved without approval")

    for name, server in config.mcp.items():
        if server.trust.private_data:
            t.private_data.append(f"MCP {name}")
        if server.trust.untrusted_content:
            t.untrusted_content.append(f"MCP {name}")
        if server.trust.can_send and not _all_approved(config, name, server.tools):
            t.outbound.append(f"MCP {name} without approval")

    names = capability_names(config.agent)
    web = [c for c in names if c in WEB_CAPABILITIES]
    if web:
        t.untrusted_content.append(", ".join(web))
        t.outbound.append(", ".join(web))
    # In a stack these reach only gateway.egress.allow, which is counted below.
    services = [c for c in names if c in SERVICE_CAPABILITIES] if not config.is_stack else []
    if services:
        for part in (t.private_data, t.untrusted_content, t.outbound):
            part.append(", ".join(services))
    host = on_host(config.agent) if not config.is_stack else []
    if host:
        t.private_data.append(", ".join(host))
        t.outbound.append(", ".join(host))
    if config.gateway.egress.allow and config.is_stack:
        t.untrusted_content.append("gateway.egress.allow")
        t.outbound.append("gateway.egress.allow")
    return t
