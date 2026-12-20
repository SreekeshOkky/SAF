"""Docker Engine API backend, used by the ``compose`` profile.

The executor container has no Docker CLI and no Docker socket. It talks to the
SAF Docker proxy over a Unix socket; the proxy checks each request and forwards
only the calls a sandbox run needs.
"""

from __future__ import annotations

import asyncio
import struct
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx

from ..config.models import SandboxConfig
from .base import RunResult, StagedMount
from .docker import SandboxUnavailable, choose_runtime
from .spec import SANDBOX_NAME_PREFIX, create_body

DOCKER_HOST = "http://docker"


def split_image(image: str) -> tuple[str, str]:
    """``python:3.12-slim`` -> (``python``, ``3.12-slim``).

    Digests and registries with ports work too.
    """
    if "@" in image:
        return image, ""
    name, _, tag = image.rpartition(":")
    if not name or "/" in tag:
        return image, "latest"
    return name, tag


def demux(raw: bytes, limit: int) -> tuple[str, str, bool, bool]:
    """Split Docker's multiplexed log stream into capped stdout and stderr."""
    out, err = bytearray(), bytearray()
    cut = {1: False, 2: False}
    pos = 0
    while pos + 8 <= len(raw):
        stream, size = raw[pos], struct.unpack(">I", raw[pos + 4 : pos + 8])[0]
        payload = raw[pos + 8 : pos + 8 + size]
        pos += 8 + size
        target = out if stream == 1 else err
        key = 1 if stream == 1 else 2
        room = limit - len(target)
        if room > 0:
            target.extend(payload[:room])
        if len(payload) > room:
            cut[key] = True
    return out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), cut[1], cut[2]


class DockerEngineBackend:
    name = "docker"

    def __init__(self, config: SandboxConfig, socket: str | Path, profile: str = "compose"):
        self.config = config
        self.profile = profile
        self.socket = str(socket)
        self.runtime: str | None = None

    def _client(self, timeout: float = 30.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=self.socket),
            base_url=DOCKER_HOST,
            timeout=httpx.Timeout(timeout, connect=5.0),
        )

    async def prepare(self) -> None:
        async with self._client() as client:
            try:
                info = await client.get("/info")
            except httpx.HTTPError as e:
                raise SandboxUnavailable(f"cannot reach Docker at {self.socket}: {e}") from e
            if info.status_code != 200:
                raise SandboxUnavailable(f"Docker /info failed: {info.text}")
            runtimes = sorted((info.json().get("Runtimes") or {}).keys())
            self.runtime = choose_runtime(self.config, runtimes, self.profile)

            image = self.config.image
            found = await client.get(f"/images/{quote(image, safe='')}/json")
            if found.status_code == 404:
                name, tag = split_image(image)
                params = {"fromImage": name, **({"tag": tag} if tag else {})}
                async with client.stream(
                    "POST", "/images/create", params=params, timeout=600
                ) as pull:
                    async for _ in pull.aiter_bytes():
                        pass
                    if pull.status_code != 200:
                        raise SandboxUnavailable(f"cannot pull sandbox image {image}")
                found = await client.get(f"/images/{quote(image, safe='')}/json")
            if found.status_code != 200:
                raise SandboxUnavailable(f"sandbox image {image} is not available: {found.text}")

    async def run(self, script_dir: Path, mounts: list[StagedMount]) -> RunResult:
        if self.runtime is None:
            await self.prepare()
        assert self.runtime is not None
        lim = self.config.limits
        name = f"{SANDBOX_NAME_PREFIX}{uuid.uuid4().hex[:12]}"
        body = create_body(self.config, self.runtime, script_dir, mounts)
        started = time.monotonic()
        async with self._client(timeout=lim.timeout + 30) as client:
            created = await client.post("/containers/create", params={"name": name}, json=body)
            if created.status_code != 201:
                raise SandboxUnavailable(f"cannot create sandbox: {created.text}")
            cid = created.json()["Id"]
            try:
                r = await client.post(f"/containers/{cid}/start")
                if r.status_code not in (204, 304):
                    raise SandboxUnavailable(f"cannot start sandbox: {r.text}")
                timed_out = False
                try:
                    waited = await asyncio.wait_for(
                        client.post(f"/containers/{cid}/wait"), timeout=lim.timeout + 15
                    )
                    exit_code = int(waited.json().get("StatusCode", -1))
                except (TimeoutError, httpx.TimeoutException):
                    timed_out = True
                    await client.post(f"/containers/{cid}/kill")
                    exit_code = -1
                logs = await client.get(
                    f"/containers/{cid}/logs", params={"stdout": "1", "stderr": "1"}
                )
                out, err, out_cut, err_cut = demux(logs.content, lim.output)
            finally:
                await client.delete(f"/containers/{cid}", params={"force": "1"})
        return RunResult(
            exit_code=exit_code,
            stdout=out,
            stderr=err,
            stdout_truncated=out_cut,
            stderr_truncated=err_cut,
            timed_out=timed_out or exit_code == 124,
            duration_ms=round((time.monotonic() - started) * 1000),
        )

    def describe(self) -> dict[str, object]:
        return {
            "backend": "docker-engine",
            "runtime": self.runtime,
            "image": self.config.image,
            "network": "none",
            "memory": self.config.limits.memory,
            "pids": self.config.limits.pids,
            "timeout_s": self.config.limits.timeout,
        }
