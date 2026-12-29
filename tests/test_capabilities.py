"""Capabilities named in ``agent.capabilities``: which ones load, and what validate says."""

from __future__ import annotations

import pytest

from saf.agent import capabilities
from saf.agent.builder import build_agent
from saf.config import ConfigError, parse_config


def cfg(*caps, **extra):
    data = {"agent": {"model": "anthropic:x", "capabilities": list(caps)}, **extra}
    return parse_config(data, check_credentials=False)


@pytest.mark.parametrize(
    "cap", ["Planning", "FileSystem", {"FileSystem": {}}, "SlidingWindowCompaction", "Thinking"]
)
def test_harness_and_builtin_capabilities_load(tmp_path, cap):
    build_agent(cfg(cap).config, tmp_path / "gateway.sock")


@pytest.mark.parametrize("name", ["Nonsense", "DEFAULT_CONTEXT_WINDOW", "planning"])
@pytest.mark.parametrize("profile", ["local", "compose"])
def test_validate_refuses_unknown_names(name, profile):
    with pytest.raises(ConfigError, match=f"unknown capability '{name}'"):
        cfg(name, profile=profile)


def test_a_missing_package_is_an_error_here_and_a_warning_for_a_stack(monkeypatch):
    monkeypatch.setattr(capabilities, "_harness_targets", dict)
    with pytest.raises(ConfigError, match="uv sync --extra harness"):
        cfg("Planning")
    # The stack's image has the harness, whatever this machine has.
    assert any("not checked" in w for w in cfg("Planning", profile="compose").warnings)


def test_a_provider_whose_extra_is_missing_is_reported(monkeypatch):
    from saf.config import loader

    monkeypatch.setattr(loader.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(ConfigError, match="uv sync --extra groq"):
        parse_config({"agent": {"model": "groq:x"}}, check_credentials=False)


def test_local_workspace_is_called_out_only_where_it_reaches_the_host():
    assert any("outside the sandbox" in w for w in cfg("LocalWorkspace", "Shell").warnings)
    stack = cfg("LocalWorkspace", "Shell", profile="compose")
    assert not any("outside the sandbox" in w for w in stack.warnings)


@pytest.mark.parametrize(
    "cap",
    [
        {"LocalWorkspace": "."},
        {"Shell": {"working_dir": "."}},
        {"FileSystem": {"working_dir": "."}},
        {"name": "Shell", "arguments": {"working_dir": "."}},
        {"PrefixTools": {"prefix": "a", "capability": {"LocalWorkspace": "."}}},
        {"PrefixTools": {"prefix": "a", "capability": {"Shell": {"working_dir": "."}}}},
    ],
)
def test_every_way_to_reach_the_host_is_called_out(tmp_path, cap):
    report = cfg(cap, "WebFetch")
    build_agent(report.config, tmp_path / "gateway.sock")  # these are configs that work
    assert any("outside the sandbox" in w for w in report.warnings)
    assert any("trifecta" in w for w in report.warnings)  # with something that reads the web
    assert not any("outside the sandbox" in w for w in cfg(cap, profile="compose").warnings)


@pytest.mark.parametrize("cap", ["Shell", {"DockerContainer": {"working_dir": "/workspace"}}])
def test_a_workspace_elsewhere_is_not_called_out(cap):
    assert not any("outside the sandbox" in w for w in cfg(cap).warnings)


@pytest.mark.parametrize("name", ["Coder", "FileSystem", "Freehand", "Shell"])
def test_a_working_dir_is_the_host_whatever_harness_is_installed(name):
    # Asked directly: Freehand came with pydantic-ai-harness 1.1, so validate refuses it before.
    assert capabilities.on_host({"capabilities": [{name: {"working_dir": "."}}]}) == [name]
    assert capabilities.on_host({"capabilities": [name]}) == []


def test_the_long_form_of_a_capability_loads(tmp_path):
    cap = {"name": "Thinking", "arguments": {"effort": "low"}}
    build_agent(cfg(cap).config, tmp_path / "gateway.sock")
    with pytest.raises(ConfigError, match="unknown capability 'Nonsense'"):
        cfg({"name": "Nonsense", "arguments": None})


def test_a_wrapped_capability_is_checked():
    with pytest.raises(ConfigError, match="unknown capability 'Nonsense'"):
        cfg({"PrefixTools": {"prefix": "a", "capability": "Nonsense"}})
    with pytest.raises(ConfigError, match="agent.capabilities"):
        cfg({"PrefixTools": {"prefix": "a", "capability": 3}})


def test_service_capabilities_count_for_the_trifecta():
    assert any("trifecta" in w and "Slack" in w for w in cfg("Slack").warnings)
