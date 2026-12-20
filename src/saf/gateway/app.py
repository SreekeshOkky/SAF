"""The gateway: the only SAF process that holds credentials.

It exposes ``/llm/<provider>/<path>`` for the inference paths each upstream
allows (``Upstream.allowed_paths``). The agent's provider SDK sends its
normal request there with a placeholder key. The gateway removes every auth
header, adds the real key for that provider, forwards the request to the
upstream, streams the answer back, and writes an audit record.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..audit import AuditLog
from ..config.models import SAFConfig
from ..config.secrets import SecretError
from ..providers import AUTH_HEADERS, SESSION_HEADER, Upstream, canonical_provider
from .usage import Budget, UsageMeter

# Hop-by-hop headers (RFC 9110) and headers httpx recomputes.
_DROP_REQUEST_HEADERS = {
    "host",
    "content-length",
    "connection",
    "keep-alive",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "accept-encoding",
    SESSION_HEADER,
    *AUTH_HEADERS,
}
_DROP_RESPONSE_HEADERS = {
    "content-length",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "content-encoding",
}


def resolve_keys(config: SAFConfig) -> dict[str, str]:
    """Read every credential the config needs. Fails fast if one is missing."""
    keys: dict[str, str] = {}
    providers = {config.provider, *(canonical_provider(p) for p in config.credentials)}
    upstreams = config.upstreams()
    for provider in providers:
        upstream = upstreams.get(provider)
        ref = config.credential_for(provider)
        if ref is None:
            if upstream is not None and upstream.requires_key:
                raise RuntimeError(f"no credential configured for provider {provider!r}")
            continue
        try:
            keys[provider] = ref.resolve()
        except SecretError:
            # A keyless upstream (a local server) runs without a key unless the
            # config names one explicitly in `credentials`.
            if (
                upstream is not None
                and not upstream.requires_key
                and (provider not in config.credentials)
            ):
                continue
            raise
    return keys


def create_app(
    config: SAFConfig,
    keys: dict[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the gateway app.

    ``keys`` and ``transport`` exist for tests; in normal use the keys come from
    the config's secret references and requests go to the real upstreams.
    """
    keys = resolve_keys(config) if keys is None else keys
    upstreams: dict[str, Upstream] = config.upstreams()
    audit = AuditLog(config.gateway.audit, "gateway", base=config.base_dir)
    client = httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(config.gateway.timeout, connect=10.0),
        follow_redirects=False,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        audit.write("gateway.start", providers=sorted(keys))
        yield
        await client.aclose()

    app = FastAPI(
        title="SAF gateway", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.state.audit = audit
    budget = Budget(config.gateway.budgets)
    app.state.budget = budget

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"ok": True, "providers": sorted(keys)}

    @app.api_route("/llm/{provider}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def proxy(provider: str, path: str, request: Request):
        provider = canonical_provider(provider)
        upstream = upstreams.get(provider)
        request_id = uuid.uuid4().hex[:12]
        if upstream is None:
            audit.write("llm.denied", id=request_id, provider=provider, reason="unknown provider")
            return JSONResponse({"error": f"provider {provider!r} is not configured"}, 404)
        if not upstream.allows(request.method, path):
            audit.write(
                "llm.denied",
                id=request_id,
                provider=provider,
                method=request.method,
                path="/" + path,
                reason="path not allowed",
            )
            return JSONResponse(
                {"error": f"{request.method} /{path} is not an allowed {provider} endpoint"}, 403
            )
        session = request.headers.get(SESSION_HEADER, "unknown")[:64]
        refused = budget.check(session)
        if refused:
            audit.write(
                "llm.denied",
                id=request_id,
                provider=provider,
                session=session,
                reason="budget",
                detail=refused,
            )
            return JSONResponse({"error": {"type": "saf_budget_exceeded", "message": refused}}, 429)
        key = keys.get(provider)
        if upstream.requires_key and not key:
            audit.write("llm.denied", id=request_id, provider=provider, reason="no credential")
            return JSONResponse({"error": f"no credential for provider {provider!r}"}, 403)

        headers = {
            k: v for k, v in request.headers.items() if k.lower() not in _DROP_REQUEST_HEADERS
        }
        # Relay bytes exactly as sent; no compression to undo.
        headers["accept-encoding"] = "identity"
        if key:
            headers[upstream.auth_header] = upstream.auth_value(key)
        # Some SDKs (google-genai) put the key in the query string. Drop it.
        params = [(k, v) for k, v in request.query_params.multi_items() if k.lower() != "key"]
        body = await request.body()
        url = upstream.url.rstrip("/") + "/" + path

        started = time.monotonic()
        upstream_request = client.build_request(
            request.method, url, headers=headers, params=params, content=body
        )
        try:
            response = await client.send(upstream_request, stream=True)
        except httpx.HTTPError as e:
            audit.write(
                "llm.error",
                id=request_id,
                provider=provider,
                method=request.method,
                path="/" + path,
                error=type(e).__name__,
            )
            return JSONResponse({"error": f"upstream request failed: {type(e).__name__}"}, 502)

        async def relay() -> AsyncIterator[bytes]:
            sent = 0
            meter = UsageMeter()
            try:
                async for chunk in response.aiter_bytes():  # decoded; content-encoding is dropped
                    sent += len(chunk)
                    meter.feed(chunk)
                    yield chunk
            finally:
                await response.aclose()
                tokens_in, tokens_out = meter.finish()
                budget.add(session, tokens_in + tokens_out)
                audit.write(
                    "llm.request",
                    id=request_id,
                    provider=provider,
                    method=request.method,
                    path="/" + path,
                    status=response.status_code,
                    session=session,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    request_bytes=len(body),
                    response_bytes=sent,
                    ms=round((time.monotonic() - started) * 1000),
                )

        out_headers = {
            k: v for k, v in response.headers.items() if k.lower() not in _DROP_RESPONSE_HEADERS
        }
        return StreamingResponse(relay(), status_code=response.status_code, headers=out_headers)

    return app
