"""An agent node in the ``cluster`` profile: stateless, on an internal network.

Each ``POST /turn`` carries the session's message history and any pending
approvals (kept in Redis by the gateways) and returns the new history. The
node reaches only the gateways, with the node token, and holds no keys and no
Redis credentials.
"""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessagesTypeAdapter

from ..agent import turns
from ..agent.builder import CURRENT_SESSION, build_agent
from ..agent.link import NODE_TOKEN_HEADER, Link
from ..config.models import SAFConfig
from ..streaming import Emit, respond
from ..tracing import TraceContext, close_agent


class TurnRequest(BaseModel):
    session_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    history: str = "[]"
    pending: list[dict[str, Any]] = Field(default_factory=list)
    start: int = Field(default=0, ge=0)
    """Length of the history before the paused turn's prompt."""
    expired: bool = False
    """The pending approvals expired: drop the paused turn before the prompt."""
    prompt: str | None = Field(default=None, max_length=200_000)
    decisions: dict[str, bool] | None = None


def create_agent_node(
    config: SAFConfig, gateway: Link, node_token: str, agent: Agent[Any, Any] | None = None
) -> FastAPI:
    agent = agent or build_agent(config, gateway, gateway if config.run_python_enabled else None)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        close_agent()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def check_node(request: Request, call_next):
        sent = request.headers.get(NODE_TOKEN_HEADER, "")
        if request.url.path != "/health" and not hmac.compare_digest(
            sent.encode(), node_token.encode()
        ):
            return JSONResponse({"error": "missing or wrong node token"}, 401)
        return await call_next(request)

    if config.tracing is not None:
        app.add_middleware(TraceContext)

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"ok": True, "model": config.model_name}

    @app.post("/turn")
    async def turn(body: TurnRequest, request: Request):
        return await respond(request, lambda emit: run(body, emit))

    async def run(body: TurnRequest, emit: Emit | None):
        if (body.prompt is None) == (body.decisions is None):
            return JSONResponse({"error": "send a prompt or decisions"}, 400)
        try:
            history = ModelMessagesTypeAdapter.validate_json(body.history)
        except ValueError:
            return JSONResponse({"error": "history is not valid"}, 400)
        CURRENT_SESSION.set(body.session_id)
        t = turns.Turn(history=list(history), pending=body.pending, start=body.start)
        if body.expired:
            t.roll_back()
        try:
            if body.prompt is not None:
                reply = await turns.send(agent, t, body.prompt, emit=emit)
            else:
                reply = await turns.answer(agent, t, body.decisions or {}, emit)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 409)
        except ModelHTTPError as e:
            if e.status_code == 429 and "saf_budget_exceeded" in str(e.body):
                return JSONResponse({"error": "the session's budget is used up"}, 429)
            return JSONResponse({"error": turns.explain(e)}, 502)
        except Exception as e:  # noqa: BLE001 - report, the gateway keeps the old history
            return JSONResponse({"error": turns.explain(e)}, 502)
        return {
            "reply": reply,
            "history": ModelMessagesTypeAdapter.dump_json(t.history).decode(),
            "pending": t.pending,
            "start": t.start,
        }

    return app
