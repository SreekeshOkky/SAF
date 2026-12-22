from pathlib import Path

import pytest

from saf.config import ConfigError, SecretRef, load_config, parse_config
from saf.config.models import parse_duration, parse_size

MINIMAL = {"agent": {"model": "anthropic:claude-sonnet-5-5"}}


def test_minimal_config_has_safe_defaults():
    config = parse_config(MINIMAL, check_credentials=False).config
    assert config.profile == "local"
    assert config.provider == "anthropic"
    assert config.sandbox is None
    assert config.tools.run_python is None
    assert config.credential_for("anthropic") == SecretRef(env="ANTHROPIC_API_KEY")


def test_sandbox_true_turns_on_run_python():
    config = parse_config({**MINIMAL, "sandbox": True}, check_credentials=False).config
    assert config.sandbox is not None
    assert config.sandbox.network == "none"
    assert config.sandbox.backend == "docker"
    assert config.tools.run_python is not None


def test_run_python_alone_adds_default_sandbox():
    config = parse_config(
        {**MINIMAL, "tools": {"run_python": True}}, check_credentials=False
    ).config
    assert config.sandbox is not None


def test_run_python_false_survives_a_sandbox_block(tmp_path):
    config = parse_config(
        {**MINIMAL, "sandbox": {"backend": "subprocess"}, "tools": {"run_python": False}},
        check_credentials=False,
    ).config
    assert not config.run_python_enabled
    assert not config.needs_executor


def test_disabled_run_python_needs_no_sandbox():
    config = parse_config(
        {**MINIMAL, "tools": {"run_python": {"enabled": False}}}, check_credentials=False
    ).config
    assert config.sandbox is None
    assert not config.needs_executor


def test_provider_aliases_in_maps_are_canonicalized():
    config = parse_config(
        {
            "agent": {"model": "google-gla:gemini-3-pro"},
            "credentials": {"google-gla": {"env": "MY_GEMINI_KEY"}},
            "gateway": {"upstreams": {"openai-chat": {"url": "http://llm.internal/v1"}}},
        },
        check_credentials=False,
    ).config
    assert config.credential_for("google") == SecretRef(env="MY_GEMINI_KEY")
    assert config.upstreams()["openai"].url == "http://llm.internal/v1"


def test_alias_and_canonical_name_together_are_rejected():
    with pytest.raises(ConfigError, match="twice"):
        parse_config(
            {**MINIMAL, "credentials": {"google": {"env": "A"}, "google-gla": {"env": "B"}}},
            check_credentials=False,
        )


def test_missing_mount_source_is_a_config_error(tmp_path):
    data = {**MINIMAL, "sandbox": {"mounts": [{"src": "./nope", "dst": "/data"}]}}
    with pytest.raises(ConfigError, match="do not exist"):
        parse_config(data, base_dir=tmp_path, check_credentials=False)


def test_run_python_cannot_leave_the_sandbox():
    with pytest.raises(ConfigError, match="always runs in the sandbox"):
        parse_config({**MINIMAL, "tools": {"run_python": {"sandbox": False}}})


@pytest.mark.parametrize(
    "data",
    [
        {"agent": {"model": "openai:gpt-5", "model_settings": {"api_key": "sk-123"}}},
        {**MINIMAL, "gateway": {"upstreams": {"x": {"url": "http://x", "token": "abc"}}}},
    ],
)
def test_literal_secrets_are_rejected(data):
    with pytest.raises(ConfigError, match="literal secrets"):
        parse_config(data)


def test_secret_refs_are_allowed():
    data = {**MINIMAL, "credentials": {"anthropic": {"file": "/run/secrets/key"}}}
    config = parse_config(data, check_credentials=False).config
    assert config.credential_for("anthropic") == SecretRef(file="/run/secrets/key")


def test_secret_ref_needs_exactly_one_source():
    with pytest.raises(ValueError):
        SecretRef(env="A", file="/b")
    with pytest.raises(ValueError):
        SecretRef()


def test_secret_ref_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("SAF_TEST_KEY", "value-1")
    assert SecretRef(env="SAF_TEST_KEY").resolve() == "value-1"
    f = tmp_path / "key"
    f.write_text("value-2\n")
    assert SecretRef(file=str(f)).resolve() == "value-2"
    assert not SecretRef(env="SAF_DOES_NOT_EXIST").is_available()


def test_cluster_profile_needs_docker_sandbox():
    config = parse_config({**MINIMAL, "profile": "cluster"}, check_credentials=False).config
    assert config.is_stack and config.cluster.gateways == 2
    with pytest.raises(ConfigError, match="docker"):
        parse_config(
            {**MINIMAL, "profile": "cluster", "sandbox": {"backend": "subprocess"}},
            check_credentials=False,
        )


def test_compose_profile_needs_docker_sandbox():
    parse_config({**MINIMAL, "profile": "compose"}, check_credentials=False)
    with pytest.raises(ConfigError, match="docker"):
        parse_config(
            {**MINIMAL, "profile": "compose", "sandbox": {"backend": "subprocess"}},
            check_credentials=False,
        )


def test_model_is_required():
    with pytest.raises(ConfigError, match="agent.model is required"):
        parse_config({"agent": {"instructions": "hi"}})


def test_model_needs_provider_prefix():
    with pytest.raises(ConfigError, match="must name its provider"):
        parse_config({"agent": {"model": "gpt-5"}})


def test_unsupported_provider_explains_why():
    with pytest.raises(ConfigError, match="SigV4"):
        parse_config({"agent": {"model": "bedrock:anthropic.claude"}})


def test_unknown_keys_are_errors():
    with pytest.raises(ConfigError, match="sandboxx"):
        parse_config({**MINIMAL, "sandboxx": True})


def test_custom_upstream_keeps_default_env():
    data = {**MINIMAL, "gateway": {"upstreams": {"anthropic": {"url": "http://127.0.0.1:1"}}}}
    config = parse_config(data, check_credentials=False).config
    assert config.credential_for("anthropic") == SecretRef(env="ANTHROPIC_API_KEY")
    assert config.upstreams()["anthropic"].url == "http://127.0.0.1:1"


def test_missing_credential_is_a_warning_not_an_error(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    report = parse_config(MINIMAL)
    assert any("ANTHROPIC_API_KEY" in w for w in report.warnings)


def test_mount_destination_rules():
    for bad in ("data", "/", "/sandbox", "/tmp"):
        with pytest.raises(ConfigError):
            parse_config({**MINIMAL, "sandbox": {"mounts": [{"src": ".", "dst": bad}]}})
    with pytest.raises(ConfigError, match="mode"):
        parse_config({**MINIMAL, "sandbox": {"mounts": [{"src": ".", "dst": "/d", "mode": "rw"}]}})


def test_load_config_resolves_paths_from_the_file(tmp_path):
    (tmp_path / "data").mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "agent:\n  model: anthropic:claude-sonnet-5-5\n"
        "sandbox:\n  mounts:\n    - {src: ./data, dst: /data}\n"
    )
    config = load_config(cfg, check_credentials=False).config
    assert config.resolve_path(config.sandbox.mounts[0].src) == (tmp_path / "data").resolve()


def test_invalid_agent_spec_is_reported():
    with pytest.raises(ConfigError, match="agent spec"):
        parse_config({"agent": {"model": "anthropic:x", "retries": "lots"}})


def test_size_and_duration_parsing():
    assert parse_size("256m") == 256_000_000
    assert parse_size("1MiB") == 1_048_576
    assert parse_size(10) == 10
    assert parse_duration("30s") == 30
    assert parse_duration("500ms") == 0.5
    assert parse_duration("2m") == 120
    with pytest.raises(ValueError):
        parse_size("lots")


def test_examples_are_valid():
    root = Path(__file__).parent.parent / "examples"
    files = sorted(root.glob("*/config.yaml"))
    assert files
    for f in files:
        load_config(f, check_credentials=False)
