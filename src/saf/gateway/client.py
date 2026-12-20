"""The gateway's client API (``compose`` profile): the stack's only front door.

Clients create a session and send messages. The gateway checks the client
token, passes each turn to the agent over its Unix socket, and logs it. The
agent never listens on a network.
"""

from __future__ import annotations

import hmac
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from ..audit import AuditLog
from .usage import Budget

AGENT_HOST = "http://saf-agent"
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _bad_session(sid: str) -> JSONResponse | None:
    return None if _SESSION_ID.match(sid) else JSONResponse({"error": "bad session id"}, 400)


def create_client_app(
    agent_socket: Path,
    audit: AuditLog,
    budget: Budget,
    token: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    client = httpx.AsyncClient(
        transport=transport or httpx.AsyncHTTPTransport(uds=str(agent_socket)),
        base_url=AGENT_HOST,
        timeout=httpx.Timeout(900.0, connect=5.0),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await client.aclose()

    app = FastAPI(title="SAF", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def check_token(request: Request, call_next):
        if token is not None and request.url.path != "/health":
            sent = request.headers.get("authorization", "")
            if not hmac.compare_digest(sent.encode(), f"Bearer {token}".encode()):
                audit.write("client.denied", path=request.url.path, reason="bad or missing token")
                return JSONResponse({"error": "missing or wrong bearer token"}, 401)
        return await call_next(request)

    async def forward(method: str, path: str, body: bytes | None = None) -> Response:
        started = time.monotonic()
        try:
            r = await client.request(
                method, path, content=body, headers={"content-type": "application/json"}
            )
        except httpx.HTTPError as e:
            audit.write("client.error", method=method, path=path, error=type(e).__name__)
            return JSONResponse({"error": "the agent is not reachable"}, 502)
        audit.write(
            "client.request",
            method=method,
            path=path,
            status=r.status_code,
            ms=round((time.monotonic() - started) * 1000),
        )
        return Response(r.content, status_code=r.status_code, media_type="application/json")

    @app.get("/health")
    async def health():
        try:
            r = await client.get("/health", timeout=5)
            agent_ok = r.status_code == 200
        except httpx.HTTPError:
            agent_ok = False
        return JSONResponse({"ok": agent_ok, "agent": agent_ok}, 200 if agent_ok else 503)

    @app.post("/v1/sessions")
    async def new_session():
        return await forward("POST", "/sessions")

    @app.post("/v1/sessions/{sid}/messages")
    async def message(sid: str, request: Request):
        if bad := _bad_session(sid):
            return bad
        return await forward("POST", f"/sessions/{sid}/messages", await request.body())

    @app.delete("/v1/sessions/{sid}")
    async def end_session(sid: str):
        if bad := _bad_session(sid):
            return bad
        return await forward("DELETE", f"/sessions/{sid}")

    @app.get("/v1/sessions/{sid}/usage")
    async def usage(sid: str):
        if bad := _bad_session(sid):
            return bad
        return budget.snapshot(sid)

    return app
