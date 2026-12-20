"""The ``saf`` command."""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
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


def _load(path: Path, check_credentials: bool = True):
    try:
        report = load_config(path, check_credentials=check_credentials)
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
        for m in s.mounts:
            typer.echo(f"  mount:    {m.src} -> {m.dst} (ro{', scrubbed' if s.scrub else ''})")
    tools = [n for n, v in config.tools if v is not None and v.enabled]
    typer.echo(f"  tools:    {', '.join(tools) or 'none'}")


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


def _run_local(path: Path, *agent_args: str) -> None:
    from .runtime import local_stack, run_agent_process

    config = _load(path)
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
):
    """Send one prompt and print the answer."""
    _run_local(config, "--prompt", prompt)


@app.command()
def chat(path: Path = typer.Argument(Path(DEFAULT_CONFIG))):
    """Chat with the agent in the terminal."""
    _run_local(path)


# ---- internal commands, started by `saf run` and `saf chat` ---------------


def _serve(app_, socket: Path) -> None:
    import uvicorn

    os.umask(0o077)  # the socket is only for this user
    uvicorn.run(app_, uds=str(socket), log_level="warning")


@app.command("gateway", hidden=True)
def gateway_cmd(path: Path, socket: Path = typer.Option(...)):
    from .gateway import create_app

    _serve(create_app(_load(path)), socket)


@app.command("executor", hidden=True)
def executor_cmd(path: Path, socket: Path = typer.Option(...)):
    from .executor import create_app

    # The executor never reads secrets, so it does not check them.
    _serve(create_app(_load(path, check_credentials=False)), socket)


@app.command("agent-worker", hidden=True)
def agent_worker(
    path: Path,
    gateway_socket: Path = typer.Option(...),
    executor_socket: Path | None = typer.Option(None),
    prompt: str | None = typer.Option(None),
):
    from .agent.session import chat_loop, one_shot

    config = _load(path, check_credentials=False)  # the agent has no keys, by design
    if prompt is not None:
        asyncio.run(one_shot(config, gateway_socket, executor_socket, prompt))
    else:
        asyncio.run(chat_loop(config, gateway_socket, executor_socket))


if __name__ == "__main__":
    app()
