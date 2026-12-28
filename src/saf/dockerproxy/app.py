"""The SAF Docker proxy: the only SAF process with the real Docker socket.

It listens on a Unix socket shared with the executor and forwards only the
requests ``Policy`` allows. A compromised executor can start hardened
sandboxes and nothing else: no privileged containers, no host mounts, no
access to other containers.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..audit import AuditLog
from ..config.models import SAFConfig
from .policy import Denied, Policy
from .stage import Stager

_DROP_HEADERS = {"host", "content-length", "connection", "transfer-encoding", "keep-alive"}


def build_policy(config: SAFConfig, jobs_dir: str) -> Policy:
    sandbox = config.sandbox
    if sandbox is None:
        raise ValueError("the Docker proxy needs a `sandbox:` block in the config")
    runtimes = {"runsc"}
    if sandbox.runtime == "runc" or sandbox.allow_runc or config.profile == "local":
        runtimes.add("runc")
    sources = [] if sandbox.scrub else [str(config.resolve_path(m.src)) for m in sandbox.mounts]
    return Policy(sandbox=sandbox, runtimes=runtimes, jobs_root=jobs_dir, mount_sources=sources)


def create_app(
    config: SAFConfig,
    policy: Policy,
    stage_dir: str,
    docker_socket: str = "/var/run/docker.sock",
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    stager = Stager(policy.jobs_root, stage_dir)
    audit = AuditLog(config.gateway.audit, "docker-proxy", base=config.base_dir)
    client = httpx.AsyncClient(
        transport=transport or httpx.AsyncHTTPTransport(uds=docker_socket),
        base_url="http://docker",
        timeout=httpx.Timeout(None, connect=5.0),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        stager.reset()
        audit.write(
            "docker-proxy.start", image=policy.sandbox.run_image, runtimes=sorted(policy.runtimes)
        )
        yield
        await client.aclose()
        stager.reset()  # leave no root-owned copies behind

    def _staged(body: dict, name: str) -> dict:
        """Point binds from the jobs folder at proxy-owned copies."""
        binds = []
        for i, bind in enumerate(body["HostConfig"].get("Binds") or []):
            src, dst, mode = bind.split(":")
            if stager.owns(src):
                src = stager.stage(name, i, src)
            binds.append(f"{src}:{dst}:{mode}")
        body["HostConfig"]["Binds"] = binds
        return body

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.policy = policy

    @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "DELETE"])
    async def forward(path: str, request: Request):
        path = "/" + path
        params = dict(request.query_params)
        body = await request.body()
        staging: str | None = None  # set once this request starts copying files
        try:
            # Docker reads the first value of a repeated key; the policy would see
            # the last. Refuse repeats so both see the same request.
            if len(request.query_params.multi_items()) != len(params):
                raise Denied("repeated query parameters are not allowed")
            kind = policy.check(request.method, path, params)
            if kind == "create":
                try:
                    parsed = json.loads(body or b"null")
                except json.JSONDecodeError as e:
                    raise Denied("create body is not JSON") from e
                policy.check_create(parsed)
                if stager.exists(params["name"]):
                    raise Denied("a sandbox with this name is already staged")
                staging = params["name"]
                body = json.dumps(_staged(parsed, staging)).encode()
            else:
                # No other call needs a body, and old Docker versions take a HostConfig
                # with `start`, which would replace the one checked at create.
                body = b""
        except Denied as e:
            if staging is not None:  # only what this request copied
                stager.remove(staging)
            audit.write("docker.denied", method=request.method, path=path, reason=str(e))
            return JSONResponse({"message": f"denied by SAF Docker proxy: {e}"}, 403)

        headers = {k: v for k, v in request.headers.items() if k.lower() not in _DROP_HEADERS}
        upstream = client.build_request(
            request.method, path, params=params, headers=headers, content=body
        )
        response = await client.send(upstream, stream=True)

        if kind in ("create", "delete", "kill", "start"):
            await response.aread()
            await response.aclose()
            if kind == "create":
                if response.status_code == 201:
                    policy.remember(response.json()["Id"], params["name"])
                else:
                    stager.remove(params["name"])
            if kind == "delete" and response.status_code in (204, 404):
                cid = path.rsplit("/", 1)[-1]
                for name in policy.names_for(cid):
                    stager.remove(name)
                policy.forget(cid)
            if kind != "start":
                audit.write(f"docker.{kind}", path=path, status=response.status_code)
            out = {k: v for k, v in response.headers.items() if k.lower() not in _DROP_HEADERS}
            return Response(response.content, status_code=response.status_code, headers=out)

        async def relay() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            finally:
                await response.aclose()

        out = {k: v for k, v in response.headers.items() if k.lower() not in _DROP_HEADERS}
        return StreamingResponse(relay(), status_code=response.status_code, headers=out)

    return app
