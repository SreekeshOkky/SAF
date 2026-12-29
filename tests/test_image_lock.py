"""The SAF image is built from the versions in uv.lock."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from saf.config import parse_config
from saf.deploy import compose, runner

ROOT = Path(__file__).resolve().parents[1]


def _pins(name: str) -> dict[str, str]:
    text = (compose.IMAGE_LISTS / name).read_text()
    return dict(re.findall(r"(?m)^([a-z0-9-]+)==([^\s;]+)", text))


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_lists_match_the_lock():
    script = [sys.executable, str(ROOT / "scripts/image_lock.py"), "--check"]
    out = subprocess.run(script, capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr


def test_lists_hold_the_locked_versions_with_hashes():
    lock = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    locked = {(p["name"], p["version"]) for p in lock if "version" in p}
    image = _pins("requirements.txt")
    assert {"pydantic-ai-slim", "groq", "asyncpg", "neo4j", "opentelemetry-sdk"} <= set(image)
    assert not {"pytest", "ruff", "hatchling", "saf-agent"} & set(image)
    assert set(image.items()) | set(_pins("build-requirements.txt").items()) <= locked
    for name in ("requirements.txt", "build-requirements.txt"):
        text = (compose.IMAGE_LISTS / name).read_text()
        for entry in re.split(r"(?m)^(?=[a-z0-9])", text)[1:]:
            assert "--hash=sha256:" in entry, entry


@pytest.mark.parametrize("name", ["DOCKERFILE_FROM_SOURCE", "DOCKERFILE_FROM_PYPI"])
def test_every_install_is_pinned(name):
    installs = [x for x in getattr(compose, name).splitlines() if "pip install" in x]
    assert installs
    for line in installs:
        assert "--require-hashes" in line or "--no-deps" in line


def test_an_installed_saf_builds_from_the_same_list(tmp_path, monkeypatch):
    monkeypatch.setattr(compose, "source_root", lambda: None)
    data = {
        "profile": "compose",
        "agent": {"model": "anthropic:x"},
        "gateway": {"upstreams": {"anthropic": {"requires_key": False}}},
    }
    config = parse_config(data, base_dir=tmp_path, check_credentials=False).config
    services = compose.render(config, data).compose["services"]
    build = next(s["build"] for s in services.values() if "build" in s)
    context = Path(build["context"])
    # Nothing else, above all not the secrets beside it, is sent to the build.
    assert [p.name for p in context.iterdir()] == ["requirements.txt"]
    list_ = (compose.IMAGE_LISTS / "requirements.txt").read_text()
    assert (context / "requirements.txt").read_text() == list_


@pytest.mark.parametrize("registry", [True, False])
def test_up_gets_the_newest_base_image_but_works_without_a_registry(
    tmp_path, monkeypatch, capsys, registry
):
    log = tmp_path / "log"
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    pull = "true" if registry else "{ echo 'toomanyrequests: slow down' >&2; exit 1; }"
    docker.write_text(f'#!/bin/sh\necho "$@" >> {log}\n[ "$1" != pull ] || {pull}\n')
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{docker.parent}:/usr/bin:/bin")
    data = {"profile": "compose", "agent": {"model": "anthropic:x"}}
    data["gateway"] = {"upstreams": {"anthropic": {"requires_key": False}}}
    config = parse_config(data, base_dir=tmp_path, check_credentials=False).config
    runner.up(compose.render(config, data), config)
    calls = [x for x in log.read_text().splitlines() if "version" not in x]
    assert calls[0] == "pull --quiet python:3.12-slim"
    assert " build " in calls[1] and " up " in calls[2]
    assert ("toomanyrequests" in capsys.readouterr().err) != registry
