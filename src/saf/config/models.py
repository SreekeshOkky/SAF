"""The ``config.yaml`` schema.

The ``agent:`` block is a native Pydantic AI agent spec. Every other top-level
key belongs to SAF and has a safe default, so the smallest valid file is::

    agent:
      model: anthropic:claude-sonnet-5-5
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

from packaging.requirements import InvalidRequirement, Requirement
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..providers import (
    KNOWN_UPSTREAMS,
    Upstream,
    UpstreamOverride,
    canonical_provider,
    provider_of,
)
from .secrets import SecretRef

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgKMG]i?[bB]?|[bB])?\s*$")
_SIZE_FACTORS = {
    "": 1,
    "b": 1,
    "k": 1000,
    "kb": 1000,
    "ki": 1024,
    "kib": 1024,
    "m": 1000**2,
    "mb": 1000**2,
    "mi": 1024**2,
    "mib": 1024**2,
    "g": 1000**3,
    "gb": 1000**3,
    "gi": 1024**3,
    "gib": 1024**3,
}
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m)?\s*$")


def parse_size(value: int | str) -> int:
    """``'256m'`` -> 256000000 (Docker style: m = MB), ``'1MiB'`` -> 1048576."""
    if isinstance(value, int):
        return value
    match = _SIZE_RE.match(value)
    if not match:
        raise ValueError(f"cannot read size {value!r}; use forms like 256m, 1MiB or 1048576")
    number, unit = match.groups()
    return int(float(number) * _SIZE_FACTORS[(unit or "").lower()])


def parse_duration(value: float | int | str) -> float:
    """``'30s'`` -> 30.0, ``'500ms'`` -> 0.5, ``'2m'`` -> 120.0, ``30`` -> 30.0."""
    if isinstance(value, int | float):
        return float(value)
    match = _DURATION_RE.match(value)
    if not match:
        raise ValueError(f"cannot read duration {value!r}; use forms like 30s, 500ms or 2m")
    number, unit = match.groups()
    return float(number) * {"ms": 0.001, "s": 1, "m": 60, None: 1}[unit]


def _canonical_keys(v: Any, what: str) -> Any:
    """Key a provider map by canonical provider name (``google-gla`` -> ``google``)."""
    if not isinstance(v, dict):
        return v
    out: dict[str, Any] = {}
    for name, value in v.items():
        canonical = canonical_provider(str(name))
        if canonical in out:
            raise ValueError(
                f"{what} names provider {canonical!r} twice (as {name!r} and an alias); keep one"
            )
        out[canonical] = value
    return out


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SandboxLimits(_Strict):
    memory: str = "256m"
    cpus: float = 1.0
    pids: int = 128
    timeout: float = 30.0
    output: int = 1024 * 1024
    """Bytes of stdout and of stderr kept from each run; the rest is cut."""
    tmp: str = "64m"
    """Size of the writable, noexec ``/tmp`` inside the sandbox."""

    @field_validator("timeout", mode="before")
    @classmethod
    def _duration(cls, v: Any) -> float:
        return parse_duration(v)

    @field_validator("output", mode="before")
    @classmethod
    def _size(cls, v: Any) -> int:
        return parse_size(v)

    @field_validator("memory", "tmp")
    @classmethod
    def _docker_size(cls, v: str) -> str:
        parse_size(v)
        return v

    @property
    def memory_bytes(self) -> int:
        return parse_size(self.memory)


class Mount(_Strict):
    src: str
    dst: str
    mode: Literal["ro"] = "ro"
    """Mounts are read-only. The agent writes only to the sandbox's temporary ``/tmp``."""

    @field_validator("dst")
    @classmethod
    def _absolute(cls, v: str) -> str:
        if not v.startswith("/"):
            raise ValueError(f"mount destination {v!r} must be an absolute path")
        if v in ("/", "/sandbox", "/tmp", "/proc", "/dev", "/sys"):
            raise ValueError(f"mount destination {v!r} is reserved")
        return v


class SandboxFiles(_Strict):
    """Lets sandboxed code hand files to the user: whatever it leaves in ``/tmp/output``."""

    dir: str = "./outputs"
    """Where they are kept, as ``<dir>/<session>/<run>/<name>``. SAF never deletes them."""
    max_files: int = Field(default=20, ge=1, le=1000)
    """Files per run."""
    max_bytes: int = 10 * 1024 * 1024
    """Bytes per run, all files together. ``limits.tmp`` applies as well."""
    max_total: int = 1024**3
    """Bytes in ``dir``, where each file and folder takes at least 4 KiB.
    When it is full, new files are refused until you clear it."""

    @field_validator("max_bytes", "max_total", mode="before")
    @classmethod
    def _size(cls, v: Any) -> int:
        return parse_size(v)

    @field_validator("max_bytes")
    @classmethod
    def _fits_in_memory(cls, v: int) -> int:
        # The executor holds a run's files in memory, for up to four runs at once.
        if not 0 < v <= 32 * 1024 * 1024:
            raise ValueError("max_bytes must be between 1 byte and 32MiB")
        return v

    @field_validator("max_total")
    @classmethod
    def _room_for_a_file(cls, v: int) -> int:
        if v < 1024 * 1024:
            raise ValueError("max_total must be at least 1MiB")
        return v


class SandboxConfig(_Strict):
    backend: Literal["docker", "subprocess"] = "docker"
    """``docker`` (default): one hardened container per run. ``subprocess``: bubblewrap
    on Linux, for quick local runs without Docker."""
    runtime: Literal["auto", "runsc", "runc"] = "auto"
    """``auto`` uses gVisor (``runsc``) when Docker has it, else hardened ``runc``."""
    allow_runc: bool = False
    """Allow plain ``runc`` outside the ``local`` profile. Off by default."""
    image: str = "python:3.12-slim"
    packages: list[str] = Field(default_factory=list)
    """Python packages the code may import, such as ``pandas`` or ``numpy==2.2.*``. SAF
    installs them on top of ``image`` once, before any sandbox starts (``docker`` only)."""
    network: Literal["none"] = "none"
    """Sandboxes never get a network. The field exists so the file says so."""
    user: str = "65534:65534"
    limits: SandboxLimits = Field(default_factory=SandboxLimits)
    files: SandboxFiles | None = None
    """``true``, or settings, to keep the files the code writes. Off by default."""
    mounts: list[Mount] = Field(default_factory=list)
    scrub: bool = True
    """Copy mounts through a filter that drops credential files (``.env``, ``*.pem``, ...)."""
    allow_unsandboxed: bool = False
    """Let the ``subprocess`` backend run without bubblewrap. Only for tests."""

    @field_validator("packages")
    @classmethod
    def _requirements(cls, v: list[str]) -> list[str]:
        """Names and versions only. They go into a pip requirements file, where a line can
        also be an option (``--index-url``), a URL or a path."""
        out = []
        for text in v:
            try:
                req = Requirement(text)
            except InvalidRequirement as e:
                raise ValueError(
                    f"package {text!r} must be a name with an optional version, "
                    "such as pandas or numpy==2.2.*"
                ) from e
            if req.url is not None:
                raise ValueError(f"package {text!r} must come from the package index, not a URL")
            if req.marker is not None:
                # pip skips the package where the condition is false, without an error.
                raise ValueError(f"package {text!r} must not have a condition (the part after `;`)")
            out.append(str(req))
        return sorted(set(out))

    @field_validator("files", mode="before")
    @classmethod
    def _files_bool(cls, v: Any) -> Any:
        return {} if v is True else None if v is False else v

    @model_validator(mode="after")
    def _packages_need_docker(self) -> SandboxConfig:
        if self.packages and self.backend != "docker":
            raise ValueError(
                "sandbox.packages needs backend: docker; the subprocess backend uses the "
                "packages of this machine's Python"
            )
        return self

    @property
    def run_seconds(self) -> float:
        """The longest a sandbox may run: the code's limit, plus time to send its files."""
        return self.limits.timeout + (10 if self.files else 0)

    @property
    def run_image(self) -> str:
        """The image sandboxes run: ``image``, or the local one built from it with
        ``packages``. Every SAF process works out the same name from the config."""
        if not self.packages:
            return self.image
        key = json.dumps([self.image, self.packages])
        return f"saf-sandbox:{hashlib.sha256(key.encode()).hexdigest()[:16]}"


class RunPythonTool(_Strict):
    enabled: bool = True
    description: str | None = None
    """Extra words added to the tool description the model sees."""


GITHUB_SCOPES = ("issues.read", "issues.write", "pulls.read", "contents.read")
_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/(\*|[A-Za-z0-9_.-]+)$")


class GitHubTool(_Strict):
    """A brokered GitHub tool. It runs in the gateway with the token; the agent sees only
    the tool. Scopes and repositories are checked by the gateway on every call."""

    credential: str = "github"
    """Name of the entry in ``credentials`` that holds the token."""
    repos: list[str]
    """``owner/name`` or ``owner/*``. Calls to any other repository are refused."""
    allow: list[Literal["issues.read", "issues.write", "pulls.read", "contents.read"]] = Field(
        default_factory=lambda: ["issues.read", "pulls.read", "contents.read"]
    )
    api_url: str = "https://api.github.com"
    """For GitHub Enterprise Server: ``https://HOST/api/v3``."""

    @field_validator("repos")
    @classmethod
    def _repos(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("list at least one repository, as owner/name or owner/*")
        for repo in v:
            if not _REPO_PATTERN.match(repo):
                raise ValueError(f"repository {repo!r} must be owner/name or owner/*")
        return [r.lower() for r in v]

    @field_validator("api_url")
    @classmethod
    def _https(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("api_url must be an https:// URL")
        return v.rstrip("/")


class RegistryTool(_Strict):
    """The script registry (Postgres with pgvector), run by the gateway.

    The agent gets ``registry_search`` to find scripts that solved a similar task
    before, and ``registry_save`` to keep one. Saving needs a person's approval by
    default, so a prompt injection cannot plant a script for later sessions.
    Scripts found here still run only in the sandbox.
    """

    url: SecretRef | None = None
    """``postgresql://user:password@host:5432/db``. Leave it out with ``saf up``: it runs
    Postgres with pgvector and a generated password."""
    embedding: str = "openai:text-embedding-3-small"
    """A Pydantic AI embedding model. The gateway calls it with the provider's key."""
    dimensions: int = Field(default=1536, ge=8, le=4096)
    namespace: str | None = None
    """Scripts are kept per namespace. Default: the config's ``name``."""
    min_score: float = Field(default=0.4, ge=0.0, le=1.0)
    """Cosine similarity a stored script needs to be returned by a search. It depends on
    the embedding model: related texts often score only 0.4 to 0.6 with OpenAI's
    ``text-embedding-3`` models, and higher with many others."""
    limit: int = Field(default=3, ge=1, le=20)
    max_code: int = Field(default=64_000, ge=100, le=256_000)
    """Largest script, in bytes, that can be saved."""

    @field_validator("embedding")
    @classmethod
    def _model(cls, v: str) -> str:
        if ":" not in v:
            raise ValueError("embedding must be provider:model, e.g. openai:text-embedding-3-small")
        return v

    @property
    def embedding_provider(self) -> str:
        return self.embedding.split(":", 1)[0]


class GraphTool(_Strict):
    """The infrastructure knowledge graph (Neo4j), run by the gateway, read-only.

    Nodes are servers, databases, services and collectors; edges are their
    dependencies. You load it with ``saf graph load``. The agent can look up an
    entity's neighbourhood and search names; with ``cypher: true`` it may also
    run read-only Cypher.
    """

    url: str | None = None
    """``bolt://host:7687`` or ``neo4j+s://...``. Leave it out with ``saf up``: it runs
    Neo4j with a generated password."""
    auth: SecretRef | None = None
    """``user/password``, as in ``NEO4J_AUTH``."""
    database: str = "neo4j"
    cypher: bool = False
    """Also give the agent ``graph_query``: read-only Cypher, in a read transaction."""
    max_depth: int = Field(default=2, ge=1, le=4)
    max_rows: int = Field(default=200, ge=1, le=5000)
    timeout: float = 10.0

    @model_validator(mode="after")
    def _pair(self) -> GraphTool:
        if (self.url is None) != (self.auth is None):
            raise ValueError("tools.graph needs both url and auth, or neither (with saf up)")
        if self.url is not None and not self.url.startswith(
            ("bolt://", "bolt+s://", "neo4j://", "neo4j+s://")
        ):
            raise ValueError("tools.graph.url must be a bolt:// or neo4j:// URL")
        return self


class ToolsConfig(_Strict):
    run_python: RunPythonTool | None = None
    """``None`` means not set: a ``sandbox:`` block then turns it on."""
    github: GitHubTool | None = None
    registry: RegistryTool | None = None
    graph: GraphTool | None = None

    @field_validator("run_python", mode="before")
    @classmethod
    def _bool_form(cls, v: Any) -> Any:
        if v is True:
            return {}
        if v is False:
            return {"enabled": False}  # an explicit opt-out survives the defaults
        if isinstance(v, dict) and v.pop("sandbox", True) is not True:
            raise ValueError(
                "run_python always runs in the sandbox; `sandbox: false` is not allowed"
            )
        return v


class AuditConfig(_Strict):
    sink: Literal["jsonl", "stdout", "none"] = "jsonl"
    path: str = "./var/audit"
    max_bytes: int = 50 * 1024 * 1024
    """Start a new file when the log would pass this size."""
    keep: int = Field(default=10, ge=1, le=1000)
    """Full files kept beside the current one, as ``gateway.jsonl.1`` (the newest) and so on.
    Older ones are deleted."""

    @field_validator("max_bytes", mode="before")
    @classmethod
    def _size(cls, v: Any) -> int:
        return parse_size(v)

    @field_validator("max_bytes")
    @classmethod
    def _large_enough(cls, v: int) -> int:
        if v < 10_000:
            raise ValueError("max_bytes must be at least 10,000")
        return v


class EgressConfig(_Strict):
    """Outbound HTTPS for agent-side tools (for example ``WebFetch``), ``compose`` profile only.

    The agent has no network. Its HTTP(S) client goes through a CONNECT proxy in
    the gateway, which allows only these hosts. Sandboxes never get egress.
    """

    allow: list[str] = Field(default_factory=list)
    """Host names, or ``*.example.com`` for any subdomain. Empty means no egress."""
    ports: list[int] = Field(default_factory=lambda: [443])
    allow_private: bool = False
    """Allow hosts that resolve to private, loopback or link-local addresses. Off by default
    so the agent cannot reach cloud metadata or your internal network."""

    @field_validator("allow")
    @classmethod
    def _hosts(cls, v: list[str]) -> list[str]:
        out = []
        for host in v:
            host = host.strip().lower().rstrip(".")
            if not host or "/" in host or ":" in host or "*" in host.removeprefix("*."):
                raise ValueError(f"egress.allow entry {host!r} must be a host name or *.domain")
            out.append(host)
        return out


class BudgetConfig(_Strict):
    """Hard limits enforced in the gateway, where the agent cannot skip them."""

    session_tokens: int | None = None
    """Input plus output tokens per session."""
    session_requests: int | None = None
    """Model calls per session."""
    total_tokens: int | None = None
    """Tokens across all sessions since the gateway started."""


class GatewayConfig(_Strict):
    port: int = 8080
    """``compose``: the client API port, published on ``bind``."""
    bind: str = "127.0.0.1"
    client_token: SecretRef | None = None
    """``compose``: if set, clients must send ``Authorization: Bearer <token>``."""
    egress: EgressConfig = Field(default_factory=EgressConfig)
    budgets: BudgetConfig = Field(default_factory=BudgetConfig)
    upstreams: dict[str, UpstreamOverride] = Field(default_factory=dict)
    """Extra or overridden upstreams, for example a self-hosted OpenAI-compatible server.
    For a built-in provider, only the fields given change."""
    audit: AuditConfig = Field(default_factory=AuditConfig)
    timeout: float = 600.0

    @field_validator("upstreams", mode="before")
    @classmethod
    def _canonical(cls, v: Any) -> Any:
        return _canonical_keys(v, "gateway.upstreams")

    @field_validator("timeout", mode="before")
    @classmethod
    def _duration(cls, v: Any) -> float:
        return parse_duration(v)

    @model_validator(mode="after")
    def _new_upstreams_have_url(self) -> GatewayConfig:
        for name, override in self.upstreams.items():
            if name not in KNOWN_UPSTREAMS and override.url is None:
                raise ValueError(f"gateway.upstreams.{name} is a new provider and needs a `url`")
        return self


class McpTrust(_Strict):
    """What an MCP server's tools can do, for the lethal-trifecta check. Unknown means yes."""

    private_data: bool = True
    """Its tools return data that should not leave (your files, tickets, databases)."""
    untrusted_content: bool = True
    """Its tools return text written by others (web pages, issues, email)."""
    can_send: bool = True
    """Its tools can send data out (post, write, fetch a URL the model chooses)."""


class McpServer(_Strict):
    """An MCP server the gateway connects to. The agent sees its tools as
    ``<server>_<tool>`` and calls them through the gateway; it never connects itself."""

    url: str | None = None
    """Streamable HTTP or SSE endpoint."""
    command: list[str] | None = None
    """A stdio server, started by the gateway. ``local`` profile only."""
    env: dict[str, str] = Field(default_factory=dict)
    """Environment for a stdio server, which inherits none of yours. No secrets; use
    ``credential``."""
    credential: str | None = None
    """Entry in ``credentials``. Sent as ``Authorization: Bearer`` (HTTP) or as the
    ``credential_env`` variable (stdio)."""
    credential_env: str = "MCP_TOKEN"
    tools: list[str] | None = None
    """Only these tools (``fnmatch`` patterns). Default: all."""
    trust: McpTrust = Field(default_factory=McpTrust)
    timeout: float = 60.0

    @model_validator(mode="after")
    def _one_transport(self) -> McpServer:
        if (self.url is None) == (self.command is None):
            raise ValueError("an MCP server needs exactly one of `url` or `command`")
        if self.url is not None and not self.url.startswith(("https://", "http://")):
            raise ValueError("an MCP url must start with https:// or http://")
        return self

    @field_validator("timeout", mode="before")
    @classmethod
    def _duration(cls, v: Any) -> float:
        return parse_duration(v)


class ApprovalsConfig(_Strict):
    """Tool calls a person must approve before they run.

    ``ask`` holds tool names or ``fnmatch`` patterns, as the model sees them
    (``run_python``, ``github_comment``, ``docs_*``). When it is not set, SAF asks
    for every tool that writes: ``github_comment``, ``github_create_issue`` and
    ``registry_save``.
    """

    ask: list[str] | None = None
    timeout: float = 3600.0
    """Pending approvals expire after this long."""

    @field_validator("timeout", mode="before")
    @classmethod
    def _duration(cls, v: Any) -> float:
        return parse_duration(v)


DEFAULT_ASK = ("github_comment", "github_create_issue", "registry_save")


class ContainerLogs(_Strict):
    """How much Docker keeps of what a container prints (``saf logs``)."""

    max_size: int = 10 * 1024 * 1024
    """Bytes in one file."""
    max_files: int = Field(default=3, ge=1, le=100)

    @field_validator("max_size", mode="before")
    @classmethod
    def _size(cls, v: Any) -> int:
        return parse_size(v)

    @field_validator("max_size")
    @classmethod
    def _large_enough(cls, v: int) -> int:
        if v < 10_000:  # Docker refuses to start a container with 0 or less
            raise ValueError("max_size must be at least 10,000")
        return v


class ComposeConfig(_Strict):
    """Settings for ``saf up`` (the ``compose`` profile)."""

    project: str | None = None
    """Docker Compose project name. Default: ``saf-<name>``."""
    image: str = "saf-agent:local"
    """Image for the gateway, agent, executor and Docker proxy. Built by ``saf up``."""
    build: bool = True
    """Build ``image`` from this SAF install. Set false to use a published image."""
    build_ca: str | None = None
    """A CA certificate to trust while building, for networks behind a TLS-inspecting proxy."""
    memory: str = "512m"
    """Memory limit for each SAF service container."""
    pids: int = 256
    """Process limit for each SAF service container."""
    extra_hosts: list[str] = Field(default_factory=list)
    """Extra ``host:ip`` entries for the gateway, for example a self-hosted model server."""
    logs: ContainerLogs | None = Field(default_factory=ContainerLogs)
    """Limits for each container's log. ``false`` leaves it to Docker's own settings, for
    example when your daemon sends logs elsewhere."""
    registry_image: str = "pgvector/pgvector:pg17"
    """Postgres with pgvector, run for ``tools.registry`` when it has no ``url``."""
    graph_image: str = "neo4j:5-community"
    """Neo4j, run for ``tools.graph`` when it has no ``url``."""

    @field_validator("logs", mode="before")
    @classmethod
    def _logs_on_or_off(cls, v: Any) -> Any:
        return {True: {}, False: None}[v] if isinstance(v, bool) else v


class BusConfig(_Strict):
    """Redis for the ``cluster`` profile: the job queue and the gateways' shared state.

    Leave it out with ``saf up``: it runs a Redis container with generated ACL
    users. Set it for clusters you deploy yourself (such as on Kubernetes), with
    a URL per role and Redis ACL users so the executors' user can reach only the
    job keys (see docs/cluster.md).
    """

    url: SecretRef | None = None
    """``redis://user:password@host:6379/0`` for the gateways."""
    executor_url: SecretRef | None = None
    """For the executors. Defaults to ``url``."""
    prefix: str = "saf"

    @model_validator(mode="after")
    def _pair(self) -> BusConfig:
        if self.executor_url is not None and self.url is None:
            raise ValueError("bus.executor_url needs bus.url too")
        return self


class ClusterConfig(_Strict):
    """Replica counts for ``saf up`` in the ``cluster`` profile."""

    gateways: int = Field(default=2, ge=1, le=16)
    """Gateway node n (from 1) publishes the client API on ``gateway.port + n - 1``."""
    agents: int = Field(default=2, ge=1, le=64)
    executors: int = Field(default=2, ge=1, le=64)
    node_token: SecretRef | None = None
    """Shared by gateways and agents to authenticate each other. ``saf up`` makes one."""
    job_grace: float = Field(default=30.0, ge=1.0)
    """Executors renew their claim on a running job every ``job_grace / 3`` seconds.
    A job whose executor stopped renewing for this long is handed to another."""


class KubernetesConfig(_Strict):
    """Settings for ``saf k8s``, which writes manifests for the ``cluster`` profile."""

    image: str | None = None
    """The SAF image your cluster pulls, for example ``ghcr.io/you/saf-agent:0.3.0``."""
    namespace: str = "saf"
    sandbox_namespace: str = "saf-sandbox"
    """Sandbox pods run here, under a deny-all network policy and an admission policy."""
    runtime_class: str = "gvisor"
    create_runtime_class: bool = True
    """Write the RuntimeClass too. Turn off where the platform has one (GKE Sandbox)."""
    runtime_handler: str = "runsc"
    services_use_runtime_class: bool = True
    """Run the gateway, agent and executor pods under gVisor as well."""
    api_server_cidr: str | None = None
    """The API server's address range, so the executors' egress can be limited to it.
    Without it they may connect to any address on ports 443 and 6443."""
    redis: bool = True
    """Run Redis in the namespace. Turn off and set ``bus.url`` to use your own."""
    memory: str = "512Mi"
    """Memory limit for each SAF pod."""


class HistoryConfig(_Strict):
    """Shortens the older messages of a long chat, so it keeps fitting the model."""

    max_tokens: int | None = Field(default=None, ge=1000)
    """Shorten when a request would be larger than this. Default: 80% of the model's context
    window, or 100,000 when it is not known."""


class TracingConfig(_Strict):
    """Sends OpenTelemetry traces of each turn to a collector, through the gateway."""

    endpoint: str
    """The collector's OTLP/HTTP address, such as ``https://otel.example.com``. ``/v1/traces``
    is added when it has no path."""
    headers: dict[str, SecretRef] = Field(default_factory=dict)
    """Headers for the collector, such as ``authorization``, each a secret reference."""
    content: bool = False
    """Also record prompts, answers, and what tools were given and returned."""

    @field_validator("endpoint")
    @classmethod
    def _http(cls, v: str) -> str:
        if not re.fullmatch(r"https?://[^\s/@]+(/\S*)?", v):
            raise ValueError("endpoint must be an http(s) URL without a user name or password")
        return v

    @field_validator("headers")
    @classmethod
    def _names(cls, v: dict[str, SecretRef]) -> dict[str, SecretRef]:
        out = {name.lower(): ref for name, ref in v.items()}
        for name in out:
            if not re.fullmatch(r"[a-z0-9-]{1,60}", name):
                raise ValueError(f"header name {name!r} must be letters, digits and -")
        return out


class SAFConfig(_Strict):
    name: str = "saf-agent"
    profile: Literal["local", "compose", "cluster"] = "local"
    agent: dict[str, Any]
    credentials: dict[str, SecretRef] = Field(default_factory=dict)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    sandbox: SandboxConfig | None = None
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    mcp: dict[str, McpServer] = Field(default_factory=dict)
    approvals: ApprovalsConfig = Field(default_factory=ApprovalsConfig)
    history: HistoryConfig | None = Field(default_factory=HistoryConfig)
    """``false`` sends every message in full, however long the chat."""
    tracing: TracingConfig | None = None
    runtime_dir: str = "./var/run"
    """Where the gateway and executor put their Unix sockets."""
    compose: ComposeConfig = Field(default_factory=ComposeConfig)
    bus: BusConfig = Field(default_factory=BusConfig)
    cluster: ClusterConfig = Field(default_factory=ClusterConfig)
    kubernetes: KubernetesConfig = Field(default_factory=KubernetesConfig)

    # Set by the loader; not part of the file.
    base_dir: Path = Field(default=Path("."), exclude=True)

    @field_validator("credentials", mode="before")
    @classmethod
    def _canonical_credentials(cls, v: Any) -> Any:
        return _canonical_keys(v, "credentials")

    @field_validator("mcp")
    @classmethod
    def _mcp_names(cls, v: dict[str, McpServer]) -> dict[str, McpServer]:
        for name in v:
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,30}", name):
                raise ValueError(f"MCP server name {name!r} must be lowercase letters, digits, _")
            if name in ("github", "run"):
                raise ValueError(f"MCP server name {name!r} is reserved")
        return v

    @field_validator("sandbox", "history", mode="before")
    @classmethod
    def _on_or_off(cls, v: Any) -> Any:
        if v is True:
            return {}
        if v is False:
            return None
        return v

    @field_validator("profile")
    @classmethod
    def _profile_ready(cls, v: str) -> str:
        return v

    @field_validator("agent")
    @classmethod
    def _agent_has_model(cls, v: dict[str, Any]) -> dict[str, Any]:
        if "model" not in v:
            raise ValueError("agent.model is required, for example `anthropic:claude-sonnet-5-5`")
        return v

    @model_validator(mode="after")
    def _wire_defaults(self) -> SAFConfig:
        # `sandbox: true` alone gives the agent run_python.
        if self.sandbox is not None and self.tools.run_python is None:
            self.tools.run_python = RunPythonTool()
        if self.run_python_enabled and self.sandbox is None:
            self.sandbox = SandboxConfig()
        return self

    @property
    def job_wait(self) -> float:
        """How long a cluster gateway (and the agent behind it) waits for a job's result.

        Long enough for the worst case: the executor dies just before finishing (one
        full run and its start-up), the job is claimed ``cluster.job_grace`` later
        (plus the executors' 5s claim check), and runs again.
        """
        timeout = self.sandbox.run_seconds if self.sandbox else 0.0
        return 2 * (timeout + 60) + self.cluster.job_grace + 5

    @property
    def session_idle(self) -> float:
        """Seconds a session is kept without use: an hour more than an approval may wait, so
        the session is still there when the person comes back to an expired one."""
        return self.approvals.timeout + 3600.0

    @property
    def is_stack(self) -> bool:
        """True for the profiles ``saf up`` runs as containers."""
        return self.profile in ("compose", "cluster")

    @property
    def approval_patterns(self) -> list[str]:
        return list(DEFAULT_ASK if self.approvals.ask is None else self.approvals.ask)

    def needs_approval(self, tool: str) -> bool:
        import fnmatch

        return any(fnmatch.fnmatchcase(tool, p) for p in self.approval_patterns)

    @property
    def has_gateway_tools(self) -> bool:
        """Brokered tools or MCP servers, which the gateway runs for the agent."""
        t = self.tools
        return any(x is not None for x in (t.github, t.registry, t.graph)) or bool(self.mcp)

    @property
    def key_providers(self) -> set[str]:
        """Providers whose keys the gateway needs: the model's, the registry's
        embedding model's, and every one named in ``credentials``."""
        found = {self.provider, *(canonical_provider(p) for p in self.credentials)}
        if self.tools.registry is not None:
            found.add(canonical_provider(self.tools.registry.embedding_provider))
        return found

    @property
    def run_python_enabled(self) -> bool:
        return self.tools.run_python is not None and self.tools.run_python.enabled

    @property
    def needs_executor(self) -> bool:
        """The executor (and so Docker or bubblewrap) is needed only for sandboxed tools."""
        return self.sandbox is not None and self.run_python_enabled

    # ---- derived values -------------------------------------------------

    @property
    def model_name(self) -> str:
        model = self.agent["model"]
        if isinstance(model, dict):
            if "provider" in model:
                return f"{model['provider']}:{model['name']}"
            return str(model["name"])
        return str(model)

    @property
    def provider(self) -> str:
        return canonical_provider(provider_of(self.model_name))

    def upstreams(self) -> dict[str, Upstream]:
        """Built-in upstreams with the config's overrides merged in field by field."""
        merged = dict(KNOWN_UPSTREAMS)
        for name, override in self.gateway.upstreams.items():
            merged[name] = override.apply_to(KNOWN_UPSTREAMS.get(name))
        return merged

    def credential_for(self, provider: str) -> SecretRef | None:
        provider = canonical_provider(provider)
        if provider in self.credentials:
            return self.credentials[provider]
        upstream = self.upstreams().get(provider)
        if upstream and upstream.default_env:
            return SecretRef(env=upstream.default_env)
        return None

    def resolve_path(self, p: str) -> Path:
        path = Path(p).expanduser()
        return path if path.is_absolute() else (self.base_dir / path).resolve()

    @property
    def runtime_path(self) -> Path:
        return self.resolve_path(self.runtime_dir)

    @property
    def gateway_socket(self) -> Path:
        return self.runtime_path / "gateway.sock"

    @property
    def executor_socket(self) -> Path:
        return self.runtime_path / "executor.sock"
