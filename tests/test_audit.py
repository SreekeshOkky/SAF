"""The audit log: it stays under its limit, also with several writers."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from saf.audit import AuditLog
from saf.config.models import AuditConfig


def records(folder):
    def age(path):
        return int(path.suffix[1:]) if path.suffix[1:].isdigit() else 0

    files = sorted(folder.glob("gateway.jsonl*"), key=age, reverse=True)
    return [json.loads(line) for f in files for line in f.read_text().splitlines()]


def test_full_files_are_renamed_and_the_oldest_deleted(tmp_path):
    log = AuditLog(AuditConfig(path=str(tmp_path), max_bytes=10_000, keep=2), "gateway")
    for n in range(500):
        log.write("x", n=n)
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["gateway.jsonl", "gateway.jsonl.1", "gateway.jsonl.2"]
    assert all(p.stat().st_size <= 10_000 for p in tmp_path.iterdir())
    kept = [r["n"] for r in records(tmp_path)]
    assert kept == list(range(kept[0], 500)) and kept[0] > 0


def test_a_record_larger_than_the_limit_is_kept_whole(tmp_path):
    log = AuditLog(AuditConfig(path=str(tmp_path), max_bytes=10_000), "gateway")
    log.write("big", text="x" * 20_000)
    log.write("small")
    assert [r["event"] for r in records(tmp_path)] == ["big", "small"]


def test_several_processes_lose_nothing(tmp_path):
    code = (
        "import sys; from saf.audit import AuditLog; from saf.config.models import AuditConfig;"
        "log = AuditLog(AuditConfig(path=sys.argv[1], max_bytes=10_000, keep=1000), 'gateway');"
        "[log.write('x', who=sys.argv[2], n=n) for n in range(400)]"
    )
    writers = [
        subprocess.Popen([sys.executable, "-c", code, str(tmp_path), str(w)]) for w in range(4)
    ]
    assert all(w.wait(60) == 0 for w in writers)
    for w in range(4):
        assert [r["n"] for r in records(tmp_path) if r["who"] == str(w)] == list(range(400))


def test_limits_are_checked():
    assert AuditConfig(max_bytes="1MiB").max_bytes == 1024**2
    with pytest.raises(ValueError, match="at least"):
        AuditConfig(max_bytes=100)
