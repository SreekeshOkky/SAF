"""The hardened container every sandbox run uses, as a Docker Engine API body.

The Docker socket proxy (``saf.dockerproxy``) checks every create request
against the same rules, so the executor cannot ask for anything weaker.
"""

from __future__ import annotations

import json
import re
from functools import cache
from importlib import resources
from pathlib import Path

from ..config.models import SandboxConfig
from .base import StagedMount
from .files import RUNNER

SANDBOX_LABEL = "saf.sandbox"
SANDBOX_NAME_PREFIX = "saf-sbx-"
SANDBOX_ENV = ("HOME=/tmp", "PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1")

# Removed from Docker's default seccomp profile: process tracing, reading or
# writing another process's memory, and creating new namespaces. Python code
# has no use for them, and they are common steps in container escapes.
SECCOMP_EXTRA_DENY = frozenset(
    {
        "ptrace",
        "process_vm_readv",
        "process_vm_writev",
        "kcmp",
        "pidfd_getfd",
        "unshare",
        "setns",
        "userfaultfd",
        "perf_event_open",
        "bpf",
        "keyctl",
        "add_key",
        "request_key",
        "io_uring_setup",
        "io_uring_enter",
        "io_uring_register",
    }
)

_DOCKER_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([bkmg])?b?\s*$", re.IGNORECASE)


def docker_bytes(value: str) -> int:
    """Docker's own size rule: ``256m`` is 256 MiB, as in ``docker run --memory 256m``."""
    match = _DOCKER_SIZE.match(value)
    if not match:
        raise ValueError(f"cannot read size {value!r}")
    number, unit = match.groups()
    return int(
        float(number) * {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[(unit or "b").lower()]
    )


def log_max_bytes(output_limit: int) -> int:
    """Largest container log a sandbox may keep. SAF reads the output as it is written, not
    from this log; the cap keeps a run from filling the host's disk."""
    return max(output_limit * 4, 65536)


@cache
def seccomp_profile() -> str:
    """Docker's default seccomp profile with ``SECCOMP_EXTRA_DENY`` removed, as JSON."""
    raw = resources.files("saf.deploy").joinpath("moby-seccomp-default.json").read_text()
    profile = json.loads(raw)
    rules = []
    for rule in profile["syscalls"]:
        names = [n for n in rule["names"] if n not in SECCOMP_EXTRA_DENY]
        if names:
            rules.append({**rule, "names": names})
    profile["syscalls"] = rules
    return json.dumps(profile, separators=(",", ":"))


def sandbox_command(config: SandboxConfig) -> list[str]:
    # coreutils `timeout` enforces the limit on the code itself (exit 124).
    # With `files`, a runner starts the code, holds it to the limit and sends its files.
    script = RUNNER if config.files else "main.py"
    return ["timeout", "-k", "2", f"{config.run_seconds:g}", "python", "-I", f"/sandbox/{script}"]


def tmpfs_mounts(config: SandboxConfig) -> dict[str, str]:
    return {"/tmp": f"rw,noexec,nosuid,nodev,size={config.limits.tmp}"}


def create_body(
    config: SandboxConfig, runtime: str, script_dir: Path, mounts: list[StagedMount]
) -> dict:
    lim = config.limits
    memory = docker_bytes(lim.memory)
    binds = [f"{script_dir}:/sandbox:ro"] + [f"{m.host_path}:{m.dst}:ro" for m in mounts]
    return {
        "Image": config.run_image,
        "Cmd": sandbox_command(config),
        "User": config.user,
        "WorkingDir": "/tmp",
        "Env": list(SANDBOX_ENV),
        "Labels": {SANDBOX_LABEL: "1"},
        "NetworkDisabled": True,
        "AttachStdin": False,
        "OpenStdin": False,
        "Tty": False,
        "HostConfig": {
            "NetworkMode": "none",
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true", f"seccomp={seccomp_profile()}"],
            "ReadonlyRootfs": True,
            "Tmpfs": tmpfs_mounts(config),
            "Memory": memory,
            "MemorySwap": memory,
            "NanoCpus": int(lim.cpus * 1e9),
            "PidsLimit": lim.pids,
            "IpcMode": "private",
            "Binds": binds,
            "Runtime": runtime,
            # The executor reads the output live and cuts it at the limit; this only
            # stops a run from filling the host's disk with logs.
            "LogConfig": {
                "Type": "json-file",
                "Config": {"max-size": str(log_max_bytes(lim.output)), "max-file": "1"},
            },
        },
    }
