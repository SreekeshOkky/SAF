"""The gateway: the only SAF process that holds credentials.

It exposes ``/llm/<provider>/<path>`` for the inference paths each upstream
allows (``Upstream.allowed_paths``). The agent's provider SDK sends its
normal request there with a placeholder key. The gateway removes every auth
header, adds the real key for that provider, forwards the request to the
upstream, streams the answer back, and writes an audit record.
"""

from __future__ import annotations

import hmac
import inspect
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..agent.link import NODE_TOKEN_HEADER
from ..audit import AuditLog
from ..config.models import SAFConfig
from ..config.secrets import SecretError
from ..providers import (
    AUTH_HEADERS,
    SESSION_HEADER,
    TOOL_CALL_HEADER,
    Upstream,
    canonical_provider,
)
from ..tracing import MAX_BYTES, TRACES_PATH, GatewayTracing, TraceContext
from .github import ToolError
from .tools import GatewayTools, SessionState, ToolUnavailable, args_digest
from .usage import Budget, UsageMeter

MAX_CODE_BYTES = 256_000


class JobTimeout(Exception):
    """Raised by a job bus when no executor answers in time."""


async def _a(value: Any) -> Any:
    """Await ``value`` if it is awaitable: the cluster's Redis state is async."""
    return await value if inspect.isawaitable(value) else value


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
    TOOL_CALL_HEADER,
    "x-saf-node-token",
    "traceparent",
    "tracestate",
    "baggage",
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
    providers = config.key_providers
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
    state: SessionState | Any | None = None,
    tools: GatewayTools | None = None,
    budget: Budget | Any | None = None,
    bus: Any | None = None,
    node_token: str | None = None,
    trace_transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    """Build the gateway app.

    ``keys``, the transports and ``tools`` exist for tests; in normal use the keys
    come from the config's secret references and requests go to the real upstreams.
    ``state`` is shared with the client API in the ``compose`` profile.

    In the ``cluster`` profile ``state`` and ``budget`` live in Redis (their methods
    are coroutines), ``bus`` queues sandbox jobs for the executor pool, and every
    request must carry ``node_token``.
    """
    keys = resolve_keys(config) if keys is None else keys
    state = state or SessionState()
    tools = tools or GatewayTools(config, keys)
    upstreams: dict[str, Upstream] = config.upstreams()
    audit = AuditLog(config.gateway.audit, "gateway", base=config.base_dir)
    tracing = GatewayTracing(config, trace_transport) if config.tracing is not None else None
    if tracing is not None:
        audit.on_write = tracing.event
        tracing.on_error = audit.write
    client = httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(config.gateway.timeout, connect=10.0),
        follow_redirects=False,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        tools.on_event = audit.write
        await tools.start()
        for name, error in tools.errors.items():
            audit.write(
                "mcp.error" if name in config.mcp else "tools.error", source=name, error=error
            )
        audit.write(
            "gateway.start",
            providers=sorted(upstreams.keys() & keys.keys()),
            tools=sorted(tools.defs),
        )
        yield
        await client.aclose()
        await tools.aclose()
        if tracing is not None:
            await anyio.to_thread.run_sync(tracing.close)

    app = FastAPI(
        title="SAF gateway", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.state.audit = audit
    budget = budget or Budget(config.gateway.budgets)
    app.state.budget = budget
    app.state.tracing = tracing

    if node_token is not None:

        @app.middleware("http")
        async def check_node(request: Request, call_next):
            sent = request.headers.get(NODE_TOKEN_HEADER, "")
            if request.url.path != "/health" and not hmac.compare_digest(
                sent.encode(), node_token.encode()
            ):
                audit.write("node.denied", path=request.url.path)
                return JSONResponse({"error": "missing or wrong node token"}, 401)
            return await call_next(request)

    app.state.sessions = state
    app.state.tools = tools

    if tracing is not None:
        app.add_middleware(TraceContext)

        @app.post(TRACES_PATH)
        async def agent_spans(request: Request):
            """The agent's own spans, on their way to the collector."""
            body = b""
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_BYTES:
                    return JSONResponse({"error": "too many spans"}, 413)
            status, error = await anyio.to_thread.run_sync(tracing.relay, body)
            return JSONResponse({"error": error} if error else {}, status)

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {
            "ok": True,
            "providers": sorted(upstreams.keys() & keys.keys()),
            "tools": len(tools.defs),
            # Names only: the errors themselves (which can hold server URLs) are in
            # the audit log, which the agent can't read.
            "mcp_errors": sorted(tools.errors),
        }

    if bus is not None:
        lim = config.sandbox.limits if config.sandbox else None

        @app.post("/jobs")
        async def queue_job(request: Request):
            """Cluster profile: the agent's ``run_python`` calls come here. The gateway
            checks the session and any approval, then queues the job for the executors."""
            session = request.headers.get(SESSION_HEADER, "unknown")[:64]
            call_id = request.headers.get(TOOL_CALL_HEADER, "")[:128]
            try:
                body = await request.json()
                code = body["code"]
                assert isinstance(code, str) and len(code.encode()) <= MAX_CODE_BYTES
            except (ValueError, KeyError, TypeError, AssertionError):
                return JSONResponse({"error": 'body must be {"code": "..."}'}, 400)
            digest = args_digest("run_python", {"code": code})[:16]
            if lim is None or not config.run_python_enabled:
                return JSONResponse({"error": "run_python is not enabled"}, 404)
            if not await _a(state.known(session)):
                audit.write("job.denied", session=session, reason="unknown session")
                return JSONResponse({"error": "unknown session"}, 403)
            if config.needs_approval("run_python") and not await _a(
                state.consume(session, call_id, "run_python", {"code": code})
            ):
                audit.write(
                    "job.denied",
                    session=session,
                    call=call_id,
                    code_sha=digest,
                    reason="not approved",
                )
                return JSONResponse({"error": "run_python needs a person's approval"}, 403)
            started = time.monotonic()
            try:
                result = await bus.submit(
                    {"code": code, "session_id": session}, timeout=config.job_wait
                )
            except JobTimeout as e:
                audit.write("job.timeout", session=session, code_sha=digest)
                return JSONResponse({"error": str(e)}, 504)
            audit.write(
                "job.done",
                session=session,
                code_sha=digest,
                exit_code=result.get("exit_code"),
                ms=round((time.monotonic() - started) * 1000),
            )
            if "error" in result:
                return JSONResponse(result, 502)
            return result

    @app.get("/tools")
    async def list_tools() -> list[dict[str, object]]:
        return [d.public() for d in tools.defs.values()]

    @app.post("/tools/{name}")
    async def call_tool(name: str, request: Request):
        session = request.headers.get(SESSION_HEADER, "unknown")[:64]
        call_id = request.headers.get(TOOL_CALL_HEADER, "")[:128]
        try:
            body = await request.json()
            args = body.get("args") if isinstance(body, dict) else None
        except ValueError:
            args = None
        if not isinstance(args, dict):
            return JSONResponse({"error": 'body must be {"args": {...}}'}, 400)
        tool = tools.defs.get(name)
        digest = args_digest(name, args)[:16]
        if tool is None:
            audit.write("tool.denied", tool=name, session=session, reason="unknown tool")
            return JSONResponse({"error": f"no tool named {name}"}, 404)
        if not await _a(state.known(session)):
            audit.write("tool.denied", tool=name, session=session, reason="unknown session")
            return JSONResponse({"error": "unknown session"}, 403)
        if (
            tool.approval
            and state.enforce
            and not await _a(state.consume(session, call_id, name, args))
        ):
            audit.write(
                "tool.denied",
                tool=name,
                session=session,
                call=call_id,
                args_sha=digest,
                reason="not approved",
            )
            return JSONResponse({"error": f"{name} needs a person's approval for this call"}, 403)
        started = time.monotonic()
        try:
            text = await tools.call(name, args, session=session)
        except ToolError as e:
            audit.write("tool.error", tool=name, session=session, args_sha=digest, error=str(e))
            return JSONResponse({"error": str(e)}, 422)
        except httpx.HTTPError as e:
            audit.write(
                "tool.error", tool=name, session=session, args_sha=digest, error=type(e).__name__
            )
            return JSONResponse({"error": f"{name} failed: {type(e).__name__}"}, 502)
        except ToolUnavailable as e:
            audit.write(
                "tool.error",
                tool=name,
                session=session,
                args_sha=digest,
                error=tools.errors.get(tool.source, str(e)),
            )
            return JSONResponse({"error": str(e)}, 503)
        except Exception as e:  # noqa: BLE001 - a database or embedding failure
            # The details can hold host names, so they go to the audit log only.
            audit.write(
                "tool.error",
                tool=name,
                session=session,
                args_sha=digest,
                error=f"{type(e).__name__}: {e}"[:300],
            )
            return JSONResponse({"error": f"{name} failed: {type(e).__name__}"}, 502)
        audit.write(
            "tool.call",
            tool=name,
            source=tool.source,
            session=session,
            call=call_id,
            args_sha=digest,
            approved=tool.approval,
            result_chars=len(text),
            ms=round((time.monotonic() - started) * 1000),
        )
        return {"result": text}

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
        if not await _a(state.known(session)):
            audit.write(
                "llm.denied",
                id=request_id,
                provider=provider,
                session=session,
                reason="unknown session",
            )
            return JSONResponse({"error": "unknown session"}, 403)
        refused = await _a(budget.check(session))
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
            complete = False
            try:
                async for chunk in response.aiter_bytes():  # decoded; content-encoding is dropped
                    sent += len(chunk)
                    meter.feed(chunk)
                    yield chunk
                complete = True
            finally:
                # Shielded: an agent that hangs up early must not skip the accounting.
                with anyio.CancelScope(shield=True):
                    # Errors are not billed, and neither is counting tokens.
                    billed = response.status_code < 400 and not path.lower().endswith(
                        ("count_tokens", ":counttokens")
                    )
                    embeds = path.lower().endswith(
                        ("embeddings", ":embedcontent", ":batchembedcontents")
                    )
                    tokens_in, tokens_out = (
                        meter.finish(len(body), complete, writes=not embeds) if billed else (0, 0)
                    )
                    await _a(budget.add(session, tokens_in + tokens_out))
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
                    await response.aclose()

        out_headers = {
            k: v for k, v in response.headers.items() if k.lower() not in _DROP_RESPONSE_HEADERS
        }
        return StreamingResponse(relay(), status_code=response.status_code, headers=out_headers)

    return app
