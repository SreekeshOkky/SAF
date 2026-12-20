import json

import httpx
import pytest

from saf.config import parse_config
from saf.gateway import create_app, resolve_keys
from saf.providers import PLACEHOLDER_KEY


def make_config(tmp_path, model="anthropic:claude-sonnet-5-5", **extra):
    data = {"agent": {"model": model}, "gateway": {"audit": {"path": str(tmp_path)}}, **extra}
    return parse_config(data, check_credentials=False).config


@pytest.fixture
def upstream():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    return seen, httpx.MockTransport(handler)


async def call(app, method, path, **kwargs):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://saf-gateway"
    ) as client:
        return await client.request(method, path, **kwargs)


async def test_injects_key_and_strips_agent_auth(tmp_path, upstream):
    seen, transport = upstream
    app = create_app(make_config(tmp_path), keys={"anthropic": "sk-real"}, transport=transport)
    r = await call(
        app,
        "POST",
        "/llm/anthropic/v1/messages",
        headers={"x-api-key": PLACEHOLDER_KEY, "authorization": "Bearer stolen"},
        json={"model": "m"},
    )
    assert r.status_code == 200
    sent = seen[0]
    assert str(sent.url) == "https://api.anthropic.com/v1/messages"
    assert sent.headers["x-api-key"] == "sk-real"
    assert "authorization" not in sent.headers
    assert sent.headers["accept-encoding"] == "identity"


async def test_bearer_providers(tmp_path, upstream):
    seen, transport = upstream
    app = create_app(
        make_config(tmp_path, "openai:gpt-5"), keys={"openai": "sk-o"}, transport=transport
    )
    await call(app, "POST", "/llm/openai/responses", json={})
    assert str(seen[0].url) == "https://api.openai.com/v1/responses"
    assert seen[0].headers["authorization"] == "Bearer sk-o"


async def test_alias_routes_to_canonical_upstream(tmp_path, upstream):
    seen, transport = upstream
    app = create_app(
        make_config(tmp_path, "openai:gpt-5"), keys={"openai": "sk-o"}, transport=transport
    )
    await call(app, "POST", "/llm/openai-chat/chat/completions", json={})
    assert str(seen[0].url) == "https://api.openai.com/v1/chat/completions"


async def test_query_string_key_is_dropped(tmp_path, upstream):
    seen, transport = upstream
    app = create_app(
        make_config(tmp_path, "google:gemini-3-pro"), keys={"google": "g-key"}, transport=transport
    )
    await call(
        app, "POST", "/llm/google/v1beta/models/x:streamGenerateContent?key=leak&alt=sse", json={}
    )
    assert "key" not in seen[0].url.params
    assert seen[0].url.params["alt"] == "sse"
    assert seen[0].headers["x-goog-api-key"] == "g-key"


async def test_unknown_provider_and_missing_key(tmp_path, upstream):
    _, transport = upstream
    app = create_app(make_config(tmp_path), keys={"anthropic": "k"}, transport=transport)
    assert (await call(app, "POST", "/llm/nope/x")).status_code == 404
    assert (await call(app, "POST", "/llm/openai/chat/completions")).status_code == 403


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/llm/openai/files/file-123"),
        ("POST", "/llm/openai/fine_tuning/jobs"),
        ("GET", "/llm/openai/chat/completions"),
        ("POST", "/llm/openai/organization/admin_api_keys"),
        ("POST", "/llm/openai/files/%2E%2E/chat/completions"),
        ("POST", "/llm/anthropic/v1/organizations/x/api_keys"),
    ],
)
async def test_key_is_only_attached_to_inference_endpoints(tmp_path, upstream, method, path):
    seen, transport = upstream
    config = make_config(tmp_path, "openai:gpt-5", credentials={"anthropic": {"env": "A"}})
    app = create_app(config, keys={"openai": "sk-o", "anthropic": "sk-a"}, transport=transport)
    r = await call(app, method, path)
    assert r.status_code == 403
    assert seen == []


async def test_allowed_paths_can_be_opened_up(tmp_path, upstream):
    seen, transport = upstream
    config = make_config(
        tmp_path,
        "openai:gpt-5",
        gateway={"upstreams": {"openai": {"allowed_paths": ["*"], "allowed_methods": ["GET"]}}},
    )
    app = create_app(config, keys={"openai": "sk-o"}, transport=transport)
    assert (await call(app, "GET", "/llm/openai/models")).status_code == 200
    assert str(seen[0].url) == "https://api.openai.com/v1/models"


async def test_url_only_override_keeps_builtin_auth(tmp_path, upstream):
    seen, transport = upstream
    config = make_config(
        tmp_path, gateway={"upstreams": {"anthropic": {"url": "https://proxy.internal"}}}
    )
    upstream_cfg = config.upstreams()["anthropic"]
    assert (upstream_cfg.auth_header, upstream_cfg.auth_scheme) == ("x-api-key", None)
    assert upstream_cfg.default_env == "ANTHROPIC_API_KEY"
    app = create_app(config, keys={"anthropic": "sk-a"}, transport=transport)
    await call(app, "POST", "/llm/anthropic/v1/messages", json={})
    assert str(seen[0].url) == "https://proxy.internal/v1/messages"
    assert seen[0].headers["x-api-key"] == "sk-a"
    assert "authorization" not in seen[0].headers


def test_keyless_override_starts_without_and_never_gets_the_real_key(tmp_path, monkeypatch):
    config = make_config(
        tmp_path,
        "openai:local-model",
        gateway={"upstreams": {"openai": {"url": "http://llm.internal/v1", "requires_key": False}}},
    )
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert resolve_keys(config) == {}
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-openai")
    assert resolve_keys(config) == {}  # the self-hosted server is not sent OpenAI's key


def test_keyless_upstream_with_explicit_credential_still_fails_fast(tmp_path, monkeypatch):
    config = make_config(
        tmp_path,
        "ollama:llama4",
        credentials={"ollama": {"env": "SAF_TEST_OLLAMA_KEY"}},
    )
    monkeypatch.delenv("SAF_TEST_OLLAMA_KEY", raising=False)
    with pytest.raises(Exception, match="SAF_TEST_OLLAMA_KEY"):
        resolve_keys(config)


async def test_audit_log_records_requests_without_keys(tmp_path, upstream):
    _, transport = upstream
    app = create_app(
        make_config(tmp_path), keys={"anthropic": "sk-secret-value"}, transport=transport
    )
    await call(app, "POST", "/llm/anthropic/v1/messages", json={"model": "m"})
    log = (tmp_path / "gateway.jsonl").read_text()
    records = [json.loads(line) for line in log.splitlines()]
    assert records[-1]["event"] == "llm.request"
    assert records[-1]["status"] == 200
    assert "sk-secret-value" not in log


async def test_upstream_failure_is_502(tmp_path):
    def boom(request):
        raise httpx.ConnectError("down")

    app = create_app(
        make_config(tmp_path), keys={"anthropic": "k"}, transport=httpx.MockTransport(boom)
    )
    assert (await call(app, "POST", "/llm/anthropic/v1/messages")).status_code == 502


def test_resolve_keys_fails_fast(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(Exception, match="ANTHROPIC_API_KEY"):
        resolve_keys(make_config(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert resolve_keys(make_config(tmp_path)) == {"anthropic": "k"}
