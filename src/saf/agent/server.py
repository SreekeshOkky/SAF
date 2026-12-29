"""The agent as a service (``compose`` profile).

Listens on a Unix socket that only the gateway can reach. The gateway is the
front door: clients talk to it, and it passes each turn here. Sessions and
their message history live in this process.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError

from ..config.models import SAFConfig
from ..gateway.egress import relay_tcp_to_unix
from ..streaming import respond
from ..tracing import TraceContext, close_agent
from . import turns
from .builder import CURRENT_SESSION, build_agent

EGRESS_RELAY_PORT = 3128


class Message(BaseModel):
    prompt: str = Field(min_length=1, max_length=200_000)


class Decisions(BaseModel):
    decisions: dict[str, bool] = Field(min_length=1, max_length=100)


@dataclass
class Session:
    turn: turns.Turn = field(default_factory=turns.Turn)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)


def create_app(
    config: SAFConfig,
    gateway_socket: Path,
    executor_socket: Path | None,
    egress_socket: Path | None = None,
    agent: Agent[Any, Any] | None = None,
    max_sessions: int = 1000,
    idle_timeout: float | None = None,
) -> FastAPI:
    agent = agent or build_agent(config, gateway_socket, executor_socket)
    wait = config.approvals.timeout
    idle_timeout = config.session_idle if idle_timeout is None else idle_timeout
    sessions: dict[str, Session] = {}

    def evict() -> None:
        """Drop sessions idle for ``idle_timeout``; if still full, the least recently used
        idle one. A client that never ends its sessions cannot lock others out."""
        now = time.monotonic()
        for sid, s in list(sessions.items()):
            if not s.lock.locked() and now - s.last_used > idle_timeout:
                del sessions[sid]
        if len(sessions) >= max_sessions:
            idle = [(s.last_used, sid) for sid, s in sessions.items() if not s.lock.locked()]
            if idle:
                del sessions[min(idle)[1]]

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        relay = None
        if egress_socket is not None:
            relay = await relay_tcp_to_unix("127.0.0.1", EGRESS_RELAY_PORT, egress_socket)
        yield
        if relay is not None:
            relay.close()
        close_agent()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    if config.tracing is not None:
        app.add_middleware(TraceContext)

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"ok": True, "model": config.model_name, "sessions": len(sessions)}

    @app.post("/sessions")
    async def new_session():
        evict()
        if len(sessions) >= max_sessions:
            return JSONResponse({"error": "too many open sessions"}, 429)
        sid = uuid.uuid4().hex[:16]
        sessions[sid] = Session()
        return {"session_id": sid}

    @app.delete("/sessions/{sid}")
    async def end_session(sid: str):
        sessions.pop(sid, None)
        return {"ok": True}

    async def run_turn(sid: str, step) -> JSONResponse | dict:
        session = sessions.get(sid)
        if session is None:
            return JSONResponse({"error": "unknown session"}, 404)
        async with session.lock:
            session.last_used = time.monotonic()
            CURRENT_SESSION.set(sid)
            try:
                reply = await step(session.turn)
            except turns.TurnStateError as e:  # a pending approval, or answers that don't match
                return JSONResponse({"error": str(e)}, 409)
            except ModelHTTPError as e:
                if e.status_code == 429 and "saf_budget_exceeded" in str(e.body):
                    return JSONResponse({"error": "the session's budget is used up"}, 429)
                return JSONResponse({"error": turns.explain(e)}, 502)
            except Exception as e:  # report the failure; keep the session
                return JSONResponse({"error": turns.explain(e)}, 502)
            session.last_used = time.monotonic()
        return reply

    @app.post("/sessions/{sid}/messages")
    async def message(sid: str, body: Message, request: Request):
        return await respond(
            request,
            lambda emit: run_turn(
                sid, lambda turn: turns.send(agent, turn, body.prompt, wait, emit)
            ),
        )

    @app.post("/sessions/{sid}/approvals")
    async def approvals(sid: str, body: Decisions, request: Request):
        return await respond(
            request,
            lambda emit: run_turn(
                sid, lambda turn: turns.answer(agent, turn, body.decisions, emit)
            ),
        )

    return app
