from __future__ import annotations

import os
import random
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest
import uvicorn


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


def bwrap_available() -> bool:
    if shutil.which("bwrap") is None:
        return False
    probe = subprocess.run(
        ["bwrap", "--unshare-all", "--ro-bind", "/", "/", "/usr/bin/true"], capture_output=True
    )
    return probe.returncode == 0


requires_docker = pytest.mark.skipif(not docker_available(), reason="needs a Docker daemon")
requires_bwrap = pytest.mark.skipif(not bwrap_available(), reason="needs working bubblewrap")


class ServerThread:
    """Run an ASGI app with uvicorn in a background thread."""

    def __init__(self, app, **kwargs):
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="warning", **kwargs))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=10)


_given: set[int] = set()


def free_port() -> int:
    """A port for a server that starts later. It is below the range the system takes
    ports for outgoing connections from, or one of those could have it by then."""
    while True:
        port = random.randrange(20_000, 32_000)
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
        if port not in _given:
            _given.add(port)
            return port


@pytest.fixture
def sock_dir():
    """A short directory to bind Unix sockets in.

    A socket path must fit in sun_path (104 bytes on macOS, 108 on Linux), and
    pytest's tmp_path can be longer than that, above all under macOS's $TMPDIR.
    /tmp keeps the path short wherever it exists.
    """
    base = "/tmp" if os.path.isdir("/tmp") else None
    path = Path(tempfile.mkdtemp(prefix="saf-", dir=base))
    yield path
    shutil.rmtree(path, ignore_errors=True)
