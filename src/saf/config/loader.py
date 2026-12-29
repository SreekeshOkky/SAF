"""Load and validate ``config.yaml``."""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from pydantic import ValidationError

from ..providers import UNSUPPORTED_PROVIDERS, canonical_provider, provider_of
from .models import SAFConfig
from .secrets import SecretRef, find_literal_secrets

MIN_HISTORY = 10_000  # tokens; a lower ``history.max_tokens`` gets a warning


class ConfigError(Exception):
    """The config file cannot be used. The message is meant for people."""


@dataclass
class Report:
    config: SAFConfig
    warnings: list[str] = field(default_factory=list)


def _format_validation_error(err: ValidationError) -> str:
    lines = []
    for e in err.errors():
        where = ".".join(str(p) for p in e["loc"]) or "(top level)"
        lines.append(f"  {where}: {e['msg']}")
    return "\n".join(lines)


def parse_config(
    data: Any,
    base_dir: Path | None = None,
    check_credentials: bool = True,
    check_mounts: bool = True,
) -> Report:
    if not isinstance(data, dict):
        raise ConfigError("config must be a mapping with at least an `agent:` block")

    literal = find_literal_secrets(data)
    if literal:
        raise ConfigError(
            "literal secrets are not allowed in the config; use {env: NAME} or {file: PATH}:\n"
            + "\n".join(f"  {p}" for p in literal)
        )

    try:
        config = SAFConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError("invalid config:\n" + _format_validation_error(e)) from e
    config.base_dir = (base_dir or Path.cwd()).resolve()
    _anchor_secret_files(config)

    try:
        provider = provider_of(config.model_name)
    except ValueError as e:
        raise ConfigError(str(e)) from e
    if provider in UNSUPPORTED_PROVIDERS:
        raise ConfigError(
            f"provider {provider!r} is not supported: {UNSUPPORTED_PROVIDERS[provider]}"
        )
    if config.provider not in config.upstreams():
        raise ConfigError(
            f"no upstream is known for provider {provider!r}; add it under gateway.upstreams"
        )

    # The agent block must be a valid Pydantic AI spec.
    from pydantic_ai.agent.spec import AgentSpec

    try:
        AgentSpec.model_validate(config.agent)
    except ValidationError as e:
        raise ConfigError("invalid agent spec:\n" + _format_validation_error(e)) from e

    report = Report(config=config)
    _check_packages(config, report)
    if config.is_stack:
        if config.sandbox is not None and config.sandbox.backend != "docker":
            raise ConfigError(
                f"the {config.profile} profile runs sandboxes with Docker; "
                "set sandbox.backend: docker"
            )
    elif config.gateway.egress.allow:
        report.warnings.append(
            "gateway.egress.allow is enforced only in the compose and cluster profiles; in the "
            "local profile "
            "the agent process uses your machine's network"
        )
    if not config.is_stack:
        if config.tools.registry is not None and config.tools.registry.url is None:
            raise ConfigError(
                "tools.registry needs `url` in the local profile, for example "
                "`url: {env: SAF_REGISTRY_URL}` (saf up runs Postgres for you)"
            )
        if config.tools.graph is not None and config.tools.graph.url is None:
            raise ConfigError(
                "tools.graph needs `url` and `auth` in the local profile "
                "(saf up runs Neo4j for you)"
            )
    reg = config.tools.registry
    if reg is not None:
        embedder = canonical_provider(reg.embedding_provider)
        if embedder in UNSUPPORTED_PROVIDERS:
            raise ConfigError(
                f"tools.registry.embedding: provider {embedder!r} is not supported: "
                f"{UNSUPPORTED_PROVIDERS[embedder]}"
            )
        if embedder not in config.upstreams() and embedder not in config.credentials:
            raise ConfigError(
                f"tools.registry.embedding: no upstream is known for provider {embedder!r}; "
                "add it under gateway.upstreams"
            )
    gh = config.tools.github
    if gh is not None and gh.credential not in config.credentials:
        raise ConfigError(
            f"tools.github needs credentials.{gh.credential}, for example "
            f"`{gh.credential}: {{env: GITHUB_TOKEN}}`"
        )
    for name, server in config.mcp.items():
        if server.credential is not None and server.credential not in config.credentials:
            raise ConfigError(f"mcp.{name} names credentials.{server.credential}, which is missing")
        if server.command is not None and config.profile != "local":
            raise ConfigError(
                f"mcp.{name} is a stdio server; in the {config.profile} profile it would run "
                "inside the gateway, next to your keys. Run it as an HTTP server and use `url`"
            )
    if check_credentials:
        tool_creds = {gh.credential} if gh else set()
        tool_creds |= {s.credential for s in config.mcp.values() if s.credential}
        for name in sorted(tool_creds):
            if not config.credentials[name].is_available():
                report.warnings.append(
                    f"credentials.{name} ({config.credentials[name].describe()}) is not "
                    "available right now"
                )
    from .trifecta import check as trifecta

    found = trifecta(config)
    if found.complete:
        report.warnings.append(found.warning())
    if config.gateway.client_token is not None and not config.is_stack:
        report.warnings.append("gateway.client_token is used only by the compose profile's API")
    upstream = config.upstreams()[config.provider]
    cred = config.credential_for(config.provider)
    if upstream.requires_key and cred is None:
        raise ConfigError(
            f"no credential for provider {config.provider!r}; add credentials.{config.provider}"
        )
    if check_credentials and cred is not None and not cred.is_available():
        report.warnings.append(
            f"credential for {config.provider!r} ({cred.describe()}) is not available right now; "
            "the gateway will fail to start until it is"
        )

    if config.tracing is not None:
        if check_credentials:
            for name, ref in config.tracing.headers.items():
                if not ref.is_available():
                    report.warnings.append(
                        f"tracing.headers.{name} ({ref.describe()}) is not available right now"
                    )
        host = urlsplit(config.tracing.endpoint).hostname or ""
        if config.is_stack and (host == "localhost" or host.startswith("127.")):
            report.warnings.append(
                f"tracing.endpoint is {host}, which is the gateway's own container; for a "
                "collector on this machine use host.docker.internal and "
                "compose.extra_hosts: [host.docker.internal:host-gateway]"
            )
    if config.history is not None and (config.history.max_tokens or MIN_HISTORY) < MIN_HISTORY:
        report.warnings.append(
            f"history.max_tokens is {config.history.max_tokens}. It counts the instructions and "
            "tool definitions as well, often several thousand tokens, so the agent may lose tool "
            f"results it still needs. Use {MIN_HISTORY} or more"
        )

    if check_mounts and config.needs_executor and config.sandbox:
        missing = [
            str(config.resolve_path(m.src))
            for m in config.sandbox.mounts
            if not config.resolve_path(m.src).exists()
        ]
        if missing:
            raise ConfigError(
                "sandbox mount sources do not exist:\n" + "\n".join(f"  {p}" for p in missing)
            )
    if config.needs_executor and config.sandbox and config.sandbox.files:
        _check_output_folder(config)
    if config.sandbox:
        if config.sandbox.backend == "subprocess" and config.sandbox.allow_unsandboxed:
            report.warnings.append(
                "sandbox.allow_unsandboxed is on: without bubblewrap, code runs with your user's "
                "access. Use it only for tests."
            )
    return report


_SYSTEM_FOLDERS = tuple(
    f"/{name}/" for name in ("bin", "boot", "dev", "etc", "lib", "proc", "sbin", "sys", "usr")
)


def _secret_refs(config: SAFConfig) -> list[SecretRef]:
    registry, graph = config.tools.registry, config.tools.graph
    refs = [
        *config.credentials.values(),
        config.gateway.client_token,
        config.cluster.node_token,
        config.bus.url,
        config.bus.executor_url,
        registry and registry.url,
        graph and graph.auth,
    ]
    return [ref for ref in refs if ref and ref.file]


def _check_output_folder(config: SAFConfig) -> None:
    assert config.sandbox is not None and config.sandbox.files is not None
    from ..sandbox.base import _secret_ancestor  # imports the config itself

    folder = config.resolve_path(config.sandbox.files.dir).resolve()
    if config.base_dir.resolve().is_relative_to(folder):
        raise ConfigError(
            f"sandbox.files.dir ({folder}) holds this config; use a folder of its own, "
            "because the executor may write there"
        )
    if secret := _secret_ancestor(folder / "file"):
        raise ConfigError(
            f"sandbox.files.dir ({folder}) is inside {secret}, which holds credentials"
        )
    home = Path("~").expanduser().resolve()
    if home.is_relative_to(folder) or f"{folder}/".startswith(_SYSTEM_FOLDERS):
        raise ConfigError(f"sandbox.files.dir ({folder}) is not a folder for files; use your own")
    # Folders and files of SAF's own, or that hold your keys.
    private = {"SAF's .saf folder": config.base_dir / ".saf"}
    if config.gateway.audit.sink == "jsonl":
        private["the audit log (gateway.audit.path)"] = config.resolve_path(
            config.gateway.audit.path
        )
    for ref in _secret_refs(config):
        private[f"the secret file {ref.file}"] = config.resolve_path(ref.file)
    for what, path in private.items():
        path = path.resolve()
        if path.is_relative_to(folder) or folder.is_relative_to(path):
            raise ConfigError(
                f"sandbox.files.dir ({folder}) overlaps {what}; use a folder of its own, "
                "because the executor may write there"
            )
    if ":" in str(folder):
        raise ConfigError(f"sandbox.files.dir ({folder}) must not contain a colon")
    for mount in config.sandbox.mounts:
        src = config.resolve_path(mount.src).resolve()
        if src.is_relative_to(folder) or folder.is_relative_to(src):
            raise ConfigError(
                f"sandbox.files.dir ({folder}) overlaps the sandbox mount {mount.src}, so one "
                "session's sandboxes could read another's files; use separate folders"
            )


# Model providers whose client is an optional extra of SAF.
_PROVIDER_EXTRAS = {"groq": "groq", "mistral": "mistralai"}


def _check_packages(config: SAFConfig, report: Report) -> None:
    """Find capabilities and providers the agent could not load, before it starts."""
    from ..agent import capabilities

    missing = []
    try:
        names = capabilities.names_in(config.agent)
    except ValidationError as e:  # one inside a wrapper; the spec check covers the rest
        raise ConfigError("invalid agent.capabilities:\n" + _format_validation_error(e)) from e
    for name in names:
        try:
            capabilities.check(name)
        except capabilities.MissingPackage as e:
            missing.append(str(e))
        except ValueError as e:
            raise ConfigError(str(e)) from e
    module = _PROVIDER_EXTRAS.get(config.provider)
    if module is not None and importlib.util.find_spec(module) is None:
        missing.append(
            f"provider {config.provider!r} needs an extra package "
            f"(`uv sync --extra {config.provider}`)"
        )
    if config.tracing is not None:
        for module in ("opentelemetry.sdk", "opentelemetry.exporter.otlp.proto.common"):
            try:
                found = importlib.util.find_spec(module) is not None
            except ModuleNotFoundError:
                found = False
            if not found:
                missing.append("tracing needs extra packages (`uv sync --extra tracing`)")
                break
    if missing and not config.is_stack:
        raise ConfigError("\n".join(missing))
    # In a stack the agent runs in the SAF image, which may have what this machine lacks.
    report.warnings += [f"not installed here, so not checked: {m}" for m in missing]
    host = capabilities.on_host(config.agent)
    if host and not config.is_stack:
        report.warnings.append(
            f"{', '.join(host)} in the local profile: capabilities such as Shell and FileSystem "
            "run commands and change files on this machine as you, outside the sandbox. "
            "Use the compose profile to keep them in the agent's container"
        )


def _anchor_secret_files(config: SAFConfig) -> None:
    """Make ``{file: ...}`` secrets relative to the config's folder, like every other path,
    so they name the same file whatever folder ``saf`` runs from."""

    def anchor(ref: SecretRef | None) -> SecretRef | None:
        if ref is None or ref.file is None:
            return ref
        return ref.model_copy(update={"file": str(config.resolve_path(ref.file))})

    config.credentials = {k: anchor(v) for k, v in config.credentials.items()}
    config.gateway.client_token = anchor(config.gateway.client_token)
    if config.tracing is not None:
        config.tracing.headers = {k: anchor(v) for k, v in config.tracing.headers.items()}


def load_config(
    path: str | Path, check_credentials: bool = True, check_mounts: bool = True
) -> Report:
    path = Path(path)
    try:
        text = path.read_text()
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"{path} is not valid YAML: {e}") from e
    return parse_config(
        data,
        base_dir=path.resolve().parent,
        check_credentials=check_credentials,
        check_mounts=check_mounts,
    )
