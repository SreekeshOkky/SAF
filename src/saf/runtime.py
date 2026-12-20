"""Start the local profile: gateway, executor and agent as separate processes.

Each process gets only the environment it needs. The gateway gets the full
environment so it can read ``{env: ...}`` secrets. The executor and the agent
get an allowlisted environment with no keys in it.

In the ``local`` profile all three processes run as your user on your machine.
That keeps keys out of the agent's environment and memory, but a process of the
same user could still read another's memory. The ``compose`` profile (Phase 1)
puts each one in its own hardened container.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

from .config.models import SAFConfig

_BASE_ENV_ALLOW = ("PATH", "HOME", "LANG", "TERM", "TMPDIR", "TZ", "VIRTUAL_ENV", "PYTHONPATH")
_BASE_ENV_PREFIX = ("LC_", "SAF_")
_EXECUTOR_ENV_PREFIX = ("DOCKER_",)

# Unix socket paths are limited to about 104-108 bytes.
_MAX_SOCKET_PATH = 100


def filtered_env(extra_prefixes: tuple[str, ...] = ()) -> dict[str, str]:
    prefixes = _BASE_ENV_PREFIX + extra_prefixes
    return {k: v for k, v in os.environ.items() if k in _BASE_ENV_ALLOW or k.startswith(prefixes)}


@dataclass
class LocalStack:
    config_path: Path
    runtime_dir: Path
    gateway_socket: Path
    executor_socket: Path | None
    processes: list[subprocess.Popen]

    def agent_command(self, *args: str) -> list[str]:
        cmd = [
            sys.executable,
            "-m",
            "saf.cli",
            "agent-worker",
            str(self.config_path),
            "--gateway-socket",
            str(self.gateway_socket),
        ]
        if self.executor_socket:
            cmd += ["--executor-socket", str(self.executor_socket)]
        return cmd + list(args)


def _runtime_dir(config: SAFConfig) -> Path:
    path = config.runtime_path
    if len(str(path / "executor.sock")) > _MAX_SOCKET_PATH:
        path = Path(tempfile.mkdtemp(prefix="saf-"))
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _wait_healthy(socket: Path, proc: subprocess.Popen, name: str, log: Path, timeout: float):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"the {name} exited at start-up:\n{log.read_text()[-2000:]}")
        if socket.exists():
            try:
                with httpx.Client(transport=httpx.HTTPTransport(uds=str(socket)), timeout=2) as c:
                    if c.get(f"http://saf-{name}/health").status_code == 200:
                        return
            except httpx.HTTPError:
                pass
        time.sleep(0.1)
    raise RuntimeError(f"the {name} did not become healthy in {timeout:g}s; see {log}")


def _stop(processes: list[subprocess.Popen]) -> None:
    for p in processes:
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)
    for p in processes:
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()


@contextmanager
def local_stack(config: SAFConfig, config_path: Path) -> Iterator[LocalStack]:
    runtime = _runtime_dir(config)
    gateway_socket = runtime / "gateway.sock"
    executor_socket = runtime / "executor.sock" if config.sandbox else None
    processes: list[subprocess.Popen] = []
    try:
        for sock in (gateway_socket, executor_socket):
            if sock is not None and sock.exists():
                sock.unlink()

        log = runtime / "gateway.log"
        gateway = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "saf.cli",
                "gateway",
                str(config_path),
                "--socket",
                str(gateway_socket),
            ],
            stdout=log.open("w"),
            stderr=subprocess.STDOUT,
            env=dict(os.environ),
        )
        processes.append(gateway)
        _wait_healthy(gateway_socket, gateway, "gateway", log, timeout=30)

        if executor_socket is not None:
            log = runtime / "executor.log"
            executor = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "saf.cli",
                    "executor",
                    str(config_path),
                    "--socket",
                    str(executor_socket),
                ],
                stdout=log.open("w"),
                stderr=subprocess.STDOUT,
                env=filtered_env(_EXECUTOR_ENV_PREFIX),
            )
            processes.append(executor)
            # The first start may pull the sandbox image.
            _wait_healthy(executor_socket, executor, "executor", log, timeout=300)

        yield LocalStack(config_path, runtime, gateway_socket, executor_socket, processes)
    finally:
        _stop(processes)


def run_agent_process(stack: LocalStack, *args: str) -> int:
    """Run the agent in its own process with a key-free environment."""
    return subprocess.call(stack.agent_command(*args), env=filtered_env())
