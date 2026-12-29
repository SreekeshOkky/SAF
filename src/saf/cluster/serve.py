"""Entry points for the three kinds of cluster node."""

from __future__ import annotations

import asyncio
import hmac
import os
import socket
from pathlib import Path

import uvicorn
from redis.asyncio import Redis

from ..agent.link import Link
from ..config.models import SAFConfig
from ..gateway.app import create_app
from ..gateway.egress import EgressProxy
from ..outputs import OutputStore
from .bus import JobBus, Worker
from .client import create_cluster_client_app
from .store import RedisBudget, RedisState

CLIENT_PORT = 8080
INTERNAL_PORT = 8081
EGRESS_PORT = 3128
AGENT_PORT = 8090
ALIVE_FILE = "/tmp/saf-worker-alive"


def _node_token(config: SAFConfig) -> str:
    if config.cluster.node_token is None:
        raise RuntimeError("cluster.node_token is required on cluster nodes")
    return config.cluster.node_token.resolve()


def _redis(url_ref) -> Redis:
    if url_ref is None:
        raise RuntimeError("bus.url is required on cluster nodes")
    return Redis.from_url(
        url_ref.resolve(), socket_timeout=30, socket_keepalive=True, health_check_interval=30
    )


async def serve_gateway_node(config: SAFConfig, agent_url: str, host: str = "0.0.0.0") -> None:
    node_token = _node_token(config)
    # Agents share a network with the gateways, so the client API (which records
    # approvals) must not be open to them: it always needs its own token.
    if config.gateway.client_token is None:
        raise RuntimeError("gateway.client_token is required on cluster gateway nodes")
    token = config.gateway.client_token.resolve()
    if hmac.compare_digest(token.encode(), node_token.encode()):
        raise RuntimeError("gateway.client_token must differ from cluster.node_token")
    redis = _redis(config.bus.url)
    prefix = config.bus.prefix
    state = RedisState(
        redis,
        prefix,
        approval_timeout=config.approvals.timeout,
        idle_timeout=config.session_idle,
    )
    budget = RedisBudget(redis, config.gateway.budgets, prefix)
    internal = create_app(
        config, state=state, budget=budget, bus=JobBus(redis, prefix), node_token=node_token
    )
    audit = internal.state.audit
    public = create_cluster_client_app(
        state,
        budget,
        audit,
        agent_url,
        node_token,
        token,
        outputs=OutputStore.of(config),
        tracing=internal.state.tracing,
    )
    egress = None
    if config.gateway.egress.allow:
        egress = await EgressProxy(config.gateway.egress, audit, token=node_token).serve_tcp(
            host, EGRESS_PORT
        )
    audit.write(
        "gateway.listen",
        node=socket.gethostname(),
        port=CLIENT_PORT,
        egress_allow=config.gateway.egress.allow,
        client_token=token is not None,
    )
    servers = [
        uvicorn.Server(
            uvicorn.Config(internal, host=host, port=INTERNAL_PORT, log_level="warning")
        ),
        uvicorn.Server(uvicorn.Config(public, host=host, port=CLIENT_PORT, log_level="warning")),
    ]
    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        if egress is not None:
            egress.close()
        await redis.aclose()


def serve_agent_node(
    config: SAFConfig, gateway_url: str, egress_url: str | None = None, host: str = "0.0.0.0"
) -> None:
    from urllib.parse import urlsplit

    from .agent import create_agent_node

    os.umask(0o077)
    node_token = _node_token(config)
    if egress_url:
        # Code in the agent that fetches the web goes through the gateway's
        # allowlist, which wants the node token as proxy credentials.
        parts = urlsplit(egress_url)
        proxy = f"{parts.scheme}://saf:{node_token}@{parts.netloc}"
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            os.environ[name] = proxy
        no_proxy = urlsplit(gateway_url).hostname or ""
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = no_proxy
    app = create_agent_node(config, Link(url=gateway_url, token=node_token), node_token)
    uvicorn.run(app, host=host, port=AGENT_PORT, log_level="warning")


async def serve_executor_worker(
    config: SAFConfig,
    docker_socket: str | None,
    jobs_dir: str,
    concurrency: int = 2,
    kubernetes_namespace: str | None = None,
    runtime_class: str = "gvisor",
) -> None:
    from ..executor import Executor
    from ..executor.app import Job

    assert config.sandbox is not None
    redis = _redis(config.bus.executor_url or config.bus.url)
    backend = None
    if kubernetes_namespace:
        from ..sandbox.kubernetes import KubernetesBackend

        backend = KubernetesBackend(config.sandbox, kubernetes_namespace, runtime_class)
    executor = Executor(
        config,
        backend=backend,
        docker_socket=docker_socket,
        jobs_dir=jobs_dir,
        concurrency=concurrency,
    )
    await executor.prepare()

    node = socket.gethostname()

    async def run(job: dict) -> dict:
        executor.audit.write(
            "worker.job", node=node, job=job.get("job_id"), session=job.get("session_id")
        )
        return await executor.run(Job(code=job["code"], session_id=job.get("session_id")))

    worker = Worker(
        redis,
        run,
        consumer=node,
        prefix=config.bus.prefix,
        concurrency=concurrency,
        claim_idle=config.cluster.job_grace,
    )

    async def heartbeat() -> None:
        while True:
            try:
                await redis.ping()
                Path(ALIVE_FILE).touch()
            except Exception:  # noqa: BLE001 - the health check notices
                pass
            await asyncio.sleep(5)

    beat = asyncio.create_task(heartbeat())
    try:
        await worker.serve()
    finally:
        beat.cancel()
        await redis.aclose()
