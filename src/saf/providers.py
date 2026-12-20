"""Known LLM upstreams and how the gateway authenticates to each.

The agent talks to ``http://saf-gateway/llm/<provider>/...`` with a placeholder
key. The gateway strips any auth header the agent sent, adds the real one, and
forwards the request to the upstream base URL below.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

# Header names an SDK might use to send a key. The gateway always removes these
# from agent requests before adding its own.
AUTH_HEADERS = ("authorization", "x-api-key", "api-key", "x-goog-api-key")

# Sent by the agent instead of a real key. It is not a secret.
PLACEHOLDER_KEY = "saf-gateway-injects-the-real-key"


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

    def auth_value(self, key: str) -> str:
        return f"{self.auth_scheme} {key}" if self.auth_scheme else key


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
    "ollama": Upstream(url="http://localhost:11434/v1", requires_key=False),
}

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


def provider_of(model: str) -> str:
    """``'anthropic:claude-sonnet-5-5'`` -> ``'anthropic'``."""
    if ":" not in model:
        raise ValueError(
            f"model {model!r} must name its provider, for example 'anthropic:claude-sonnet-5-5'"
        )
    return model.split(":", 1)[0]
