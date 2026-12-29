"""The folder that files from sandboxes are kept in: ``<dir>/<session>/<run>/<name>``.

The executor writes it. The gateway only reads it, to serve files to clients. The gateway
holds your keys and a compromised executor could put links here, so reading never follows one.
"""

from __future__ import annotations

import os
import re
import stat
import time
import uuid
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

from fastapi.responses import JSONResponse, Response, StreamingResponse

from .config.models import SAFConfig
from .sandbox.files import MAX_DEPTH, safe_name

_SESSION = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
MAX_LISTED = 1000
BLOCK = 4096


def _on_disk(size: int) -> int:
    """What a file (or a folder, with 0) takes up, so that empty ones are not free."""
    return max(1, -(-size // BLOCK)) * BLOCK


class OutputStore:
    def __init__(self, root: Path, max_total: int):
        self.root = root
        self.max_total = max_total

    @classmethod
    def of(cls, config: SAFConfig) -> OutputStore | None:
        files = config.sandbox.files if config.needs_executor and config.sandbox else None
        return cls(config.resolve_path(files.dir), files.max_total) if files else None

    # ---- the executor's side ----------------------------------------------

    def save(
        self, session: str | None, files: list[tuple[str, bytes]]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Write one run's files. Returns those saved, and a note for each that was not."""
        if not files:
            return [], []
        session = session or "no-session"
        if not _SESSION.fullmatch(session):
            raise ValueError("bad session id")
        room = self.max_total - self._used()
        # Sorts by time, and is new even when a job runs twice.
        run = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        folder = self.root / session / run
        saved, notes = [], []
        made = {self.root}
        for name, content in files:
            parents = set((folder / name).parents) - made - set(self.root.parents)
            needed = _on_disk(len(content)) + len(parents) * BLOCK
            if needed > room:
                notes.append(f"{name}: the output folder is full; ask the user to clear it")
                continue
            path = folder / name
            made |= parents
            room -= len(parents) * BLOCK
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                # "x" refuses names that differ only in case, on filesystems that ignore it.
                with open(path, "xb") as f:
                    f.write(content)
            except FileExistsError:
                notes.append(f"{name}: another file has the same name")
            except OSError as e:
                with suppress(OSError):
                    path.unlink()
                notes.append(f"{name}: could not be saved ({e.strerror})")
            else:
                room -= _on_disk(len(content))
                saved.append({"path": f"{run}/{name}", "bytes": len(content)})
        return saved, notes

    def _used(self) -> int:
        total = 0
        for folder, folders, names in os.walk(self.root):
            total += len(folders) * BLOCK
            for name in names:
                try:
                    total += _on_disk(os.lstat(os.path.join(folder, name)).st_size)
                except OSError:
                    pass
        return total

    # ---- reading, without following links ----------------------------------

    def list(self, session: str) -> list[dict[str, Any]]:
        """A session's files, newest run first, as ``{"path": "<run>/<name>", "bytes": n}``."""
        found: list[dict[str, Any]] = []
        if _SESSION.fullmatch(session):
            try:
                fd = os.open(self.root / session, _DIR)
            except OSError:
                return found
            try:
                self._walk(fd, "", found, 0)
            finally:
                os.close(fd)
        return found

    def _walk(self, fd: int, prefix: str, found: list[dict[str, Any]], depth: int) -> None:
        with os.scandir(fd) as it:
            entries = sorted(it, key=lambda e: e.name, reverse=depth == 0)
        for entry in entries:
            if len(found) >= MAX_LISTED:
                return
            if not safe_name(entry.name):  # SAF saves no such name
                continue
            try:
                if entry.is_dir(follow_symlinks=False) and depth <= MAX_DEPTH:
                    child = os.open(entry.name, _DIR, dir_fd=fd)
                    try:
                        self._walk(child, f"{prefix}{entry.name}/", found, depth + 1)
                    finally:
                        os.close(child)
                elif entry.is_file(follow_symlinks=False):
                    size = entry.stat(follow_symlinks=False).st_size
                    found.append({"path": prefix + entry.name, "bytes": size})
            except OSError:
                continue  # removed meanwhile

    def open(self, session: str, path: str) -> BinaryIO | None:
        """Open a file named as in ``list``; ``None`` if there is no such regular file."""
        run, _, name = path.partition("/")
        if not (_SESSION.fullmatch(session) and safe_name(run) and safe_name(name)):
            return None
        *folders, last = path.split("/")
        try:
            fd = os.open(self.root / session, _DIR)
            try:
                for part in folders:
                    child = os.open(part, _DIR, dir_fd=fd)
                    os.close(fd)
                    fd = child
                file = os.open(last, _FILE, dir_fd=fd)
            finally:
                os.close(fd)
        except OSError:
            return None
        if not stat.S_ISREG(os.fstat(file).st_mode):
            os.close(file)
            return None
        return os.fdopen(file, "rb")

    # ---- for the client API ------------------------------------------------

    def new_since(self, session: str, before: list[dict[str, Any]]) -> list[dict[str, Any]]:
        old = {f["path"] for f in before}
        return [f for f in self.list(session) if f["path"] not in old]

    def download(self, session: str, path: str) -> Response:
        file = self.open(session, path)
        if file is None:
            return JSONResponse({"error": "no such file"}, 404)

        def chunks() -> Iterator[bytes]:
            with file:
                while chunk := file.read(1 << 16):
                    yield chunk

        # Code in a sandbox wrote this, so a browser must save it, never show or run it.
        name = quote(path.rsplit("/", 1)[-1], safe="")
        return StreamingResponse(
            chunks(),
            media_type="application/octet-stream",
            headers={
                "content-disposition": f"attachment; filename*=UTF-8''{name}",
                "x-content-type-options": "nosniff",
            },
        )
