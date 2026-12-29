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
from .docker import MISSING_PACKAGES_IMAGE, SandboxUnavailable, choose_runtime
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


class Demux:
    """Splits Docker's multiplexed output into stdout and stderr as it arrives, keeping
    the first ``limit`` bytes of each."""

    def __init__(self, limit: int):
        self.limit = limit
        self.kept = {1: bytearray(), 2: bytearray()}
        self.cut = {1: False, 2: False}
        self._head = b""  # part of an 8-byte frame header
        self._key = 1
        self._left = 0  # bytes of the current frame still to come

    def feed(self, data: bytes) -> None:
        while data:
            if self._left == 0:
                need = 8 - len(self._head)
                self._head, data = self._head + data[:need], data[need:]
                if len(self._head) < 8:
                    return
                self._key = 1 if self._head[0] == 1 else 2
                self._left = struct.unpack(">I", self._head[4:])[0]
                self._head = b""
                continue
            payload, data = data[: self._left], data[self._left :]
            self._left -= len(payload)
            kept = self.kept[self._key]
            room = self.limit - len(kept)
            kept.extend(payload[:room])
            if len(payload) > room:
                self.cut[self._key] = True

    def text(self, key: int) -> str:
        return self.kept[key].decode("utf-8", "replace")


async def _pump(attached: httpx.Response, output: Demux) -> None:
    async for chunk in attached.aiter_raw():
        output.feed(chunk)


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

            image = self.config.run_image
            found = await client.get(f"/images/{quote(image, safe='')}/json")
            if found.status_code == 404 and self.config.packages:
                raise SandboxUnavailable(MISSING_PACKAGES_IMAGE)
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
            output = Demux(lim.output)
            try:
                # Attached before the start, so nothing is missed. The container's log is no
                # substitute: it is capped, and drops its oldest lines when it is full.
                async with client.stream(
                    "POST",
                    f"/containers/{cid}/attach",
                    params={"stream": "1", "stdout": "1", "stderr": "1"},
                ) as attached:
                    if attached.status_code != 200:
                        await attached.aread()
                        raise SandboxUnavailable(f"cannot attach to sandbox: {attached.text}")
                    reader = asyncio.create_task(_pump(attached, output))
                    try:
                        exit_code, timed_out = await self._start_and_wait(client, cid)
                        try:  # the stream ends with the container
                            await asyncio.wait_for(reader, timeout=10)
                        except (TimeoutError, httpx.HTTPError):
                            output.cut[1] = output.cut[2] = True  # some may be missing
                    finally:
                        reader.cancel()
                        await asyncio.gather(reader, return_exceptions=True)
            finally:
                await client.delete(f"/containers/{cid}", params={"force": "1"})
        return RunResult(
            exit_code=exit_code,
            stdout=output.text(1),
            stderr=output.text(2),
            stdout_truncated=output.cut[1],
            stderr_truncated=output.cut[2],
            timed_out=timed_out or exit_code == 124,
            duration_ms=round((time.monotonic() - started) * 1000),
        )

    async def _start_and_wait(self, client: httpx.AsyncClient, cid: str) -> tuple[int, bool]:
        r = await client.post(f"/containers/{cid}/start")
        if r.status_code not in (204, 304):
            raise SandboxUnavailable(f"cannot start sandbox: {r.text}")
        try:
            waited = await asyncio.wait_for(
                client.post(f"/containers/{cid}/wait"), timeout=self.config.limits.timeout + 15
            )
            return int(waited.json().get("StatusCode", -1)), False
        except (TimeoutError, httpx.TimeoutException):
            await client.post(f"/containers/{cid}/kill")
            return -1, True

    def describe(self) -> dict[str, object]:
        return {
            "backend": "docker-engine",
            "runtime": self.runtime,
            "image": self.config.run_image,
            "network": "none",
            "memory": self.config.limits.memory,
            "pids": self.config.limits.pids,
            "timeout_s": self.config.limits.timeout,
        }
