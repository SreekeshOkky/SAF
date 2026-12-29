"""The client API on a cluster gateway node.

Same routes as the ``compose`` client API. Sessions, their message history,
pending approvals and budgets live in Redis, and each turn goes to any agent
node with the history attached, so any gateway node can serve any session and
agent nodes keep nothing between requests.
"""

from __future__ import annotations

import hmac
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.exceptions import LockError

from ..agent.link import NODE_TOKEN_HEADER
from ..audit import AuditLog
from ..gateway.client import _bad_session
from ..outputs import OutputStore
from ..streaming import TURN_TIMEOUT, Emit, ask_agent, no_reply, respond
from ..tracing import GatewayTracing, TraceContext, traced_turn
from .store import RedisBudget, RedisState

LOCK_SLACK = 120.0


def create_cluster_client_app(
    state: RedisState,
    budget: RedisBudget,
    audit: AuditLog,
    agent_url: str,
    node_token: str,
    token: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    outputs: OutputStore | None = None,
    tracing: GatewayTracing | None = None,
) -> FastAPI:
    agents = httpx.AsyncClient(
        transport=transport,
        base_url=agent_url,
        headers={NODE_TOKEN_HEADER: node_token},
        timeout=httpx.Timeout(TURN_TIMEOUT, connect=5.0),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await agents.aclose()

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
        return await call_next(request)

    async def turn(
        sid: str, body: dict[str, Any], emit: Emit | None
    ) -> JSONResponse | dict[str, Any]:
        step = "message" if "prompt" in body else "approvals"
        return await traced_turn(tracing, sid, step, lambda: run_turn(sid, body, emit))

    async def run_turn(
        sid: str, body: dict[str, Any], emit: Emit | None
    ) -> JSONResponse | dict[str, Any]:
        """Run one step of a session's turn on some agent node, under the session lock."""
        if not await state.known(sid):
            return JSONResponse({"error": "unknown session"}, 404)
        started = time.monotonic()
        # Outlives the agent request, so a slow turn still holds the lock when it saves.
        lock = state.lock(sid, TURN_TIMEOUT + LOCK_SLACK)
        if not await lock.acquire():
            return JSONResponse({"error": "this session is busy with another turn"}, 409)
        try:
            history, pending, start = await state.load(sid)
            # Calls nobody answered in time. Nothing else can end that turn, so a new
            # prompt drops it.
            expired = "prompt" in body and bool(pending) and not await state.waiting(sid)
            if "prompt" in body and pending and not expired:
                return JSONResponse({"error": "answer the pending approvals first"}, 409)
            if "decisions" in body:
                refused = await state.decide(sid, body["decisions"])
                if refused:
                    return JSONResponse({"error": refused}, 409)

            async def roll_back() -> None:
                # The history and pending calls stay as they were. Put the pending
                # calls back to waiting, so the person can decide again (or the
                # session would refuse both a new prompt and new decisions).
                if pending and not expired:
                    await state.expect(sid, pending)
                else:
                    await state.drop(sid)

            payload = {
                **body,
                "session_id": sid,
                "history": history.decode(),
                "pending": pending,
                "start": start,
                "expired": expired,
            }
            before = outputs.list(sid) if outputs else []

            def failed(data: Any, status: int) -> JSONResponse:
                """Runs from before the failure may have left files; name them here, as no
                later reply will."""
                if outputs is not None and isinstance(data, dict):
                    data = {**data, "files": outputs.new_since(sid, before)}
                return JSONResponse(data, status)

            try:
                status, data = await ask_agent(agents, "/turn", json.dumps(payload).encode(), emit)
            except httpx.HTTPError as e:
                await roll_back()
                audit.write("client.error", session=sid, error=type(e).__name__)
                return failed({"error": no_reply(e, "no agent node is reachable")}, 502)
            if status != 200:
                await roll_back()
                audit.write("client.request", session=sid, status=status)
                return failed(data, status)
            try:
                reply, new_history = data["reply"], data["history"]
                new_pending = data.get("pending") or []
                new_start = int(data.get("start") or 0)
                assert isinstance(reply, dict) and isinstance(new_history, str)
                assert isinstance(new_pending, list)
            except (KeyError, TypeError, ValueError, AssertionError):
                await roll_back()
                audit.write("client.error", session=sid, error="bad agent reply")
                return failed({"error": "the agent node sent a malformed reply"}, 502)
            await state.save(sid, new_history.encode(), new_pending, new_start)
            if reply.get("status") == "needs_approval":
                await state.expect(sid, new_pending)
            else:
                await state.drop(sid)
        finally:
            try:
                await lock.release()
            except LockError:
                # Expired: the turn took longer than the lock. Its result is saved.
                audit.write("client.lock_expired", session=sid)
        audit.write(
            "client.request",
            session=sid,
            status=200,
            step=reply.get("status"),
            ms=round((time.monotonic() - started) * 1000),
        )
        if outputs is not None:  # from the folder, not from the agent
            reply["files"] = outputs.new_since(sid, before)
        return reply

    @app.get("/health")
    async def health():
        try:
            await state.r.ping()
            r = await agents.get("/health", timeout=5)
            ok = r.status_code == 200
        except Exception:  # noqa: BLE001 - health is a yes or no
            ok = False
        return JSONResponse({"ok": ok}, 200 if ok else 503)

    @app.post("/v1/sessions")
    async def new_session():
        sid = uuid.uuid4().hex[:16]
        await state.add(sid)
        await state.save(sid, b"[]", [])
        audit.write("client.session", session=sid)
        return {"session_id": sid}

    @app.post("/v1/sessions/{sid}/messages")
    async def message(sid: str, request: Request):
        if bad := _bad_session(sid):
            return bad
        try:
            prompt = (await request.json())["prompt"]
            assert isinstance(prompt, str) and 0 < len(prompt) <= 200_000
        except (ValueError, KeyError, TypeError, AssertionError):
            return JSONResponse({"error": 'body must be {"prompt": "..."}'}, 400)
        return await respond(request, lambda emit: turn(sid, {"prompt": prompt}, emit))

    @app.post("/v1/sessions/{sid}/approvals")
    async def approve(sid: str, request: Request):
        if bad := _bad_session(sid):
            return bad
        try:
            decisions = (await request.json())["decisions"]
            assert isinstance(decisions, dict) and decisions
            decisions = {str(k): bool(v) for k, v in decisions.items()}
        except (ValueError, KeyError, TypeError, AssertionError):
            return JSONResponse({"error": 'body must be {"decisions": {"<call id>": true}}'}, 400)
        audit.write(
            "approval.decided",
            session=sid,
            approved=sorted(k for k, v in decisions.items() if v),
            denied=sorted(k for k, v in decisions.items() if not v),
        )
        return await respond(request, lambda emit: turn(sid, {"decisions": decisions}, emit))

    @app.get("/v1/sessions/{sid}/files")
    async def list_files(sid: str):
        if bad := _bad_session(sid):
            return bad
        if outputs is None or not await state.known(sid):
            return JSONResponse({"error": "unknown session, or sandbox.files is off"}, 404)
        return outputs.list(sid)

    @app.get("/v1/sessions/{sid}/files/{path:path}")
    async def get_file(sid: str, path: str):
        if bad := _bad_session(sid):
            return bad
        if outputs is None or not await state.known(sid):
            return JSONResponse({"error": "unknown session, or sandbox.files is off"}, 404)
        response = outputs.download(sid, path)
        audit.write("client.file", session=sid, path=path[:300], status=response.status_code)
        return response

    @app.delete("/v1/sessions/{sid}")
    async def end_session(sid: str):
        if bad := _bad_session(sid):
            return bad
        await state.end(sid)
        return {"ok": True}

    @app.get("/v1/sessions/{sid}/usage")
    async def usage(sid: str):
        if bad := _bad_session(sid):
            return bad
        return await budget.snapshot(sid)

    return app
