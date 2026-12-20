"""Append-only audit log shared by the gateway and the executor."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .config.models import AuditConfig


class AuditLog:
    def __init__(self, config: AuditConfig, component: str, base: Path | None = None):
        self.sink = config.sink
        self.component = component
        self._lock = threading.Lock()
        self._path: Path | None = None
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
                with self._path.open("a") as f:
                    f.write(line + "\n")
            else:
                print(line, file=sys.stderr, flush=True)
