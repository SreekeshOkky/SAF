"""Append-only audit log shared by the gateway and the executor."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from .config.models import AuditConfig


class AuditLog:
    def __init__(self, config: AuditConfig, component: str, base: Path | None = None):
        self.sink = config.sink
        self.component = component
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._max_bytes, self._keep = config.max_bytes, config.keep
        self.on_write: Callable[[str, dict[str, Any]], None] | None = None
        """Also called with each record, whatever the sink (see ``saf.tracing``)."""
        if self.sink == "jsonl":
            root = Path(config.path).expanduser()
            if not root.is_absolute() and base is not None:
                root = base / root
            root.mkdir(parents=True, exist_ok=True)
            self._path = root / f"{component}.jsonl"

    @property
    def path(self) -> Path | None:
        return self._path

    def write(self, event: str, **fields: Any) -> None:
        if self.on_write is not None:
            self.on_write(event, fields)
        if self.sink == "none":
            return
        record = {
            "ts": round(time.time(), 3),
            "component": self.component,
            "event": event,
            **fields,
        }
        line = json.dumps(record, default=str, separators=(",", ":"))
        with self._lock:
            if self._path is not None:
                with self._open(self._path, len(line) + 1) as f:
                    f.write(line + "\n")
            else:
                print(line, file=sys.stderr, flush=True)

    def _open(self, path: Path, more: int) -> TextIO:
        """The log, locked, with room for ``more`` bytes: a full one becomes ``<name>.1``.

        Several gateways of a cluster may share the file, so the lock is on the file and
        not only in this process. The writer that renames a file holds its lock, and one
        that waited for it finds the name gone and opens the new file.
        """
        while True:
            f = path.open("a")
            try:
                fcntl.flock(f, fcntl.LOCK_EX)
                here = os.fstat(f.fileno())
                try:
                    there = path.stat()
                except FileNotFoundError:
                    there = None
                if there is not None and os.path.samestat(here, there):
                    if not here.st_size or here.st_size + more <= self._max_bytes:
                        return f
                    self._rotate(path)
            except BaseException:
                f.close()
                raise
            f.close()

    def _rotate(self, path: Path) -> None:
        def old(n: int) -> Path:
            return path.with_name(f"{path.name}.{n}")

        for n in range(self._keep, 0, -1):  # replaces the oldest
            source = old(n - 1) if n > 1 else path
            if source.exists():
                source.replace(old(n))
