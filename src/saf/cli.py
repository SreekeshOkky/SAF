"""The ``saf`` command."""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import typer

from .config import ConfigError, load_config

app = typer.Typer(
    help="SAF: run Pydantic AI agents behind real trust boundaries from one config.yaml.",
    no_args_is_help=True,
    add_completion=False,
)

DEFAULT_CONFIG = "config.yaml"
INIT_TEMPLATE = """\
# SAF agent config. Docs: https://github.com/SreekeshOkky/SAF
# The `agent:` block is a Pydantic AI agent spec. Everything else is SAF's.
agent:
  model: {model}
{sandbox}"""


def _load(path: Path, check_credentials: bool = True, check_mounts: bool = True):
    try:
        report = load_config(path, check_credentials=check_credentials, check_mounts=check_mounts)
    except ConfigError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(2) from e
    for w in report.warnings:
        typer.secho(f"warning: {w}", fg="yellow", err=True)
    return report.config


@app.command()
def init(
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    model: str = typer.Option("anthropic:claude-sonnet-5-5", help="Any Pydantic AI model string."),
    sandbox: bool = typer.Option(False, help="Give the agent a sandboxed run_python tool."),
    force: bool = typer.Option(False, help="Overwrite an existing file."),
):
    """Write a minimal config.yaml."""
    if path.exists() and not force:
        typer.secho(f"{path} already exists; pass --force to overwrite", fg="red", err=True)
        raise typer.Exit(1)
    path.write_text(INIT_TEMPLATE.format(model=model, sandbox="sandbox: true\n" if sandbox else ""))
    typer.echo(f"wrote {path}. Next: saf validate {path} && saf chat {path}")


@app.command()
def validate(path: Path = typer.Argument(Path(DEFAULT_CONFIG))):
    """Check a config file without starting anything."""
    config = _load(path)
    typer.secho(f"{path} is valid", fg="green")
    typer.echo(f"  model:    {config.model_name}")
    typer.echo(f"  profile:  {config.profile}")
    cred = config.credential_for(config.provider)
    typer.echo(
        f"  key:      {cred.describe() if cred else 'none needed'} (read by the gateway only)"
    )
    if config.needs_executor:
        s = config.sandbox
        typer.echo(f"  sandbox:  {s.backend}, runtime {s.runtime}, image {s.image}, network none")
        if s.packages:
            typer.echo(f"  packages: {', '.join(s.packages)}")
        if s.files:
            typer.echo(f"  files:    kept in {config.resolve_path(s.files.dir)}")
        for m in s.mounts:
            typer.echo(f"  mount:    {m.src} -> {m.dst} (ro{', scrubbed' if s.scrub else ''})")
    tools = [n for n, v in config.tools if v is not None and getattr(v, "enabled", True)]
    typer.echo(f"  tools:    {', '.join(tools) or 'none'}")
    if config.tools.github is not None:
        gh = config.tools.github
        typer.echo(f"  github:   {', '.join(gh.allow)} on {', '.join(gh.repos)} (in the gateway)")
    for name, server in config.mcp.items():
        typer.echo(f"  mcp:      {name} -> {server.url or ' '.join(server.command or [])}")
    if config.tracing is not None:
        what = "with" if config.tracing.content else "without"
        typer.echo(f"  tracing:  {config.tracing.endpoint} ({what} prompts and answers)")
    typer.echo(f"  approval: {', '.join(config.approval_patterns) or 'none'}")


@app.command()
def doctor(path: Path | None = typer.Argument(None)):
    """Check this machine for what SAF needs."""
    ok = True

    def line(good: bool | None, text: str) -> None:
        mark, color = {True: ("ok  ", "green"), False: ("FAIL", "red"), None: ("warn", "yellow")}[
            good
        ]
        typer.secho(f"[{mark}] {text}", fg=color)

    line(sys.version_info >= (3, 11), f"Python {platform.python_version()}")
    if shutil.which("docker"):
        from .sandbox.docker import SandboxUnavailable, docker_runtimes

        try:
            runtimes = asyncio.run(docker_runtimes())
            line(True, f"Docker daemon reachable (runtimes: {', '.join(runtimes)})")
            line(
                True if "runsc" in runtimes else None,
                "gVisor (runsc) available"
                if "runsc" in runtimes
                else "gVisor (runsc) not found; sandboxes use hardened runc. "
                "Install: https://gvisor.dev/docs/user_guide/install/",
            )
        except SandboxUnavailable as e:
            line(None, str(e))
    else:
        line(None, "docker CLI not found; only the subprocess backend can run")
    line(
        True if shutil.which("bwrap") else None,
        "bubblewrap found"
        if shutil.which("bwrap")
        else "bubblewrap not found (subprocess backend)",
    )

    if path is not None:
        config = _load(path)
        cred = config.credential_for(config.provider)
        if cred is not None:
            good = cred.is_available()
            ok &= good
            line(good, f"credential for {config.provider} ({cred.describe()})")
        needs_docker = config.needs_executor and config.sandbox.backend == "docker"
        if needs_docker and not shutil.which("docker"):
            ok = False
            line(False, "config uses the docker backend but docker is not installed")
    raise typer.Exit(0 if ok else 1)


def _require_credentials(config) -> None:
    """Stop with a short message when the gateway would fail to start without a secret."""
    upstreams = config.upstreams()
    missing = []
    for name in sorted(config.key_providers):
        ref = config.credential_for(name)
        if ref is None or ref.is_available():
            continue
        # A keyless server needs one only if the config names it (see `resolve_keys`).
        if name in upstreams and not upstreams[name].requires_key:
            if name not in config.credentials:
                continue
        missing.append((name, ref))
    tools = config.tools
    if tools.registry is not None:
        missing += _unavailable("tools.registry.url", tools.registry.url)
    if tools.graph is not None:
        missing += _unavailable("tools.graph.auth", tools.graph.auth)
    if config.tracing is not None:
        for name, ref in config.tracing.headers.items():
            missing += _unavailable(f"tracing.headers.{name}", ref)
    if config.is_stack:
        missing += _unavailable("gateway.client_token", config.gateway.client_token)
    if config.profile == "cluster":
        missing += _unavailable("cluster.node_token", config.cluster.node_token)
    _stop_if_missing(missing)


def _unavailable(name: str, ref) -> list[tuple]:
    return [(name, ref)] if ref is not None and not ref.is_available() else []


def _require_sandbox_runtime(config) -> None:
    """Stop before building anything when Docker can't run the sandboxes this config needs."""
    if not config.needs_executor:
        return
    from .sandbox.docker import SandboxUnavailable, choose_runtime, docker_runtimes

    if shutil.which("docker") is None:
        typer.secho("error: the docker CLI is not installed", fg="red", err=True)
        raise typer.Exit(1)
    try:
        choose_runtime(config.sandbox, asyncio.run(docker_runtimes()), config.profile)
    except SandboxUnavailable as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e


def _ensure_sandbox_image(config) -> None:
    from .sandbox.docker import SandboxUnavailable
    from .sandbox.image import ensure_image

    try:
        if ensure_image(config):
            typer.echo(f"built {config.sandbox.run_image} with sandbox.packages")
    except SandboxUnavailable as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e


def _stop_if_missing(missing: list[tuple]) -> None:
    if missing:
        names = ", ".join(f"{name} ({ref.describe()})" for name, ref in missing)
        typer.secho(f"error: credentials not available: {names}", fg="red", err=True)
        raise typer.Exit(1)


def _run_local(path: Path, *agent_args: str) -> None:
    from .runtime import local_stack, run_agent_process

    config = _load(path)
    _require_credentials(config)
    try:
        with local_stack(config, path.resolve()) as stack:
            code = run_agent_process(stack, *agent_args)
    except RuntimeError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e
    raise typer.Exit(code)


@app.command()
def run(
    prompt: str = typer.Argument(..., help="The prompt to send."),
    config: Path = typer.Option(Path(DEFAULT_CONFIG), "--config", "-c"),
    stream: bool = typer.Option(True, help="Show the reply while it is written."),
):
    """Send one prompt and print the answer."""
    if _profile(config) in ("compose", "cluster"):
        from .remote import run_once

        raise typer.Exit(run_once(_load_client(config), prompt, stream))
    _run_local(config, "--prompt", prompt, *_stream_flag(stream))


@app.command()
def chat(
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    stream: bool = typer.Option(True, help="Show the reply while it is written."),
):
    """Chat with the agent in the terminal."""
    if _profile(path) in ("compose", "cluster"):
        from .remote import chat as remote_chat

        raise typer.Exit(remote_chat(_load_client(path), stream))
    _run_local(path, *_stream_flag(stream))


def _stream_flag(stream: bool) -> list[str]:
    return [] if stream else ["--no-stream"]


def _load_client(path: Path):
    """The config for talking to a running stack, which needs only the client token."""
    config = _load(path)
    _stop_if_missing(_unavailable("gateway.client_token", config.gateway.client_token))
    return config


def _profile(path: Path) -> str:
    return _load(path, check_credentials=False).profile


def _compose_config(path: Path):
    config = _load(path)
    if not config.is_stack:
        typer.secho(
            f"{path} uses the {config.profile} profile; set `profile: compose` or `cluster`",
            fg="red",
            err=True,
        )
        raise typer.Exit(2)
    return config


@app.command()
def up(
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    build: bool = typer.Option(True, help="Build the SAF image first."),
):
    """Start the compose stack: gateway, agent, executor and Docker proxy."""
    import yaml

    from .deploy.compose import render
    from .deploy.runner import ComposeError
    from .deploy.runner import up as compose_up

    config = _compose_config(path)
    _require_credentials(config)
    _require_sandbox_runtime(config)
    _ensure_sandbox_image(config)
    try:
        rendered = render(config, yaml.safe_load(path.read_text()))
    except ValueError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(2) from e
    typer.echo(f"wrote {rendered.compose_file}")
    try:
        compose_up(rendered, config, build=build)
    except ComposeError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e
    host = "127.0.0.1" if config.gateway.bind in ("0.0.0.0", "::") else config.gateway.bind
    ports = [config.gateway.port]
    if config.profile == "cluster":
        ports = [config.gateway.port + n for n in range(config.cluster.gateways)]
    urls = ", ".join(f"http://{host}:{p}" for p in ports)
    typer.secho(f"SAF is up at {urls}", fg="green")
    if config.profile == "cluster" and config.gateway.client_token is None:
        token_file = rendered.out_dir / "secrets" / "saf_client_token"
        typer.echo(f"Client API token (Authorization: Bearer ...): {token_file}")
    typer.echo(f"Next: saf chat {path}   Stop: saf down {path}")


@app.command()
def k8s(
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    out: Path | None = typer.Option(None, help="Folder to write to. Default: .saf/k8s"),
    keys: bool = typer.Option(True, help="Put your model keys into secrets.yaml."),
):
    """Write Kubernetes manifests for the cluster profile (apply them with kubectl)."""
    import yaml

    from .deploy.kubernetes import render_kubernetes

    config = _load(path, check_credentials=False)
    try:
        r = render_kubernetes(config, yaml.safe_load(path.read_text()), out, keys=keys)
    except ValueError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(2) from e
    typer.echo(f"wrote {r.manifests}\nwrote {r.secrets} (secrets; keep it private)")
    if r.key_commands:
        typer.secho(
            "secrets.yaml leaves these out; add them to the saf-gateway Secret:", fg="yellow"
        )
        for line in r.key_commands:
            typer.echo(f"  {line}")
    ns = config.kubernetes.namespace
    typer.echo(f"Next: kubectl apply -f {r.manifests} && kubectl apply -f {r.secrets}")
    typer.echo(f"Then: kubectl -n {ns} port-forward svc/saf-gateway 8080")
    if config.gateway.client_token is None:
        typer.echo(
            "The client API needs a bearer token: the client-token key of the saf-gateway "
            f"Secret in {r.secrets}"
        )


@app.command()
def down(
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    volumes: bool = typer.Option(True, help="Remove the socket volumes too."),
):
    """Stop the compose stack."""
    from .deploy.runner import ComposeError, run_compose

    config = _compose_config(path)
    try:
        code = run_compose(config, "down", *(["-v"] if volumes else []))
    except ComposeError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e
    # Secrets copied from environment variables by `saf up`.
    shutil.rmtree(config.base_dir / ".saf" / "secrets", ignore_errors=True)
    raise typer.Exit(code)


@app.command()
def logs(
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    follow: bool = typer.Option(False, "--follow", "-f"),
    service: str | None = typer.Option(None, help="gateway, agent, executor or docker-proxy"),
):
    """Show the compose stack's logs."""
    from .deploy.runner import ComposeError, run_compose

    args = ["logs", *(["-f"] if follow else []), *([service] if service else [])]
    try:
        raise typer.Exit(run_compose(_compose_config(path), *args))
    except ComposeError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e


@app.command()
def status(path: Path = typer.Argument(Path(DEFAULT_CONFIG))):
    """Show the compose stack's services and their health."""
    from .deploy.runner import ComposeError, run_compose

    try:
        raise typer.Exit(run_compose(_compose_config(path), "ps"))
    except ComposeError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e


# ---- internal commands, started by `saf run` and `saf chat` ---------------


def _serve(app_, socket: Path, umask: int = 0o077) -> None:
    import uvicorn

    os.umask(umask)  # by default the socket is only for this user
    uvicorn.run(app_, uds=str(socket), log_level="warning")


@app.command("gateway", hidden=True)
def gateway_cmd(path: Path, socket: Path = typer.Option(...)):
    from .gateway import create_app

    _serve(create_app(_load(path)), socket)


@app.command("executor", hidden=True)
def executor_cmd(
    path: Path,
    socket: Path = typer.Option(...),
    docker_socket: str | None = typer.Option(None, help="Docker Engine API socket (compose)."),
    jobs_dir: str | None = typer.Option(None, help="Host folder for staged jobs (compose)."),
):
    from .executor import Executor, create_app

    # The executor never reads secrets, so it does not check them.
    config = _load(path, check_credentials=False)
    executor = Executor(config, docker_socket=docker_socket, jobs_dir=jobs_dir)
    _serve(create_app(config, executor), socket)


@app.command("docker-proxy", hidden=True)
def docker_proxy_cmd(
    path: Path,
    socket: Path = typer.Option(...),
    jobs_dir: str = typer.Option(...),
    stage_dir: str = typer.Option(...),
    docker_socket: str = typer.Option("/var/run/docker.sock"),
):
    from .dockerproxy.app import build_policy, create_app

    # Docker binds the mount sources from the host; the proxy only compares paths.
    config = _load(path, check_credentials=False, check_mounts=False)
    # Runs as root without capabilities in its own volume; the socket must be
    # usable by the executor's user, the only other service that mounts it.
    _serve(
        create_app(config, build_policy(config, jobs_dir), stage_dir, docker_socket),
        socket,
        umask=0,
    )


@app.command("agent-worker", hidden=True)
def agent_worker(
    path: Path,
    gateway_socket: Path = typer.Option(...),
    executor_socket: Path | None = typer.Option(None),
    prompt: str | None = typer.Option(None),
    stream: bool = typer.Option(True),
):
    from .agent.session import chat_loop, one_shot
    from .agent.turns import explain

    config = _load(path, check_credentials=False)  # the agent has no keys, by design
    try:
        if prompt is not None:
            asyncio.run(one_shot(config, gateway_socket, executor_socket, prompt, stream))
        else:
            asyncio.run(chat_loop(config, gateway_socket, executor_socket, stream))
    except Exception as e:
        if os.environ.get("SAF_DEBUG"):
            raise
        typer.secho(f"error: {explain(e)}", fg="red", err=True)
        raise typer.Exit(1) from e


@app.command("gateway-serve", hidden=True)
def gateway_serve_cmd(
    path: Path,
    llm_socket: Path = typer.Option(...),
    egress_socket: Path = typer.Option(...),
    agent_socket: Path = typer.Option(...),
    port: int = typer.Option(8080),
):
    from .gateway.serve import serve_gateway

    # Only the executor mounts the sandbox's host folders.
    config = _load(path, check_mounts=False)
    asyncio.run(serve_gateway(config, llm_socket, egress_socket, agent_socket, port=port))


@app.command("agent-server", hidden=True)
def agent_server_cmd(
    path: Path,
    socket: Path = typer.Option(...),
    gateway_socket: Path = typer.Option(...),
    executor_socket: Path | None = typer.Option(None),
    egress_socket: Path | None = typer.Option(None),
):
    from .agent.server import create_app

    # The agent has no keys and no host folders, by design.
    config = _load(path, check_credentials=False, check_mounts=False)
    _serve(create_app(config, gateway_socket, executor_socket, egress_socket), socket)


registry_app = typer.Typer(help="List, show and remove scripts in the script registry.")
graph_app = typer.Typer(help="Load the infrastructure knowledge graph.")
app.add_typer(registry_app, name="registry")
app.add_typer(graph_app, name="graph")


def _in_stack(config, args: list[str], stdin: bytes | None = None) -> None:
    """Run a ``saf`` command inside a gateway container, which can reach the databases."""
    from .deploy.compose import project_name
    from .deploy.runner import ComposeError, _compose_base, compose_file_for

    path = compose_file_for(config)
    if not path.exists():
        typer.secho(f"no stack found at {path}; run `saf up` first", fg="red", err=True)
        raise typer.Exit(1)
    service = "gateway-1" if config.profile == "cluster" else "gateway"
    try:
        base = _compose_base(project_name(config), path)
    except ComposeError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e
    r = subprocess.run([*base, "exec", "-T", service, *args, "--here"], input=stdin)
    raise typer.Exit(r.returncode)


def _registry_run(path: Path, here: bool, args: list[str], action, embeds: bool = False):
    """``action(registry)`` runs here (local profile or inside a container), or in the stack."""
    config = _load(path, check_credentials=False, check_mounts=False)
    if config.tools.registry is None:
        typer.secho("this config has no tools.registry", fg="red", err=True)
        raise typer.Exit(2)
    if config.is_stack and not here:
        _in_stack(config, ["saf", "registry", *args, "/etc/saf/config.yaml"])
    if embeds:
        _require_credentials(config)
    else:
        _stop_if_missing(_unavailable("tools.registry.url", config.tools.registry.url))
    from .gateway.app import resolve_keys
    from .gateway.tools import make_registry

    async def go():
        # Only `reindex` embeds; the other commands need no model keys.
        registry = make_registry(config, resolve_keys(config) if embeds else {})
        await registry.start()
        try:
            return await action(registry)
        finally:
            await registry.aclose()

    return asyncio.run(go())


@registry_app.command("list")
def registry_list(
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    limit: int = typer.Option(50),
    here: bool = typer.Option(False, hidden=True),
):
    """List saved scripts, newest first."""
    import json

    rows = _registry_run(path, here, ["list", "--limit", str(limit)], lambda r: r.list(limit))
    for row in rows:
        typer.echo(json.dumps(row, default=str))


@registry_app.command("show")
def registry_show(
    script_id: int,
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    here: bool = typer.Option(False, hidden=True),
):
    """Print one saved script with its intent and provenance."""
    import json

    row = _registry_run(path, here, ["show", str(script_id)], lambda r: r.show(script_id))
    if row is None:
        typer.secho(f"no script {script_id}", fg="red", err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps(row, default=str, indent=2))


@registry_app.command("remove")
def registry_remove(
    script_id: int,
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    here: bool = typer.Option(False, hidden=True),
):
    """Remove a saved script, for example one that should not be reused."""
    done = _registry_run(path, here, ["remove", str(script_id)], lambda r: r.remove(script_id))
    if not done:
        typer.secho(f"no script {script_id}", fg="red", err=True)
        raise typer.Exit(1)
    typer.echo(f"removed script {script_id}")


@registry_app.command("reindex")
def registry_reindex(
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    here: bool = typer.Option(False, hidden=True),
):
    """Embed again the scripts saved with another embedding model, so searches find them."""
    count = _registry_run(path, here, ["reindex"], lambda r: r.reindex(), embeds=True)
    typer.echo(f"reindexed {count} scripts")


@graph_app.command("load")
def graph_load(
    inventory: Path = typer.Argument(..., help="YAML or JSON with nodes and edges; - for stdin."),
    path: Path = typer.Argument(Path(DEFAULT_CONFIG)),
    replace: bool = typer.Option(False, help="Delete the SAF nodes first."),
    here: bool = typer.Option(False, hidden=True),
):
    """Load (merge) servers, databases, services and their dependencies into the graph."""
    import yaml

    from .gateway.graph import validate_inventory

    raw = sys.stdin.read() if str(inventory) == "-" else inventory.read_text()
    try:
        data = yaml.safe_load(raw)
        validate_inventory(data)
    except (yaml.YAMLError, ValueError) as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(2) from e
    config = _load(path, check_credentials=False, check_mounts=False)
    if config.tools.graph is None:
        typer.secho("this config has no tools.graph", fg="red", err=True)
        raise typer.Exit(2)
    if config.is_stack and not here:
        args = ["saf", "graph", "load", "-", "/etc/saf/config.yaml"]
        _in_stack(config, args + (["--replace"] if replace else []), stdin=raw.encode())
    _stop_if_missing(_unavailable("tools.graph.auth", config.tools.graph.auth))
    from .gateway.tools import make_graph

    async def go():
        graph = make_graph(config)
        await graph.start()
        try:
            return await graph.load(data, replace=replace)
        finally:
            await graph.aclose()

    try:
        counts = asyncio.run(go())
    except ValueError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e
    typer.echo(f"loaded {counts['nodes']} nodes and {counts['edges']} edges")


@app.command("cluster-gateway", hidden=True)
def cluster_gateway_cmd(path: Path, agent_url: str = typer.Option(...)):
    from .cluster.serve import serve_gateway_node

    config = _load(path, check_mounts=False)
    asyncio.run(serve_gateway_node(config, agent_url))


@app.command("cluster-agent", hidden=True)
def cluster_agent_cmd(
    path: Path,
    gateway_url: str = typer.Option(...),
    egress_url: str | None = typer.Option(None),
):
    from .cluster.serve import serve_agent_node

    config = _load(path, check_credentials=False, check_mounts=False)
    serve_agent_node(config, gateway_url, egress_url)


@app.command("executor-worker", hidden=True)
def executor_worker_cmd(
    path: Path,
    jobs_dir: str = typer.Option(...),
    docker_socket: str | None = typer.Option(None),
    kubernetes_namespace: str | None = typer.Option(None),
    runtime_class: str = typer.Option("gvisor"),
    concurrency: int = typer.Option(2),
):
    from .cluster.serve import serve_executor_worker

    if (docker_socket is None) == (kubernetes_namespace is None):
        raise typer.BadParameter("give --docker-socket or --kubernetes-namespace")
    config = _load(path, check_credentials=False)
    asyncio.run(
        serve_executor_worker(
            config, docker_socket, jobs_dir, concurrency, kubernetes_namespace, runtime_class
        )
    )


@app.command("probe", hidden=True)
def probe_cmd(
    socket: str | None = typer.Option(None),
    path: str = typer.Option("/health"),
    url: str | None = typer.Option(None, help="Probe a TCP URL instead of a socket."),
):
    """Health check: exit 0 if GET <path> on the Unix socket (or GET <url>) answers 200."""
    import httpx

    if (socket is None) == (url is None):
        raise typer.BadParameter("give --socket or --url")
    try:
        if url is not None:
            with httpx.Client(timeout=3, trust_env=False) as c:
                ok = c.get(url).status_code == 200
        else:
            with httpx.Client(transport=httpx.HTTPTransport(uds=socket), timeout=3) as c:
                ok = c.get(f"http://saf{path}").status_code == 200
    except httpx.HTTPError:
        ok = False
    raise typer.Exit(0 if ok else 1)


@app.command("probe-file", hidden=True)
def probe_file_cmd(file: Path, max_age: float = typer.Option(30.0)):
    """Health check: exit 0 if ``file`` was touched in the last ``max_age`` seconds."""
    import time

    try:
        ok = time.time() - file.stat().st_mtime <= max_age
    except OSError:
        ok = False
    raise typer.Exit(0 if ok else 1)


if __name__ == "__main__":
    app()
