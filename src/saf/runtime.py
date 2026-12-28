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

import fcntl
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
from .providers import KNOWN_UPSTREAMS
from .sandbox.image import ensure_image

_BASE_ENV_ALLOW = (
    "PATH",
    "HOME",
    "LANG",
    "TERM",
    "TMPDIR",
    "TZ",
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "SAF_DEBUG",
)
_BASE_ENV_PREFIX = ("LC_",)
# Only what the docker CLI needs to find the daemon; not DOCKER_AUTH_CONFIG.
_EXECUTOR_ENV_ALLOW = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
)

# Unix socket paths are limited to about 104-108 bytes.
_MAX_SOCKET_PATH = 100


def secret_env_names(config: SAFConfig | None) -> set[str]:
    """Every environment variable that may hold a key: never passed outside the gateway."""
    names = {u.default_env for u in KNOWN_UPSTREAMS.values() if u.default_env}
    if config is not None:
        names |= {u.default_env for u in config.upstreams().values() if u.default_env}
        names |= {ref.env for ref in config.credentials.values() if ref.env}
    return names


def filtered_env(
    config: SAFConfig | None = None, extra_allow: tuple[str, ...] = ()
) -> dict[str, str]:
    allow = set(_BASE_ENV_ALLOW) | set(extra_allow)
    secrets = secret_env_names(config)
    return {
        k: v
        for k, v in os.environ.items()
        if (k in allow or k.startswith(_BASE_ENV_PREFIX)) and k not in secrets
    }


def _lock_runtime(runtime: Path) -> int:
    """Hold an exclusive lock on ``runtime`` so two sessions never share its sockets."""
    fd = os.open(runtime / "saf.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise RuntimeError(
            f"another SAF session is running with runtime_dir {runtime}; stop it first, "
            "or give this config a different runtime_dir"
        ) from None
    return fd


@dataclass
class LocalStack:
    config_path: Path
    runtime_dir: Path
    gateway_socket: Path
    executor_socket: Path | None
    processes: list[subprocess.Popen]
    config: SAFConfig | None = None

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
    executor_socket = runtime / "executor.sock" if config.needs_executor else None
    processes: list[subprocess.Popen] = []
    lock = _lock_runtime(runtime)
    try:
        ensure_image(config)  # here, not in the executor, so you see pip's output
        # Sockets left by a session that crashed; no live session holds the lock.
        for sock in (gateway_socket, runtime / "executor.sock"):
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
                env=filtered_env(config, _EXECUTOR_ENV_ALLOW),
            )
            processes.append(executor)
            # The first start may pull the sandbox image.
            _wait_healthy(executor_socket, executor, "executor", log, timeout=300)

        yield LocalStack(config_path, runtime, gateway_socket, executor_socket, processes, config)
    finally:
        _stop(processes)
        os.close(lock)


def run_agent_process(stack: LocalStack, *args: str) -> int:
    """Run the agent in its own process with a key-free environment."""
    return subprocess.call(stack.agent_command(*args), env=filtered_env(stack.config))
