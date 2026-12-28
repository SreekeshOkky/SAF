"""Run the gateway for the ``compose`` profile: three listeners in one process.

- the model proxy on a Unix socket shared with the agent (``/llm/...``)
- the egress CONNECT proxy on a second Unix socket shared with the agent
- the client API on TCP, published by Compose on ``gateway.bind:gateway.port``
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import uvicorn

from ..config.models import SAFConfig
from ..outputs import OutputStore
from .app import create_app
from .client import create_client_app
from .egress import EgressProxy
from .tools import SessionState


async def serve_gateway(
    config: SAFConfig,
    llm_socket: Path,
    egress_socket: Path,
    agent_socket: Path,
    host: str = "0.0.0.0",
    port: int = 8080,
) -> None:
    os.umask(0o077)
    for sock in (llm_socket, egress_socket):
        if sock.exists():
            sock.unlink()
    # The client API creates sessions and records approvals; the model and tool
    # endpoints accept only those sessions and run approved tools only as approved.
    state = SessionState(
        enforce=True,
        approval_timeout=config.approvals.timeout,
        idle_timeout=config.session_idle,
    )
    llm_app = create_app(config, state=state)
    audit = llm_app.state.audit
    token = config.gateway.client_token.resolve() if config.gateway.client_token else None
    client_app = create_client_app(
        agent_socket,
        audit,
        llm_app.state.budget,
        token,
        state=state,
        outputs=OutputStore.of(config),
        tracing=llm_app.state.tracing,
    )
    egress = await EgressProxy(config.gateway.egress, audit).serve(egress_socket)
    audit.write(
        "gateway.listen",
        port=port,
        egress_allow=config.gateway.egress.allow,
        client_token=token is not None,
    )

    servers = [
        uvicorn.Server(uvicorn.Config(llm_app, uds=str(llm_socket), log_level="warning")),
        uvicorn.Server(uvicorn.Config(client_app, host=host, port=port, log_level="warning")),
    ]
    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        egress.close()
