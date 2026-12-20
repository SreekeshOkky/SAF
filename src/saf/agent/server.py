"""The agent as a service (``compose`` profile).

Listens on a Unix socket that only the gateway can reach. The gateway is the
front door: clients talk to it, and it passes each turn here. Sessions and
their message history live in this process.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage
from pydantic_core import to_jsonable_python

from ..config.models import SAFConfig
from ..gateway.egress import relay_tcp_to_unix
from .builder import CURRENT_SESSION, build_agent

EGRESS_RELAY_PORT = 3128


class Message(BaseModel):
    prompt: str = Field(min_length=1, max_length=200_000)


@dataclass
class Session:
    history: list[ModelMessage] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def create_app(
    config: SAFConfig,
    gateway_socket: Path,
    executor_socket: Path | None,
    egress_socket: Path | None = None,
    agent: Agent[Any, Any] | None = None,
    max_sessions: int = 1000,
) -> FastAPI:
    agent = agent or build_agent(config, gateway_socket, executor_socket)
    sessions: dict[str, Session] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        relay = None
        if egress_socket is not None:
            relay = await relay_tcp_to_unix("127.0.0.1", EGRESS_RELAY_PORT, egress_socket)
        yield
        if relay is not None:
            relay.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"ok": True, "model": config.model_name, "sessions": len(sessions)}

    @app.post("/sessions")
    async def new_session():
        if len(sessions) >= max_sessions:
            return JSONResponse({"error": "too many open sessions"}, 429)
        sid = uuid.uuid4().hex[:16]
        sessions[sid] = Session()
        return {"session_id": sid}

    @app.delete("/sessions/{sid}")
    async def end_session(sid: str):
        sessions.pop(sid, None)
        return {"ok": True}

    @app.post("/sessions/{sid}/messages")
    async def message(sid: str, body: Message):
        session = sessions.get(sid)
        if session is None:
            return JSONResponse({"error": "unknown session"}, 404)
        async with session.lock:
            CURRENT_SESSION.set(sid)
            try:
                result = await agent.run(body.prompt, message_history=session.history)
            except ModelHTTPError as e:
                if e.status_code == 429 and "saf_budget_exceeded" in str(e.body):
                    return JSONResponse({"error": "the session's budget is used up"}, 429)
                return JSONResponse({"error": f"{type(e).__name__}: {e}"}, 502)
            except Exception as e:  # report the failure; keep the session
                return JSONResponse({"error": f"{type(e).__name__}: {e}"}, 502)
            session.history = result.all_messages()
            usage = result.usage()
        return {
            "output": to_jsonable_python(result.output),
            "usage": {
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "requests": usage.requests,
            },
        }

    return app
