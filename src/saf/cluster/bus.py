"""The job bus: gateways put sandbox jobs on a Redis stream; a pool of executors runs them.

- ``submit`` (gateway): ``XADD`` the job, then wait on ``<prefix>:result:<job id>``.
- ``Worker`` (executor): reads jobs with a consumer group, runs each, pushes the
  result, and acknowledges it. While a job runs its executor renews its claim
  every ``claim_idle / 3`` seconds, so a slow start (an image pull, a pod being
  scheduled) never hands a live job to another executor. A job whose executor
  stopped renewing for ``claim_idle`` seconds is claimed by another (at least
  once: a job can run twice if an executor stops after running it but before
  replying).

Agents never reach Redis. They send jobs to the gateway, which checks approvals
and budgets first.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from ..gateway.app import JobTimeout

log = logging.getLogger("saf.bus")

GROUP = "executors"
RESULT_TTL = 300
BLOCK_SLICE = 5.0  # seconds
CLAIM_CHECK = 5.0  # seconds between looks for jobs of dead executors


class JobBus:
    def __init__(self, redis: Redis, prefix: str = "saf"):
        self.r = redis
        self.stream = f"{prefix}:jobs"
        self.prefix = prefix

    def result_key(self, job_id: str) -> str:
        return f"{self.prefix}:result:{job_id}"

    async def ensure_group(self) -> None:
        try:
            await self.r.xgroup_create(self.stream, GROUP, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    async def submit(self, job: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Queue ``job`` and wait up to ``timeout`` seconds for its result."""
        job_id = job.setdefault("job_id", uuid.uuid4().hex)
        await self.r.xadd(self.stream, {"job": json.dumps(job)}, maxlen=10_000, approximate=True)
        deadline = time.monotonic() + timeout
        got = None
        while got is None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise JobTimeout(f"no executor answered job {job_id} within {timeout:g}s")
            # Short waits, so the client's socket timeout never cuts one off.
            got = await self.r.blpop([self.result_key(job_id)], timeout=min(left, BLOCK_SLICE))
        await self.r.delete(self.result_key(job_id))
        return json.loads(got[1])


class Worker:
    """One executor's loop. ``run`` gets the job dict and returns the result dict."""

    def __init__(
        self,
        redis: Redis,
        run: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        consumer: str,
        prefix: str = "saf",
        concurrency: int = 2,
        claim_idle: float = 30.0,
    ):
        self.bus = JobBus(redis, prefix)
        self.r = redis
        self.run_job = run
        self.consumer = consumer
        self.slots = asyncio.Semaphore(concurrency)
        self.claim_idle_ms = int(claim_idle * 1000)
        self.renew_every = claim_idle / 3
        self.stopping = asyncio.Event()
        self.tasks: set[asyncio.Task] = set()

    async def _handle(self, entry_id: bytes, fields: dict[bytes, bytes]) -> None:
        try:
            job = json.loads(fields[b"job"])
            key = self.bus.result_key(job["job_id"])
            if not await self.r.exists(key):
                renew = asyncio.create_task(self._renew(entry_id))
                try:
                    result = await self.run_job(job)
                except Exception as e:  # noqa: BLE001 - the caller sees the failure
                    log.exception("job failed")
                    result = {"error": f"the executor failed: {type(e).__name__}"}
                finally:
                    renew.cancel()
                async with self.r.pipeline(transaction=True) as pipe:
                    pipe.lpush(key, json.dumps(result))
                    pipe.expire(key, RESULT_TTL)
                    await pipe.execute()
        except (KeyError, ValueError):
            log.warning("dropping malformed job %s", entry_id)
        finally:
            await self.r.xack(self.bus.stream, GROUP, entry_id)
            await self.r.xdel(self.bus.stream, entry_id)
            self.slots.release()

    async def _renew(self, entry_id: bytes) -> None:
        """Keep claiming a running job, so other executors see it is still alive."""
        while True:
            await asyncio.sleep(self.renew_every)
            try:
                await self.r.xclaim(
                    self.bus.stream, GROUP, self.consumer, 0, [entry_id], justid=True
                )
            except Exception:  # noqa: BLE001 - a missed renewal can at worst run it twice
                log.warning("could not renew the claim on job %s", entry_id)

    def _spawn(self, entry_id: bytes, fields: dict[bytes, bytes]) -> None:
        task = asyncio.create_task(self._handle(entry_id, fields))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _claim_stale(self) -> None:
        """Take over one job another executor took but never finished."""
        _, claimed, _ = await self.r.xautoclaim(
            self.bus.stream, GROUP, self.consumer, self.claim_idle_ms, "0-0", count=1
        )
        for entry_id, fields in claimed:
            if fields:
                await self.slots.acquire()
                log.info("claimed stale job %s", entry_id)
                self._spawn(entry_id, fields)

    async def serve(self) -> None:
        await self.bus.ensure_group()
        last_check = 0.0
        while not self.stopping.is_set():
            # Also when busy, so a dead executor's job doesn't wait for a quiet moment.
            if time.monotonic() - last_check >= CLAIM_CHECK:
                last_check = time.monotonic()
                await self._claim_stale()
            await self.slots.acquire()
            try:
                got = await self.r.xreadgroup(
                    GROUP, self.consumer, {self.bus.stream: ">"}, count=1, block=2000
                )
            except Exception:
                self.slots.release()
                raise
            if not got:
                self.slots.release()
                continue
            for _, entries in got:
                for entry_id, fields in entries:
                    self._spawn(entry_id, fields)
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
