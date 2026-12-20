from __future__ import annotations

import shutil
import socket
import subprocess
import threading
import time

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


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
