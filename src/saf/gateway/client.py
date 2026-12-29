"""The gateway's client API (``compose`` profile): the stack's only front door.

Clients create a session and send messages. The gateway checks the client
token, passes each turn to the agent over its Unix socket, and logs it. The
agent never listens on a network.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from ..audit import AuditLog
from ..outputs import OutputStore
from ..streaming import TURN_TIMEOUT, Emit, ask_agent, no_reply, respond
from ..tracing import GatewayTracing, TraceContext, traced_turn
from .tools import SessionState
from .usage import Budget

AGENT_HOST = "http://saf-agent"
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _bad_session(sid: str) -> JSONResponse | None:
    return None if _SESSION_ID.match(sid) else JSONResponse({"error": "bad session id"}, 400)


def _host_name(netloc: str) -> str:
    """``localhost:8080`` -> ``localhost``, ``[::1]:8080`` -> ``::1``."""
    if netloc.startswith("["):
        return netloc[1:].partition("]")[0].lower()
    return netloc.partition(":")[0].lower().rstrip(".")


def browser_refusal(host: str, origin: str | None) -> str | None:
    """Why a request without a client token must not be served, or ``None``.

    Without a token, a web page open in a browser on this machine could use the API.
    A page can point its own domain name at 127.0.0.1 (DNS rebinding), so only
    ``localhost`` and plain IP addresses are served: a page cannot rebind those. A page
    on another site sends its own ``Origin``, so that must match the host.
    """
    name = _host_name(host)
    if name != "localhost":
        try:
            ipaddress.ip_address(name)
        except ValueError:
            return "without gateway.client_token, use localhost or an IP address as the host"
    if origin is not None and origin.lower() not in (
        f"http://{host.lower()}",
        f"https://{host.lower()}",
    ):
        return "without gateway.client_token, requests from other web sites are refused"
    return None


def create_client_app(
    agent_socket: Path,
    audit: AuditLog,
    budget: Budget,
    token: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    state: SessionState | None = None,
    outputs: OutputStore | None = None,
    tracing: GatewayTracing | None = None,
) -> FastAPI:
    state = state or SessionState()
    client = httpx.AsyncClient(
        transport=transport or httpx.AsyncHTTPTransport(uds=str(agent_socket)),
        base_url=AGENT_HOST,
        timeout=httpx.Timeout(TURN_TIMEOUT, connect=5.0),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await client.aclose()

    app = FastAPI(title="SAF", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    if tracing is not None:
        app.add_middleware(TraceContext)

    @app.middleware("http")
    async def check_token(request: Request, call_next):
        if token is not None and request.url.path != "/health":
            sent = request.headers.get("authorization", "")
            if not hmac.compare_digest(sent.encode(), f"Bearer {token}".encode()):
                audit.write("client.denied", path=request.url.path, reason="bad or missing token")
                return JSONResponse({"error": "missing or wrong bearer token"}, 401)
        if token is None and request.url.path != "/health":
            refused = browser_refusal(
                request.headers.get("host", ""), request.headers.get("origin")
            )
            if refused:
                audit.write("client.denied", path=request.url.path, reason=refused)
                return JSONResponse({"error": refused}, 403)
        return await call_next(request)

    async def forward(
        method: str, path: str, body: bytes = b"", emit: Emit | None = None
    ) -> Response:
        started = time.monotonic()
        try:
            if method == "POST":
                status, data = await ask_agent(client, path, body, emit)
            else:
                r = await client.request(method, path)
                status, data = r.status_code, r.json()
        except ValueError:
            status, data = 502, {"error": "the agent's reply was not JSON"}
        except httpx.HTTPError as e:
            audit.write("client.error", method=method, path=path, error=type(e).__name__)
            return JSONResponse({"error": no_reply(e, "the agent is not reachable")}, 502)
        audit.write(
            "client.request",
            method=method,
            path=path,
            status=status,
            ms=round((time.monotonic() - started) * 1000),
        )
        return JSONResponse(data, status)

    @app.get("/health")
    async def health():
        try:
            r = await client.get("/health", timeout=5)
            agent_ok = r.status_code == 200
        except httpx.HTTPError:
            agent_ok = False
        return JSONResponse({"ok": agent_ok, "agent": agent_ok}, 200 if agent_ok else 503)

    def _record(sid: str, response: Response) -> Response:
        """Note the approvals the agent asks for, so only those can be approved."""
        if response.status_code == 404:  # the agent no longer has this session
            state.end(sid)
        if response.status_code != 200:
            return response
        try:
            data = json.loads(response.body)
        except ValueError:
            return response
        if isinstance(data, dict) and data.get("status") == "needs_approval":
            state.expect(sid, [c for c in data.get("approvals") or [] if isinstance(c, dict)])
        else:
            state.drop(sid)
        return response

    def _with_files(sid: str, response: Response, before: list[dict[str, Any]]) -> Response:
        """Add the files this step's sandboxes left, read from the folder, not from the agent.
        A step that failed may have left some too."""
        if outputs is None:
            return response
        try:
            data = json.loads(response.body)
        except ValueError:
            return response
        if not isinstance(data, dict):
            return response
        files = outputs.new_since(sid, before)
        if response.status_code != 200 and not files and "files" not in data:
            return response
        return JSONResponse({**data, "files": files}, response.status_code)

    @app.post("/v1/sessions")
    async def new_session():
        response = await forward("POST", "/sessions")
        if response.status_code == 200:
            try:
                sid = json.loads(response.body)["session_id"]
            except (ValueError, KeyError, TypeError):
                return JSONResponse({"error": "the agent gave no session id"}, 502)
            if _bad_session(str(sid)):
                return JSONResponse({"error": "the agent gave a bad session id"}, 502)
            state.add(str(sid))
        return response

    async def _gone(sid: str) -> Response | None:
        """Refuse a session the gateway forgot (idle, or from before a restart). Its model
        calls would be refused, so the agent forgets it as well."""
        if state.known(sid):
            return None
        await forward("DELETE", f"/sessions/{sid}")
        return JSONResponse({"error": "unknown session"}, 404)

    @app.post("/v1/sessions/{sid}/messages")
    async def message(sid: str, request: Request):
        if bad := _bad_session(sid):
            return bad
        if gone := await _gone(sid):
            return gone
        body = await request.body()

        async def step(emit: Emit | None) -> Response:
            before = outputs.list(sid) if outputs else []
            response = await forward("POST", f"/sessions/{sid}/messages", body, emit)
            return _with_files(sid, _record(sid, response), before)

        return await respond(
            request, lambda emit: traced_turn(tracing, sid, "message", lambda: step(emit))
        )

    @app.post("/v1/sessions/{sid}/approvals")
    async def approve(sid: str, request: Request):
        """Body: ``{"decisions": {"<call id>": true | false}}``. The gateway records each
        decision before the agent sees it; an approved gateway tool then runs once, for
        exactly the arguments shown."""
        if bad := _bad_session(sid):
            return bad
        try:
            decisions = (await request.json())["decisions"]
            assert isinstance(decisions, dict) and decisions
            decisions = {str(k): bool(v) for k, v in decisions.items()}
        except (ValueError, KeyError, TypeError, AssertionError):
            return JSONResponse({"error": 'body must be {"decisions": {"<call id>": true}}'}, 400)
        if gone := await _gone(sid):
            return gone
        refused = state.decide(sid, decisions)
        if refused:
            return JSONResponse({"error": refused}, 409)
        audit.write(
            "approval.decided",
            session=sid,
            approved=sorted(k for k, v in decisions.items() if v),
            denied=sorted(k for k, v in decisions.items() if not v),
        )
        body = json.dumps({"decisions": decisions}).encode()

        async def step(emit: Emit | None) -> Response:
            before = outputs.list(sid) if outputs else []
            response = await forward("POST", f"/sessions/{sid}/approvals", body, emit)
            if response.status_code not in (200, 409):
                # The resumed run failed and the agent rolled the turn back, so these
                # approvals can't be used any more; the client sends the prompt again.
                state.drop(sid)
            return _with_files(sid, _record(sid, response), before)

        return await respond(
            request, lambda emit: traced_turn(tracing, sid, "approvals", lambda: step(emit))
        )

    @app.get("/v1/sessions/{sid}/files")
    async def list_files(sid: str):
        if bad := _bad_session(sid):
            return bad
        if outputs is None or not state.known(sid):
            return JSONResponse({"error": "unknown session, or sandbox.files is off"}, 404)
        return outputs.list(sid)

    @app.get("/v1/sessions/{sid}/files/{path:path}")
    async def get_file(sid: str, path: str):
        if bad := _bad_session(sid):
            return bad
        if outputs is None or not state.known(sid):
            return JSONResponse({"error": "unknown session, or sandbox.files is off"}, 404)
        response = outputs.download(sid, path)
        audit.write("client.file", session=sid, path=path[:300], status=response.status_code)
        return response

    @app.delete("/v1/sessions/{sid}")
    async def end_session(sid: str):
        if bad := _bad_session(sid):
            return bad
        state.end(sid)
        return await forward("DELETE", f"/sessions/{sid}")

    @app.get("/v1/sessions/{sid}/usage")
    async def usage(sid: str):
        if bad := _bad_session(sid):
            return bad
        return budget.snapshot(sid)

    return app
