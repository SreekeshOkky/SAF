"""Copy a job's files out of the executor's reach before Docker mounts them.

Docker follows symbolic links in a bind source on the host. If the proxy
passed the executor's paths through, a compromised executor could put a link
such as ``jobs/x -> /`` in the jobs folder and mount the host's root into a
sandbox, or swap a checked folder for a link before Docker reads it.

So the proxy copies each job folder into a staging folder that only it can
write, walking with ``O_NOFOLLOW`` file descriptors from the jobs root, and
binds the copy. Links inside the copy are dropped, as are files that are not
regular files.
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path, PurePosixPath

from .policy import Denied, is_sandbox_name

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0)


class Stager:
    def __init__(self, jobs_root: str | Path, stage_root: str | Path, max_bytes: int = 1 << 30):
        self.jobs_root = Path(jobs_root)
        self.stage_root = Path(stage_root)
        self.max_bytes = max_bytes

    def reset(self) -> None:
        """Remove copies left by an earlier run of the proxy."""
        self.stage_root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.stage_root, 0o711)
        for child in self.stage_root.iterdir():
            shutil.rmtree(child, ignore_errors=True)

    def owns(self, src: str) -> bool:
        p = PurePosixPath(src)
        return PurePosixPath(self.jobs_root) in p.parents

    def stage(self, name: str, index: int, src: str) -> str:
        """Copy ``src`` (inside the jobs root) to the staging folder; return the copy's path."""
        if not is_sandbox_name(name):
            raise Denied(f"not a sandbox name: {name!r}")
        rel = PurePosixPath(src).relative_to(PurePosixPath(self.jobs_root))
        target = self.stage_root / name / str(index)
        target.parent.mkdir(mode=0o711, parents=True, exist_ok=True)
        budget = [self.max_bytes]
        fd = os.open(self.jobs_root, _DIR_FLAGS)
        try:
            for part in rel.parts[:-1]:
                nxt = _open_under(fd, part, _DIR_FLAGS)
                os.close(fd)
                fd = nxt
            last = rel.parts[-1]
            st = os.stat(last, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                child = _open_under(fd, last, _DIR_FLAGS)
                try:
                    _copy_dir(child, target, budget)
                finally:
                    os.close(child)
            elif stat.S_ISREG(st.st_mode):
                target.mkdir(mode=0o755)
                _copy_file(fd, last, target / last, budget)
                target = target / last
            else:
                raise Denied(f"bind source {src} is not a folder or a regular file")
        except OSError as e:
            raise Denied(f"cannot stage bind source {src}: {e.strerror or e}") from e
        finally:
            os.close(fd)
        return str(target)

    def exists(self, name: str) -> bool:
        return is_sandbox_name(name) and (self.stage_root / name).exists()

    def remove(self, name: str) -> None:
        """Remove a sandbox's staged copies. ``name`` must be a sandbox name."""
        if not is_sandbox_name(name):
            raise ValueError(f"not a sandbox name: {name!r}")
        shutil.rmtree(self.stage_root / name, ignore_errors=True)


def _open_under(fd: int, part: str, flags: int) -> int:
    """Open ``part`` in the folder ``fd`` without following links."""
    if part in ("", ".", ".."):
        raise Denied(f"bad path component {part!r}")
    return os.open(part, flags, dir_fd=fd)


def _copy_file(dir_fd: int, name: str, dest: Path, budget: list[int]) -> None:
    src = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(src).st_mode):
            return
        with open(dest, "wb") as out:
            while chunk := os.read(src, 1 << 20):
                budget[0] -= len(chunk)
                if budget[0] < 0:
                    raise Denied("the job's files are too large to stage")
                out.write(chunk)
        os.chmod(dest, 0o444)
    finally:
        os.close(src)


def _copy_dir(fd: int, dest: Path, budget: list[int]) -> None:
    dest.mkdir(mode=0o755)
    with os.scandir(fd) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                child = os.open(entry.name, _DIR_FLAGS, dir_fd=fd)
                try:
                    _copy_dir(child, dest / entry.name, budget)
                finally:
                    os.close(child)
            elif entry.is_file(follow_symlinks=False):
                _copy_file(fd, entry.name, dest / entry.name, budget)
            # Links, sockets, devices and pipes are not copied.
    os.chmod(dest, 0o755)
