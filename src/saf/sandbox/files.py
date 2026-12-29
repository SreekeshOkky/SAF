"""Getting files out of a sandbox (``sandbox.files``).

``in_sandbox.py`` runs the code, then writes the files to stdout after a marker. The backends
split stdout at the marker with ``Capture``, and ``FileChannel.read`` turns the rest into
files. All of it comes from the sandbox, so nothing here trusts a name, a size or the marker:
forging them gets the code no more than writing files does.
"""

from __future__ import annotations

import base64
import json
import re
import uuid
from importlib import resources
from pathlib import Path

from ..config.models import SandboxConfig

OUTPUT_FOLDER = "/tmp/output"
RUNNER = "saf_run.py"
MAX_DEPTH = 8
MAX_NAME = 200  # bytes per folder or file name; most filesystems stop at 255
MAX_NOTES = 20


class Capture:
    """Keeps the first ``limit`` bytes of a stream and, with a ``marker``, the first
    ``extra_limit`` bytes of what follows the marker, however the bytes arrive."""

    def __init__(self, limit: int, marker: bytes = b"", extra_limit: int = 0):
        self.limit, self.marker, self.extra_limit = limit, marker, extra_limit
        self.kept, self.extra = bytearray(), bytearray()
        self.cut = self.found = False
        self._tail = b""  # could be the start of the marker

    def feed(self, data: bytes) -> None:
        if self.found:
            self._add_extra(data)
            return
        if not self.marker:
            self._add(data)
            return
        data = self._tail + data
        at = data.find(self.marker)
        if at >= 0:
            self.found, self._tail = True, b""
            self._add(data[:at])
            self._add_extra(data[at + len(self.marker) :])
            return
        split = max(0, len(data) - len(self.marker) + 1)
        self._add(data[:split])
        self._tail = data[split:]

    def _add(self, data: bytes) -> None:
        room = max(0, self.limit - len(self.kept))
        self.kept.extend(data[:room])
        self.cut = self.cut or len(data) > room

    def _add_extra(self, data: bytes) -> None:
        self.extra.extend(data[: max(0, self.extra_limit - len(self.extra))])

    def text(self) -> str:
        """The stream so far; call it once the stream has ended."""
        self._add(self._tail)
        self._tail = b""
        return self.kept.decode("utf-8", "replace")


class FileChannel:
    """How one run's files travel: the marker, and the limits the executor enforces."""

    def __init__(self, config: SandboxConfig):
        assert config.files is not None
        self.max_files = config.files.max_files
        self.max_bytes = config.files.max_bytes
        self.timeout = config.limits.timeout
        self.marker = f"\0saf-files-{uuid.uuid4().hex}\n"

    def write_to(self, script_dir: Path) -> None:
        source = resources.files(__package__).joinpath("in_sandbox.py").read_text()
        (script_dir / RUNNER).write_text(source)
        job = {
            "marker": self.marker,
            "folder": OUTPUT_FOLDER,
            "timeout": self.timeout,
            "max_files": self.max_files,
            "max_bytes": self.max_bytes,
        }
        (script_dir / "saf_job.json").write_text(json.dumps(job))

    def capture(self, limit: int) -> Capture:
        # base64 adds a third; names and the last line are short.
        room = self.max_bytes * 4 // 3 + self.max_files * 10240 + 65536
        return Capture(limit, self.marker.encode(), room)

    def read(self, extra: bytes | bytearray) -> tuple[list[tuple[str, bytes]], list[str]]:
        """The files as ``(name, content)``, and a note for each one that was left out.
        Pass the notes through ``cap_notes`` before the model sees them."""
        files: list[tuple[str, bytes]] = []
        notes: list[str] = []
        left, complete, end = self.max_bytes, False, -1
        # The runner sends one line per file and a last one. Code that forges far more
        # than that gets no more of our time.
        for _ in range(self.max_files + 100):
            if end >= len(extra):
                break
            start = end + 1
            end = extra.find(b"\n", start)
            end = len(extra) if end < 0 else end
            line = extra[start:end]  # one at a time: a copy of them all would double the memory
            try:
                item = json.loads(line)
                if item.get("end") is True:
                    complete = True
                    notes += [_printable(str(s)) for s in item["skipped"][:21]]
                    break
                name = item["name"]
                content = base64.b64decode(item["data"], validate=True)
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                continue  # a line that was cut off, or forged
            if not safe_name(name):
                notes.append(f"{_printable(str(name))}: this name is not allowed")
            elif len(files) >= self.max_files or len(content) > left:
                notes.append(f"{name}: over the limits for one run")
            else:
                files.append((name, content))
                left -= len(content)
        if not complete:
            notes.append("the run stopped before all its files were read; some may be missing")
        return files, notes


def safe_name(name: object) -> bool:
    """True for a relative path that stays in its folder and prints as it is."""
    if not isinstance(name, str) or not name.isprintable() or "\\" in name:
        return False
    parts = name.split("/")
    try:
        return len(parts) <= MAX_DEPTH and all(
            p not in ("", ".", "..") and len(p.encode()) <= MAX_NAME for p in parts
        )
    except UnicodeEncodeError:  # half of a surrogate pair
        return False


def cap_notes(notes: list[str]) -> list[str]:
    """At most ``MAX_NOTES`` short lines. The sandbox decides how many there are and what
    names are in them, and they go to the model, past ``limits.output``."""
    kept = [n if len(n) <= 300 else n[:297] + "..." for n in notes[:MAX_NOTES]]
    return kept + ([f"and {len(notes) - MAX_NOTES} more"] if len(notes) > MAX_NOTES else [])


def _printable(text: str) -> str:
    return re.sub(r"[^\x20-\x7e]", "?", text)[:300]
