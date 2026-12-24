"""Known LLM upstreams and how the gateway authenticates to each.

The agent talks to ``http://saf-gateway/llm/<provider>/...`` with a placeholder
key. The gateway strips any auth header the agent sent, adds the real one, and
forwards the request to the upstream base URL below.
"""

from __future__ import annotations

from fnmatch import fnmatchcase

from pydantic import BaseModel, ConfigDict

# Header names an SDK might use to send a key. The gateway always removes these
# from agent requests before adding its own.
AUTH_HEADERS = ("authorization", "x-api-key", "api-key", "x-goog-api-key")

# Sent by the agent with every model call so the gateway can account usage per
# session. The gateway never forwards it upstream.
SESSION_HEADER = "x-saf-session"
TOOL_CALL_HEADER = "x-saf-tool-call"

# Sent by the agent instead of a real key. It is not a secret.
PLACEHOLDER_KEY = "saf-gateway-injects-the-real-key"

# Request paths (relative to the upstream URL) that the gateway will attach a
# key to by default: model inference and token counting, nothing account-level
# such as files, fine-tuning, batches or admin endpoints.
INFERENCE_PATHS = (
    "chat/completions",
    "*/chat/completions",
    "responses",
    "*/responses",
    "embeddings",
    "*/embeddings",
    "v1/messages",
    "v1/messages/count_tokens",
    "*/models/*:generateContent",
    "*/models/*:streamGenerateContent",
    "*/models/*:countTokens",
    "*/models/*:embedContent",
    "*/models/*:batchEmbedContents",
)


class Upstream(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    """Base URL that the provider SDK's request path is appended to."""
    auth_header: str = "authorization"
    auth_scheme: str | None = "Bearer"
    """Prefix for the header value, or ``None`` to send the bare key."""
    default_env: str | None = None
    """Environment variable used when ``credentials`` names no secret for this provider."""
    requires_key: bool = True
    allowed_methods: list[str] = ["POST"]
    """HTTP methods the gateway forwards. Anything else gets a 403."""
    allowed_paths: list[str] = list(INFERENCE_PATHS)
    """Glob patterns for the request path, relative to ``url``. Use ``["*"]`` to allow any."""

    def allows(self, method: str, path: str) -> bool:
        if method.upper() not in {m.upper() for m in self.allowed_methods}:
            return False
        segments = path.split("/")
        if any(seg in ("", ".", "..") for seg in segments) or "%" in path or "\\" in path:
            return False
        return any(fnmatchcase(path, pattern) for pattern in self.allowed_paths)

    def auth_value(self, key: str) -> str:
        return f"{self.auth_scheme} {key}" if self.auth_scheme else key


class UpstreamOverride(BaseModel):
    """An ``Upstream`` as written under ``gateway.upstreams``: every field optional.

    For a built-in provider only the fields given replace the built-in ones. A new
    provider needs at least ``url``.
    """

    model_config = ConfigDict(extra="forbid")

    url: str | None = None
    auth_header: str | None = None
    auth_scheme: str | None = None
    default_env: str | None = None
    requires_key: bool | None = None
    allowed_methods: list[str] | None = None
    allowed_paths: list[str] | None = None

    def apply_to(self, base: Upstream | None) -> Upstream:
        changes = self.model_dump(exclude_unset=True)
        if base is None:
            return Upstream.model_validate(changes)
        if changes.get("requires_key") is False and "default_env" not in changes:
            # A keyless self-hosted server must not receive the provider's real key.
            changes["default_env"] = None
        return Upstream.model_validate({**base.model_dump(), **changes})


KNOWN_UPSTREAMS: dict[str, Upstream] = {
    "anthropic": Upstream(
        url="https://api.anthropic.com",
        auth_header="x-api-key",
        auth_scheme=None,
        default_env="ANTHROPIC_API_KEY",
    ),
    "openai": Upstream(url="https://api.openai.com/v1", default_env="OPENAI_API_KEY"),
    "google": Upstream(
        url="https://generativelanguage.googleapis.com",
        auth_header="x-goog-api-key",
        auth_scheme=None,
        default_env="GOOGLE_API_KEY",
    ),
    "groq": Upstream(url="https://api.groq.com", default_env="GROQ_API_KEY"),
    "mistral": Upstream(url="https://api.mistral.ai", default_env="MISTRAL_API_KEY"),
    "openrouter": Upstream(url="https://openrouter.ai/api/v1", default_env="OPENROUTER_API_KEY"),
    "deepseek": Upstream(url="https://api.deepseek.com", default_env="DEEPSEEK_API_KEY"),
    "cerebras": Upstream(url="https://api.cerebras.ai/v1", default_env="CEREBRAS_API_KEY"),
    "zai": Upstream(url="https://api.z.ai/api/paas/v4", default_env="ZAI_API_KEY"),
    "xai": Upstream(url="https://api.x.ai/v1", default_env="XAI_API_KEY"),
    "moonshotai": Upstream(url="https://api.moonshot.ai/v1", default_env="MOONSHOTAI_API_KEY"),
    "together": Upstream(url="https://api.together.xyz/v1", default_env="TOGETHER_API_KEY"),
    "fireworks": Upstream(
        url="https://api.fireworks.ai/inference/v1", default_env="FIREWORKS_API_KEY"
    ),
    "ollama": Upstream(url="http://localhost:11434/v1", requires_key=False),
}

# Providers whose Pydantic AI client is not HTTP (xAI's SDK speaks gRPC), so the
# agent reaches them through their OpenAI-compatible Chat Completions API instead.
# Any provider that Pydantic AI doesn't know, but that has an upstream under
# `gateway.upstreams`, is reached the same way.
OPENAI_COMPATIBLE_ONLY = {"xai"}

# Model-string prefixes that share an upstream with another provider.
PROVIDER_ALIASES = {
    "openai-chat": "openai",
    "openai-responses": "openai",
    "google-gla": "google",
}

UNSUPPORTED_PROVIDERS = {
    "bedrock": "Bedrock signs requests with AWS SigV4, which the gateway does not do yet",
    "google-vertex": "Vertex AI uses Google Cloud credentials, which the gateway does not do yet",
    "test": "the test model makes no network calls; use it only in Python tests",
}


def canonical_provider(name: str) -> str:
    return PROVIDER_ALIASES.get(name, name)


def uses_openai_compatible_api(provider: str) -> bool:
    """True when the provider must be reached through its OpenAI-compatible API."""
    from pydantic_ai.providers import infer_provider_class

    if provider in OPENAI_COMPATIBLE_ONLY:
        return True
    try:
        infer_provider_class(provider)
    except ValueError:  # a provider Pydantic AI doesn't know, configured in gateway.upstreams
        return True
    return False  # an ImportError (missing extra) propagates with its install hint


def provider_of(model: str) -> str:
    """``'anthropic:claude-sonnet-5-5'`` -> ``'anthropic'``."""
    if ":" not in model:
        raise ValueError(
            f"model {model!r} must name its provider, for example 'anthropic:claude-sonnet-5-5'"
        )
    return model.split(":", 1)[0]
