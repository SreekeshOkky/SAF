"""``saf up`` / ``down`` / ``logs`` / ``status``: drive Docker Compose."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from ..config.models import SAFConfig
from .compose import BASE_IMAGE, Rendered, project_name


class ComposeError(RuntimeError):
    pass


def _compose_base(project: str, compose_file: Path) -> list[str]:
    if shutil.which("docker") is None:
        raise ComposeError("the docker CLI is not installed")
    check = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True)
    if check.returncode != 0:
        raise ComposeError("Docker Compose v2 is required (`docker compose version` failed)")
    return ["docker", "compose", "-p", project, "-f", str(compose_file)]


def compose_file_for(config: SAFConfig) -> Path:
    return (config.base_dir / ".saf" / "compose.yaml").resolve()


def _refresh_base() -> None:
    """Get the newest base image. A build alone would use the one on this machine for ever.
    Not `build --pull`, which fails without a registry: the old one is better than none."""
    pulled = subprocess.run(
        ["docker", "pull", "--quiet", BASE_IMAGE], capture_output=True, text=True
    )
    if pulled.returncode != 0:
        why = (pulled.stderr.strip().splitlines() or ["unknown error"])[-1]
        print(
            f"warning: could not check for a newer {BASE_IMAGE} ({why[:300]}). Building from the "
            "one on this machine, if there is one; it may lack security fixes",
            file=sys.stderr,
        )


def up(rendered: Rendered, config: SAFConfig, build: bool = True, wait: bool = True) -> None:
    base = _compose_base(rendered.project, rendered.compose_file)
    env = dict(os.environ)
    if build and config.compose.build:
        env.setdefault("DOCKER_BUILDKIT", "1")
        # The build record holds a time, so with it an unchanged image gets a new id each time,
        # and some Compose versions (5.1.3) then replace every service.
        env.setdefault("BUILDX_NO_DEFAULT_ATTESTATIONS", "1")
        _refresh_base()
        built = [n for n, s in rendered.compose["services"].items() if "build" in s]
        r = subprocess.run([*base, "build", *built], env=env)
        if r.returncode != 0:
            raise ComposeError("building the SAF image failed")
    cmd = [*base, "up", "-d", "--remove-orphans"]
    if wait:
        cmd += ["--wait", "--wait-timeout", "300"]
    r = subprocess.run(cmd, env=env)
    if r.returncode != 0:
        raise ComposeError("`docker compose up` failed; run `saf logs` to see why")


def run_compose(config: SAFConfig, *args: str) -> int:
    path = compose_file_for(config)
    if not path.exists():
        raise ComposeError(f"no stack found at {path}; run `saf up` first")
    return subprocess.call([*_compose_base(project_name(config), path), *args])
