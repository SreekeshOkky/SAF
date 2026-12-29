"""Builds the sandbox image for ``sandbox.packages``.

Sandboxes have no network, so packages are installed ahead of time, into an image
made from ``sandbox.image``. Only ``saf up``, ``saf run`` and ``saf chat`` build it, as
you, with your Docker access. The executor never does: the Docker proxy lets it neither
build images nor pull this one.

pip takes wheels only, so installing runs no code from the packages. That code first
runs inside a sandbox.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from ..config.models import SAFConfig
from .docker import SandboxUnavailable

DOCKERFILE = """\
FROM {base}
USER 0:0
COPY requirements.txt /tmp/saf-requirements.txt
RUN --mount=type=secret,id=build_ca,required=false \\
    if [ -f /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi; \\
    python -m pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore \\
    --only-binary :all: -r /tmp/saf-requirements.txt
"""


def build_ca(config: SAFConfig) -> Path | None:
    """The CA certificate that image builds trust, if one is set."""
    ca = config.compose.build_ca or os.environ.get("SAF_BUILD_CA_CERT")
    return config.resolve_path(ca) if ca else None


def ensure_image(config: SAFConfig, docker: str = "docker") -> bool:
    """Build the image for ``sandbox.packages`` unless it exists. True if it was built."""
    sandbox = config.sandbox
    if sandbox is None or not sandbox.packages or not config.needs_executor:
        return False
    try:
        found = subprocess.run(
            [docker, "image", "inspect", sandbox.run_image], capture_output=True, text=True
        )
    except FileNotFoundError as e:
        raise SandboxUnavailable("the docker CLI is not installed") from e
    if found.returncode == 0:
        return False
    # The image is missing, or Docker is. Tell them apart before blaming the packages.
    server = subprocess.run(
        [docker, "version", "--format", "{{.Server.Version}}"], capture_output=True, text=True
    )
    if server.returncode != 0:
        raise SandboxUnavailable(f"cannot reach Docker: {server.stderr.strip()[:500]}")
    argv = [docker, "build", "--tag", sandbox.run_image]
    ca = build_ca(config)
    if ca is not None:
        if not ca.is_file():
            raise SandboxUnavailable(
                f"the CA certificate for image builds is not a file: {ca} (compose.build_ca or "
                "SAF_BUILD_CA_CERT)"
            )
        argv += ["--secret", f"id=build_ca,src={ca}"]
    # An empty folder but for these two files, so nothing of yours is sent to the build.
    with tempfile.TemporaryDirectory(prefix="saf-image-") as context:
        Path(context, "Dockerfile").write_text(DOCKERFILE.format(base=sandbox.image))
        Path(context, "requirements.txt").write_text("\n".join(sandbox.packages) + "\n")
        built = subprocess.run(
            [*argv, context], env={**os.environ, "DOCKER_BUILDKIT": "1"}, stdout=2
        )
    if built.returncode != 0:
        raise SandboxUnavailable(
            f"could not install sandbox.packages ({', '.join(sandbox.packages)}) on "
            f"{sandbox.image}; the build output above has the reason. If pip found no matching "
            "version there, the package may have no wheel for this Python: SAF installs only "
            "wheels, because it does not run packages' own build scripts"
        )
    return True
