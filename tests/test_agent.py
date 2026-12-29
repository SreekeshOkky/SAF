import os

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from saf.agent.builder import (
    build_agent,
    build_model,
    format_result,
    gateway_http_client,
    gateway_provider_factory,
)
from saf.config import parse_config
from saf.executor import Executor, create_app
from saf.providers import PLACEHOLDER_KEY
from saf.runtime import filtered_env

from .conftest import ServerThread, free_port, requires_bwrap


def test_providers_point_at_the_gateway(tmp_path):
    factory = gateway_provider_factory(gateway_http_client(tmp_path / "g.sock"))
    for name in ("anthropic", "openai", "google", "openai-chat"):
        provider = factory(name)
        assert "saf-gateway/llm/" in str(provider.base_url), name


def test_build_model_uses_placeholder_key(tmp_path):
    config = parse_config({"agent": {"model": "openai:gpt-5"}}, check_credentials=False).config
    model = build_model(config, tmp_path / "g.sock")
    assert model.model_name == "gpt-5"
    assert PLACEHOLDER_KEY in repr(model.client.api_key)


def test_filtered_env_drops_secrets(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("SAF_DEBUG", "1")
    env = filtered_env()
    assert "PATH" in env and env["SAF_DEBUG"] == "1"
    assert not {"ANTHROPIC_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY"} & set(env)


def test_filtered_env_drops_configured_credential_env_names(monkeypatch):
    from saf.config import parse_config

    config = parse_config(
        {
            "agent": {"model": "openai:gpt-5"},
            "credentials": {"openai": {"env": "SAF_OPENAI_KEY"}, "groq": {"env": "LC_GROQ"}},
        },
        check_credentials=False,
    ).config
    monkeypatch.setenv("SAF_OPENAI_KEY", "sk-leak")
    monkeypatch.setenv("SAF_ANYTHING", "x")
    monkeypatch.setenv("LC_GROQ", "gsk-leak")
    monkeypatch.setenv("DOCKER_AUTH_CONFIG", "{}")
    env = filtered_env(config, ("DOCKER_HOST",))
    assert not {"SAF_OPENAI_KEY", "SAF_ANYTHING", "LC_GROQ", "DOCKER_AUTH_CONFIG"} & set(env)


def test_format_result():
    text = format_result(
        {
            "exit_code": 1,
            "stdout": "",
            "stderr": "boom",
            "timed_out": True,
            "stderr_truncated": True,
        }
    )
    assert "exit code: 1" in text and "time limit" in text and "cut at the output limit" in text


@requires_bwrap
async def test_run_python_goes_through_the_executor(tmp_path, sock_dir):
    """The model asks for run_python; the call reaches the executor over its socket."""
    config = parse_config(
        {
            "agent": {"model": "anthropic:x", "instructions": "be brief"},
            "sandbox": {"backend": "subprocess"},
            "gateway": {"audit": {"path": str(tmp_path / "audit")}},
        },
        check_credentials=False,
    ).config

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert [t.name for t in info.function_tools] == ["run_python"]
        returns = [
            p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)
        ]
        if not returns:
            return ModelResponse(parts=[ToolCallPart("run_python", {"code": "print(2 + 2)"})])
        return ModelResponse(parts=[TextPart(f"result: {returns[0].content}")])

    sock = sock_dir / "e.sock"
    executor = Executor(config)
    with ServerThread(create_app(config, executor), uds=str(sock)):
        agent = build_agent(config, tmp_path / "unused.sock", sock, model=FunctionModel(model_fn))
        result = await agent.run("add")
    assert "stdout:\n4" in result.output
    assert (tmp_path / "audit" / "executor.jsonl").read_text().count("job.finished") == 1


def test_run_python_requires_executor(tmp_path):
    config = parse_config(
        {"agent": {"model": "anthropic:x"}, "sandbox": True}, check_credentials=False
    ).config
    with pytest.raises(ValueError, match="executor"):
        build_agent(config, tmp_path / "g.sock", None)


def test_second_session_on_the_same_runtime_dir_is_refused(tmp_path):
    from saf.runtime import _lock_runtime

    first = _lock_runtime(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="another SAF session"):
            _lock_runtime(tmp_path)
    finally:
        os.close(first)
    os.close(_lock_runtime(tmp_path))  # free again once the first session ends


@pytest.mark.parametrize("provider", ["zai", "moonshotai", "together", "fireworks"])
def test_new_builtin_providers_route_through_the_gateway(tmp_path, provider):
    config = parse_config(
        {"agent": {"model": f"{provider}:some-model"}}, check_credentials=False
    ).config
    model = build_model(config, tmp_path / "g.sock")
    assert str(model.client.base_url).startswith(f"http://saf-gateway/llm/{provider}")
    assert config.credential_for(provider) is not None


def test_xai_uses_its_openai_compatible_api(tmp_path):
    config = parse_config({"agent": {"model": "xai:grok-4"}}, check_credentials=False).config
    model = build_model(config, tmp_path / "g.sock")
    assert type(model).__name__ == "OpenAIChatModel"
    assert str(model.client.base_url).startswith("http://saf-gateway/llm/xai")
    assert config.upstreams()["xai"].url == "https://api.x.ai/v1"


def test_any_openai_compatible_provider_can_be_added_in_config(tmp_path):
    config = parse_config(
        {
            "agent": {"model": "acme:acme-large"},
            "gateway": {
                "upstreams": {
                    "acme": {"url": "https://llm.acme.dev/v1", "default_env": "ACME_API_KEY"}
                }
            },
        },
        check_credentials=False,
    ).config
    model = build_model(config, tmp_path / "g.sock")
    assert type(model).__name__ == "OpenAIChatModel" and model.model_name == "acme-large"
    assert str(model.client.base_url).startswith("http://saf-gateway/llm/acme")


def test_unknown_provider_without_upstream_is_a_config_error():
    from saf.config import ConfigError

    with pytest.raises(ConfigError, match="gateway.upstreams"):
        parse_config({"agent": {"model": "acme:x"}}, check_credentials=False)


@pytest.mark.parametrize("provider", ["groq", "mistral"])
async def test_optional_providers_answer_through_the_gateway(tmp_path, sock_dir, provider):
    """Their SDKs differ in the HTTP client they accept, so run a real call."""
    from fastapi import FastAPI, Request

    from saf.agent.builder import CURRENT_SESSION, build_agent
    from saf.gateway import create_app

    upstream, seen = FastAPI(), []

    @upstream.post("/{path:path}")
    async def chat(path: str, request: Request):
        seen.append(request.headers.get("authorization"))
        message = {"role": "assistant", "content": "hello"}
        return {
            "id": "1",
            "object": "chat.completion",
            "created": 1,
            "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }

    port, sock = free_port(), sock_dir / "g.sock"
    config = parse_config(
        {
            "agent": {"model": f"{provider}:m"},
            "gateway": {
                "audit": {"sink": "none"},
                "upstreams": {provider: {"url": f"http://127.0.0.1:{port}"}},
            },
        },
        base_dir=tmp_path,
        check_credentials=False,
    ).config
    gateway = create_app(config, keys={provider: "real-key"})
    CURRENT_SESSION.set("s1")
    with ServerThread(upstream, port=port), ServerThread(gateway, uds=str(sock)):
        result = await build_agent(config, sock).run("hi")
    assert result.output == "hello" and seen == ["Bearer real-key"]
    assert gateway.state.budget.snapshot("s1")["session_tokens"] == 5  # the session was tagged
