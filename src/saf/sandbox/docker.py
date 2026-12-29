"""Docker backend: one hardened, throwaway container per run.

The flags follow the hardened example in the Anthropic secure deployment guide.
gVisor (``runsc``) is used when the Docker daemon has it.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path

from ..config.models import SandboxConfig
from .base import RunResult, StagedMount, run_process
from .spec import seccomp_profile


class SandboxUnavailable(RuntimeError):
    pass


# Never pulled: a registry could hold someone else's image under the same name.
MISSING_PACKAGES_IMAGE = (
    "the sandbox image with sandbox.packages is missing; "
    "`saf up`, `saf run` and `saf chat` build it"
)


async def _capture(*argv: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await proc.communicate()
    return proc.returncode or 0, out.decode("utf-8", "replace").strip()


async def docker_runtimes(docker: str = "docker") -> list[str]:
    code, out = await _capture(docker, "info", "--format", "{{json .Runtimes}}")
    if code != 0:
        raise SandboxUnavailable(f"cannot reach the Docker daemon: {out}")
    try:
        return sorted(json.loads(out))
    except (json.JSONDecodeError, TypeError):
        return []


def choose_runtime(config: SandboxConfig, runtimes: list[str], profile: str) -> str:
    """Pick runsc or runc from what the daemon offers and what the config allows."""
    wanted = config.runtime
    if wanted == "runsc" and "runsc" not in runtimes:
        raise SandboxUnavailable(
            "sandbox.runtime is runsc but Docker has no runsc runtime; install gVisor "
            "(https://gvisor.dev/docs/user_guide/install/) or set runtime: auto"
        )
    if wanted == "auto":
        wanted = "runsc" if "runsc" in runtimes else "runc"
    if wanted == "runc" and profile != "local" and not config.allow_runc:
        raise SandboxUnavailable(
            f"gVisor is required in the {profile} profile and Docker doesn't have it. Install it "
            "(https://gvisor.dev/docs/user_guide/install/), or set sandbox.allow_runc: true to "
            "use Docker's default runtime, which shares the host's kernel with the sandbox"
        )
    return wanted


class DockerBackend:
    name = "docker"

    def __init__(self, config: SandboxConfig, profile: str = "local", docker: str = "docker"):
        self.config = config
        self.profile = profile
        self.docker = docker
        self.runtime: str | None = None  # resolved in prepare()
        self._seccomp_path: str | None = None

    async def prepare(self) -> None:
        if shutil.which(self.docker) is None:
            raise SandboxUnavailable("the docker CLI is not installed")
        runtimes = await docker_runtimes(self.docker)
        self.runtime = choose_runtime(self.config, runtimes, self.profile)
        fd, path = tempfile.mkstemp(prefix="saf-seccomp-", suffix=".json")
        with os.fdopen(fd, "w") as f:
            f.write(seccomp_profile())
        os.chmod(path, 0o644)
        self._seccomp_path = path

        code, _ = await _capture(self.docker, "image", "inspect", self.config.run_image)
        if code != 0 and self.config.packages:
            raise SandboxUnavailable(MISSING_PACKAGES_IMAGE)
        if code != 0:
            code, out = await _capture(self.docker, "pull", "--quiet", self.config.image)
            if code != 0:
                raise SandboxUnavailable(f"cannot pull sandbox image {self.config.image}: {out}")

    def build_argv(self, name: str, script_dir: Path, mounts: list[StagedMount]) -> list[str]:
        c, lim = self.config, self.config.limits
        argv = [
            self.docker,
            "run",
            "--rm",
            "--pull",
            "never",  # prepare() did; a registry could hold another image by this name
            "--name",
            name,
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            *(["--security-opt", f"seccomp={self._seccomp_path}"] if self._seccomp_path else []),
            "--read-only",
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,nodev,size={lim.tmp}",
            "--memory",
            lim.memory,
            "--memory-swap",
            lim.memory,
            "--cpus",
            str(lim.cpus),
            "--pids-limit",
            str(lim.pids),
            "--ipc",
            "private",
            "--user",
            c.user,
            "--workdir",
            "/tmp",
            "--env",
            "HOME=/tmp",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "PYTHONUNBUFFERED=1",
            "--label",
            "saf.sandbox=1",
            "--volume",
            f"{script_dir}:/sandbox:ro",
        ]
        for m in mounts:
            argv += ["--volume", f"{m.host_path}:{m.dst}:ro"]
        if self.runtime == "runsc":
            argv += ["--runtime", "runsc"]
        # coreutils `timeout` enforces the limit on the code itself (exit 124);
        # the outer timeout in run() also covers container start-up.
        argv += [
            c.run_image,
            "timeout",
            "-k",
            "2",
            f"{lim.timeout:g}",
            "python",
            "-I",
            "/sandbox/main.py",
        ]
        return argv

    def _image_deleted(self) -> str:
        if self.config.packages:
            return MISSING_PACKAGES_IMAGE
        return f"the sandbox image {self.config.image} was deleted; restart SAF to pull it again"

    async def run(self, script_dir: Path, mounts: list[StagedMount]) -> RunResult:
        if self.runtime is None:
            await self.prepare()
        name = f"saf-sbx-{uuid.uuid4().hex[:12]}"
        argv = self.build_argv(name, script_dir, mounts)
        try:
            result = await run_process(
                argv,
                timeout=self.config.limits.timeout + 15,
                output_limit=self.config.limits.output,
                on_timeout=[self.docker, "kill", name],
            )
            # 125 with this prefix is the docker CLI's own failure, not the code's.
            if result.exit_code == 125 and result.stderr.startswith("docker: "):
                if "No such image" in result.stderr:
                    raise SandboxUnavailable(self._image_deleted())
                raise SandboxUnavailable(result.stderr.strip()[:500])
            if result.exit_code == 124:
                result.timed_out = True
            return result
        finally:
            # --rm covers the normal case; this covers a killed client.
            await _capture(self.docker, "rm", "--force", name)

    def describe(self) -> dict[str, object]:
        return {
            "backend": self.name,
            "runtime": self.runtime,
            "image": self.config.run_image,
            "network": "none",
            "memory": self.config.limits.memory,
            "pids": self.config.limits.pids,
            "timeout_s": self.config.limits.timeout,
        }
