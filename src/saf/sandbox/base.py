"""What every sandbox backend shares: the result type, staging and output capture."""

from __future__ import annotations

import asyncio
import fnmatch
import os
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from ..config.models import SandboxConfig
from .files import Capture, FileChannel

# Files dropped when a mount is copied with `scrub: true`. Started from the
# Anthropic secure deployment guide's list of files that leak credentials.
# Matched case-insensitively against each file name.
SCRUB_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    ".envrc",
    ".git-credentials",
    ".pgpass",
    ".boto",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "*-service-account.json",
    "application_default_credentials.json",
    "credentials.json",
    "credentials",  # ~/.aws/credentials and similar
    "credentials.db",  # gcloud
    "access_tokens.db",  # gcloud
    "*.keystore",
    "*.jks",
    "*.kdbx",
)
# Directories dropped whole, matched case-insensitively against the directory name.
SCRUB_DIRS = (
    ".aws",
    ".azure",
    ".gcloud",
    ".kube",
    ".docker",
    ".ssh",
    ".gnupg",
    ".git",
    ".password-store",
    ".terraform.d",
)
# Directories dropped when they sit directly under a `.config` directory.
SCRUB_CONFIG_DIRS = ("gcloud", "gh", "hub", "doctl", "op", "rclone", "1password")


def _is_secret_dir(parent: str, name: str) -> bool:
    lowered = name.lower()
    if lowered in SCRUB_DIRS:
        return True
    return os.path.basename(parent.rstrip(os.sep)).lower() == ".config" and (
        lowered in SCRUB_CONFIG_DIRS
    )


def _is_secret_file(name: str) -> bool:
    lowered = name.lower()
    return any(fnmatch.fnmatchcase(lowered, pat) for pat in SCRUB_PATTERNS)


def _secret_ancestor(path: Path) -> Path | None:
    """The first directory in ``path`` (itself included) that the scrubber would drop."""
    parts = path.parts
    for i in range(1, len(parts)):
        if i == len(parts) - 1 and not path.is_dir():
            break  # the last part is a file; checked by name instead
        if _is_secret_dir(parts[i - 1], parts[i]):
            return Path(*parts[: i + 1])
    return None


@dataclass
class RunResult:
    exit_code: int
    stdout: str
    stderr: str
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    timed_out: bool = False
    duration_ms: int = 0

    extra: bytes | bytearray = b""
    """What followed the marker on stdout, when the run had a ``FileChannel``."""

    def to_dict(self) -> dict[str, object]:
        out = asdict(self)
        del out["extra"]
        return out


@dataclass
class StagedMount:
    host_path: Path
    dst: str


class SandboxBackend(Protocol):
    name: str

    async def prepare(self) -> None:
        """One-time checks and setup (pull the image, find bubblewrap)."""

    async def run(
        self, script_dir: Path, mounts: list[StagedMount], files: FileChannel | None = None
    ) -> RunResult:
        """Run ``/sandbox/main.py`` with ``script_dir`` mounted read-only at ``/sandbox``.
        ``files`` is given when ``sandbox.files`` is on."""

    def describe(self) -> dict[str, object]:
        """Facts for ``saf doctor`` and the audit log."""


def _scrub_ignore(directory: str, names: list[str]) -> set[str]:
    dropped = set()
    for name in names:
        full = os.path.join(directory, name)
        if os.path.islink(full):
            dropped.add(name)  # a link could point outside the mount
        elif os.path.isdir(full):
            if _is_secret_dir(directory, name):
                dropped.add(name)
        elif _is_secret_file(name):
            dropped.add(name)
    return dropped


def stage_mount(src: Path, staging_root: Path, index: int, scrub: bool) -> Path:
    """Return the host path to mount. With ``scrub``, a filtered copy under ``staging_root``.

    Raises ``ValueError`` for a missing source or one that is itself a credential path.
    """
    if not src.exists():
        # Docker would otherwise create the missing directory on the host, as root.
        raise ValueError(f"mount source {src} does not exist")
    if not scrub:
        return src
    secret = _secret_ancestor(src.resolve())
    if secret is not None:
        raise ValueError(f"{src} is inside {secret}, which holds credentials, and was not mounted")
    target = staging_root / f"mount-{index}"
    if src.is_dir():
        shutil.copytree(src, target, symlinks=True, ignore=_scrub_ignore)
    else:
        if _is_secret_file(src.name):
            raise ValueError(f"{src} looks like a credential file and was not mounted")
        target.mkdir(parents=True)
        shutil.copy2(src, target / src.name)
        return target / src.name
    return target


async def read_capped(stream: asyncio.StreamReader | None, into: Capture) -> None:
    """Read a stream to its end, keeping what ``into`` has room for."""
    while stream is not None and (chunk := await stream.read(65536)):
        into.feed(chunk)


async def run_process(
    argv: list[str],
    *,
    timeout: float,
    output_limit: int,
    env: dict[str, str] | None = None,
    on_timeout: list[str] | None = None,
    preexec_fn=None,
    files: FileChannel | None = None,
) -> RunResult:
    """Start ``argv``, capture capped output, and kill it after ``timeout`` seconds."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        preexec_fn=preexec_fn,
        start_new_session=True,
    )
    out = files.capture(output_limit) if files else Capture(output_limit)
    err = Capture(output_limit)
    readers = asyncio.gather(read_capped(proc.stdout, out), read_capped(proc.stderr, err))
    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except TimeoutError:
        timed_out = True
        if on_timeout:
            killer = await asyncio.create_subprocess_exec(
                *on_timeout, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            await killer.wait()
        try:
            os.killpg(proc.pid, 9)
        except ProcessLookupError:
            pass
        await proc.wait()
    await readers
    return RunResult(
        exit_code=proc.returncode if proc.returncode is not None else -1,
        stdout=out.text(),
        stderr=err.text(),
        stdout_truncated=out.cut,
        stderr_truncated=err.cut,
        timed_out=timed_out,
        duration_ms=round((loop.time() - started) * 1000),
        extra=out.extra,
    )


def make_backend(
    config: SandboxConfig, profile: str = "local", docker_socket: str | None = None
) -> SandboxBackend:
    if config.backend == "docker" and docker_socket:
        from .engine import DockerEngineBackend

        return DockerEngineBackend(config, docker_socket, profile=profile)
    if config.backend == "docker":
        from .docker import DockerBackend

        return DockerBackend(config, profile=profile)
    from .subprocess import SubprocessBackend

    return SubprocessBackend(config)
