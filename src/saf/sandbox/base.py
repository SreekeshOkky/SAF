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

# Files dropped when a mount is copied with `scrub: true`. Taken from the
# Anthropic secure deployment guide's list of files that leak credentials.
SCRUB_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    ".git-credentials",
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
)
SCRUB_DIRS = (".aws", ".azure", ".gcloud", ".kube", ".docker", ".ssh", ".gnupg", ".git")


@dataclass
class RunResult:
    exit_code: int
    stdout: str
    stderr: str
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    timed_out: bool = False
    duration_ms: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class StagedMount:
    host_path: Path
    dst: str


class SandboxBackend(Protocol):
    name: str

    async def prepare(self) -> None:
        """One-time checks and setup (pull the image, find bubblewrap)."""

    async def run(self, script_dir: Path, mounts: list[StagedMount]) -> RunResult:
        """Run ``/sandbox/main.py`` with ``script_dir`` mounted read-only at ``/sandbox``."""

    def describe(self) -> dict[str, object]:
        """Facts for ``saf doctor`` and the audit log."""


def _scrub_ignore(directory: str, names: list[str]) -> set[str]:
    dropped = set()
    for name in names:
        full = os.path.join(directory, name)
        if os.path.islink(full):
            dropped.add(name)  # a link could point outside the mount
        elif os.path.isdir(full) and name in SCRUB_DIRS:
            dropped.add(name)
        elif any(fnmatch.fnmatch(name, pat) for pat in SCRUB_PATTERNS):
            dropped.add(name)
    return dropped


def stage_mount(src: Path, staging_root: Path, index: int, scrub: bool) -> Path:
    """Return the host path to mount. With ``scrub``, a filtered copy under ``staging_root``."""
    if not scrub:
        return src
    target = staging_root / f"mount-{index}"
    if src.is_dir():
        shutil.copytree(src, target, symlinks=True, ignore=_scrub_ignore)
    else:
        if src.name in _scrub_ignore(str(src.parent), [src.name]):
            raise ValueError(f"{src} looks like a credential file and was not mounted")
        target.mkdir(parents=True)
        shutil.copy2(src, target / src.name)
        return target / src.name
    return target


async def read_capped(stream: asyncio.StreamReader | None, limit: int) -> tuple[bytes, bool]:
    """Read a stream to its end, keeping at most ``limit`` bytes."""
    if stream is None:
        return b"", False
    kept = bytearray()
    truncated = False
    while chunk := await stream.read(65536):
        room = limit - len(kept)
        if room > 0:
            kept.extend(chunk[:room])
        if len(chunk) > room:
            truncated = True
    return bytes(kept), truncated


async def run_process(
    argv: list[str],
    *,
    timeout: float,
    output_limit: int,
    env: dict[str, str] | None = None,
    on_timeout: list[str] | None = None,
    preexec_fn=None,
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
    readers = asyncio.gather(
        read_capped(proc.stdout, output_limit), read_capped(proc.stderr, output_limit)
    )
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
    (out, out_cut), (err, err_cut) = await readers
    return RunResult(
        exit_code=proc.returncode if proc.returncode is not None else -1,
        stdout=out.decode("utf-8", "replace"),
        stderr=err.decode("utf-8", "replace"),
        stdout_truncated=out_cut,
        stderr_truncated=err_cut,
        timed_out=timed_out,
        duration_ms=round((loop.time() - started) * 1000),
    )


def make_backend(config: SandboxConfig, profile: str = "local") -> SandboxBackend:
    if config.backend == "docker":
        from .docker import DockerBackend

        return DockerBackend(config, profile=profile)
    from .subprocess import SubprocessBackend

    return SubprocessBackend(config)
