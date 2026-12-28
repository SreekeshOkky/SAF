"""Subprocess backend: bubblewrap on Linux, for quick runs without Docker.

It isolates the filesystem, network, PIDs and IPC with Linux namespaces and
caps memory, CPU time and file size with rlimits. ``/tmp`` is a tmpfs capped at
``limits.tmp`` (bubblewrap 0.9 or newer is required for that). It shares the host kernel and
has no PID-count limit, so prefer the Docker backend (with gVisor) for anything
beyond local development.
"""

from __future__ import annotations

import os
import resource
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ..config.models import SandboxConfig, parse_size
from .base import RunResult, StagedMount, run_process
from .docker import SandboxUnavailable
from .files import RUNNER, FileChannel

_ROOT_DIRS = ("/bin", "/lib", "/lib32", "/lib64", "/libx32", "/sbin")


def _find_python() -> str:
    """A system Python under /usr, resolved past symlinks (``/etc`` is not mounted)."""
    for candidate in ("/usr/bin/python3", "/usr/local/bin/python3"):
        real = os.path.realpath(candidate)
        if os.path.exists(real) and real.startswith("/usr/"):
            return real
    raise SandboxUnavailable("no system python3 found under /usr")


def _supports_tmpfs_size(bwrap: str) -> bool:
    """``--size`` (cap a tmpfs) arrived in bubblewrap 0.9."""
    try:
        out = subprocess.run([bwrap, "--help"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return "--size" in out.stdout + out.stderr


class SubprocessBackend:
    name = "subprocess"

    def __init__(self, config: SandboxConfig):
        self.config = config
        self.bwrap: str | None = None
        self.python: str | None = None
        self.mode: str | None = None

    async def prepare(self) -> None:
        if not sys.platform.startswith("linux"):
            if not self.config.allow_unsandboxed:
                raise SandboxUnavailable(
                    "the subprocess backend needs Linux and bubblewrap; use backend: docker"
                )
        self.bwrap = shutil.which("bwrap")
        if self.bwrap is None and not self.config.allow_unsandboxed:
            raise SandboxUnavailable(
                "bubblewrap (bwrap) is not installed; install it or use backend: docker"
            )
        if self.bwrap is not None and not _supports_tmpfs_size(self.bwrap):
            raise SandboxUnavailable(
                "this bubblewrap is too old to cap the size of /tmp (needs 0.9 or newer); "
                "upgrade it or use backend: docker"
            )
        if self.bwrap is None and self.config.files:
            raise SandboxUnavailable(
                "sandbox.files needs a real sandbox; install bubblewrap or use backend: docker"
            )
        self.mode = "bwrap" if self.bwrap else "unsandboxed"
        self.python = _find_python() if self.bwrap else sys.executable

    def _limits(self):
        lim = self.config.limits
        memory = lim.memory_bytes
        file_size = max(lim.output * 4, self.config.files.max_bytes if self.config.files else 0)
        cpu = max(1, int(lim.timeout) + 1)

        def apply() -> None:
            resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
            resource.setrlimit(resource.RLIMIT_FSIZE, (file_size, file_size))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        return apply

    def build_argv(self, script_dir: Path, mounts: list[StagedMount]) -> list[str]:
        assert self.bwrap and self.python
        argv = [
            self.bwrap,
            "--unshare-all",  # network, pid, ipc, uts, user, cgroup namespaces
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--setenv",
            "HOME",
            "/tmp",
            "--setenv",
            "PATH",
            "/usr/local/bin:/usr/bin:/bin",
            "--setenv",
            "PYTHONDONTWRITEBYTECODE",
            "1",
            "--ro-bind",
            "/usr",
            "/usr",
        ]
        for d in _ROOT_DIRS:
            if os.path.islink(d):
                argv += ["--symlink", os.readlink(d), d]
            elif os.path.isdir(d):
                argv += ["--ro-bind", d, d]
        argv += [
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--size",
            str(parse_size(self.config.limits.tmp)),
            "--tmpfs",
            "/tmp",
            "--ro-bind",
            str(script_dir),
            "/sandbox",
        ]
        for m in mounts:
            argv += ["--ro-bind", str(m.host_path), m.dst]
        script = RUNNER if self.config.files else "main.py"
        argv += ["--chdir", "/tmp", self.python, "-I", f"/sandbox/{script}"]
        return argv

    async def run(
        self, script_dir: Path, mounts: list[StagedMount], files: FileChannel | None = None
    ) -> RunResult:
        if self.mode is None:
            await self.prepare()
        lim = self.config.limits
        if self.mode == "bwrap":
            result = await run_process(
                self.build_argv(script_dir, mounts),
                timeout=self.config.run_seconds,
                output_limit=lim.output,
                env={"PATH": "/usr/bin:/bin"},
                preexec_fn=self._limits(),
                files=files,
            )
            if files is not None and result.exit_code == 124:  # the runner stopped the code
                result.timed_out = True
            return result
        # Unsandboxed: for tests only. Mounts are not remapped.
        with tempfile.TemporaryDirectory(prefix="saf-tmp-") as tmp:
            return await run_process(
                [self.python or sys.executable, "-I", str(script_dir / "main.py")],
                timeout=lim.timeout,
                output_limit=lim.output,
                env={"PATH": "/usr/bin:/bin", "HOME": tmp},
                preexec_fn=self._limits(),
            )

    def describe(self) -> dict[str, object]:
        return {
            "backend": self.name,
            "mode": self.mode,
            "network": "none" if self.mode == "bwrap" else "host (unsandboxed)",
            "memory": self.config.limits.memory,
            "timeout_s": self.config.limits.timeout,
        }
