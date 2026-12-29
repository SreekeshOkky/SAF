"""What the executor may ask Docker to do.

The proxy forwards a request only if it is one of the calls a sandbox run
needs, and a container create only if it asks for exactly the hardened
sandbox SAF defines: the configured image and user, no network, no added
capabilities, the SAF seccomp profile, the expected runtime, read-only binds
from the jobs folder (which the proxy copies before Docker sees them, see
``stage``), and limits no looser than the config's.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from ..config.models import SandboxConfig
from ..sandbox.engine import split_image
from ..sandbox.spec import (
    SANDBOX_ENV,
    SANDBOX_LABEL,
    SANDBOX_NAME_PREFIX,
    docker_bytes,
    log_max_bytes,
    sandbox_command,
    seccomp_profile,
    tmpfs_mounts,
)

_SANDBOX_NAME = re.compile(re.escape(SANDBOX_NAME_PREFIX) + r"[a-z0-9]{1,32}")
_VERSION_PREFIX = re.compile(r"^/v\d+\.\d+(?=/)")
_CONTAINER_ACTION = re.compile(
    r"^/containers/([A-Za-z0-9_.-]+)(?:/(start|wait|kill|attach|json))?$"
)


def is_sandbox_name(name: str) -> bool:
    return bool(_SANDBOX_NAME.fullmatch(name or ""))


# The only keys a create may have, spelled exactly like this. Any other key is refused
# whatever its value. Docker matches JSON keys without regard to case and the last one
# wins, so an "empty" ``"user": ""`` after ``"User"`` would undo it. And some keys change
# Docker's defaults when empty: ``"MaskedPaths": []`` means no masked paths.
_HOST_CONFIG_KEYS = {
    "NetworkMode",
    "CapDrop",
    "CapAdd",
    "SecurityOpt",
    "ReadonlyRootfs",
    "Tmpfs",
    "Memory",
    "MemorySwap",
    "NanoCpus",
    "PidsLimit",
    "IpcMode",
    "Binds",
    "Runtime",
    "LogConfig",
    "AutoRemove",
    "Init",
}
_TOP_KEYS = {
    "Image",
    "Cmd",
    "User",
    "WorkingDir",
    "Env",
    "Labels",
    "NetworkDisabled",
    "AttachStdin",
    "AttachStdout",
    "AttachStderr",
    "OpenStdin",
    "StdinOnce",
    "Tty",
    "HostConfig",
    "StopTimeout",
    "Entrypoint",
    "Volumes",
    "ExposedPorts",
    "NetworkingConfig",
}


class Denied(Exception):
    pass


@dataclass
class Policy:
    sandbox: SandboxConfig
    runtimes: set[str]
    """Runtimes a sandbox may use: runsc, plus runc only where the config allows it."""
    jobs_root: str
    """Folder the executor stages jobs in. Binds from here are copied by the proxy first."""
    mount_sources: list[str] = field(default_factory=list)
    """Unscrubbed ``sandbox.mounts`` sources, which may be bound as they are."""
    created: set[str] = field(default_factory=set)
    """Container ids and names created through this proxy; only these may be touched."""
    names: dict[str, str] = field(default_factory=dict)
    """Container id -> sandbox name, to find a deleted container's staged files."""

    # ---- request routing -------------------------------------------------

    def check(self, method: str, path: str, params: dict[str, str]) -> str:
        """Return the kind of call, or raise ``Denied``. ``path`` excludes the query."""
        path = _VERSION_PREFIX.sub("", path)
        if method in ("GET", "HEAD") and path in ("/_ping", "/version", "/info"):
            return "meta"
        image = self.sandbox.run_image
        if method == "GET" and path.startswith("/images/") and path.endswith("/json"):
            if path[len("/images/") : -len("/json")] != image:
                raise Denied("only the sandbox image may be inspected")
            return "image"
        if method == "POST" and path == "/images/create":
            if self.sandbox.packages:
                raise Denied("the image with sandbox.packages is built by `saf up`, never pulled")
            name, tag = split_image(image)
            wanted = {"fromImage": name, "tag": tag} if tag else {"fromImage": image}
            if params != wanted:
                raise Denied("only the sandbox image may be pulled")
            return "pull"
        if method == "POST" and path == "/containers/create":
            if not is_sandbox_name(params.get("name", "")):
                raise Denied(
                    f"sandbox names must be {SANDBOX_NAME_PREFIX} and 1-32 letters or digits"
                )
            if set(params) - {"name"}:
                raise Denied("container create options are not allowed")
            if params["name"] in self.created:
                raise Denied("a sandbox with this name already exists")
            return "create"
        match = _CONTAINER_ACTION.match(path)
        if match:
            cid, action = match.groups()
            if not self._owned(cid):
                raise Denied("only containers created through this proxy may be used")
            if method == "POST" and action in ("start", "wait", "kill"):
                if action == "kill" and set(params) - {"signal"}:
                    raise Denied("kill options are not allowed")
                return action
            if method == "POST" and action == "attach":
                # Output only: never the sandbox's stdin.
                if params != {"stream": "1", "stdout": "1", "stderr": "1"}:
                    raise Denied("attach may only stream stdout and stderr")
                return "attach"
            if method == "GET" and action == "json":
                return "inspect"
            if method == "DELETE" and action is None:
                return "delete"
        raise Denied(f"{method} {path} is not allowed")

    def _owned(self, cid: str) -> bool:
        return cid in self.created or any(
            len(cid) >= 12 and known.startswith(cid) for known in self.created
        )

    def remember(self, cid: str, name: str) -> None:
        self.created.update({cid, name})
        self.names[cid] = name

    def names_for(self, ref: str) -> list[str]:
        """Sandbox names behind a container id, id prefix or name."""
        if ref.startswith(SANDBOX_NAME_PREFIX):
            return [ref]
        return [n for cid, n in self.names.items() if len(ref) >= 12 and cid.startswith(ref)]

    def forget(self, ref: str) -> None:
        gone = set(self.names_for(ref)) | {ref}
        gone |= {cid for cid, n in self.names.items() if n in gone}
        self.created = {c for c in self.created if c not in gone and not c.startswith(ref)}
        self.names = {c: n for c, n in self.names.items() if c not in gone}

    # ---- container create body -------------------------------------------

    def check_create(self, body: Any) -> None:
        if not isinstance(body, dict):
            raise Denied("create body must be a JSON object")
        c, lim = self.sandbox, self.sandbox.limits
        _only_keys(body, _TOP_KEYS, "create")
        _expect(body.get("Image") == c.run_image, "only the sandbox image may run")
        _expect(body.get("Cmd") == sandbox_command(c), "only the sandbox command may run")
        _expect(not body.get("Entrypoint"), "entrypoint overrides are not allowed")
        _expect(body.get("User") == c.user and _non_root(c.user), "the sandbox user is required")
        _expect(body.get("NetworkDisabled") is True, "the network must be disabled")
        _expect(not body.get("Tty") and not body.get("OpenStdin"), "no TTY or stdin")
        _expect(sorted(body.get("Env") or []) == sorted(SANDBOX_ENV), "environment not allowed")
        _expect((body.get("Labels") or {}) == {SANDBOX_LABEL: "1"}, "labels not allowed")
        for key in ("Volumes", "ExposedPorts", "NetworkingConfig"):
            _expect(not body.get(key), f"{key} is not allowed")

        hc = body.get("HostConfig")
        _expect(isinstance(hc, dict), "HostConfig is required")
        _only_keys(hc, _HOST_CONFIG_KEYS, "HostConfig")
        _expect(hc.get("NetworkMode") == "none", "NetworkMode must be none")
        _expect(hc.get("CapDrop") == ["ALL"], "all capabilities must be dropped")
        _expect(not hc.get("CapAdd"), "capabilities may not be added")
        _expect(hc.get("ReadonlyRootfs") is True, "the root filesystem must be read-only")
        _expect(hc.get("IpcMode") == "private", "IPC must be private")
        _expect(
            hc.get("Runtime") in self.runtimes, f"runtime must be one of {sorted(self.runtimes)}"
        )
        _expect(not hc.get("AutoRemove"), "AutoRemove is not allowed")

        security = hc.get("SecurityOpt") or []
        _expect(
            sorted(security) == sorted(["no-new-privileges:true", f"seccomp={seccomp_profile()}"]),
            "SecurityOpt must be exactly no-new-privileges and the SAF seccomp profile",
        )

        # Exactly these options: Docker lets a later one win, so ``noexec,exec`` is ``exec``.
        _expect(
            hc.get("Tmpfs") == tmpfs_mounts(c),
            "the only tmpfs must be /tmp with SAF's options and size",
        )

        memory = docker_bytes(lim.memory)
        _expect(0 < (hc.get("Memory") or 0) <= memory, "memory limit missing or too high")
        _expect(hc.get("MemorySwap") == hc.get("Memory"), "swap must be disabled")
        _expect(0 < (hc.get("PidsLimit") or 0) <= lim.pids, "pids limit missing or too high")
        _expect(
            0 < (hc.get("NanoCpus") or 0) <= int(lim.cpus * 1e9), "CPU limit missing or too high"
        )

        log = hc.get("LogConfig") or {}
        _expect(isinstance(log, dict), "LogConfig must be an object")
        _only_keys(log, {"Type", "Config"}, "LogConfig")
        _expect(log.get("Type") == "json-file", "log driver must be json-file")
        log_opts = log.get("Config") or {}
        _expect(
            isinstance(log_opts, dict)
            and set(log_opts) == {"max-file", "max-size"}
            and log_opts["max-file"] == "1"
            and _size(log_opts["max-size"]) <= log_max_bytes(lim.output),
            "log size must be capped at the sandbox's limit",
        )

        for bind in hc.get("Binds") or []:
            self._check_bind(bind)

    def _check_bind(self, bind: str) -> None:
        parts = bind.split(":")
        _expect(len(parts) == 3 and parts[2] == "ro", f"bind {bind!r} must be src:dst:ro")
        src, dst = PurePosixPath(parts[0]), parts[1]
        _expect(src.is_absolute() and ".." not in src.parts, f"bind source {src} must be absolute")
        _expect(
            PurePosixPath(self.jobs_root) in src.parents
            or str(src) in {str(PurePosixPath(m)) for m in self.mount_sources},
            f"bind source {src} is outside the allowed folders",
        )
        # Only the script's folder and the configured mounts. A mount over a system folder
        # is refused however it is spelled (``/etc/``, ``//etc``).
        _expect(
            dst in {"/sandbox", *(m.dst for m in self.sandbox.mounts)}
            and "/" + posixpath.normpath(dst).lstrip("/")
            not in ("/", "/proc", "/sys", "/dev", "/tmp", "/etc"),
            f"bind destination {dst} is not allowed",
        )


def _only_keys(value: dict[str, Any], allowed: set[str], where: str) -> None:
    extra = sorted(set(value) - allowed)
    if extra:
        raise Denied(f"{where} fields not allowed: {extra}")


def _size(value: Any) -> int:
    try:
        return docker_bytes(str(value))
    except ValueError:
        return 1 << 62  # unreadable: treat as too large


def _non_root(user: str) -> bool:
    uid = user.split(":", 1)[0]
    return uid not in ("", "0", "root")


def _expect(ok: bool, message: str) -> None:
    if not ok:
        raise Denied(message)
