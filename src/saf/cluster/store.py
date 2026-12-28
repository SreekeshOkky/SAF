"""Gateway state in Redis, so any gateway node can serve any session.

The same checks as ``SessionState`` and ``Budget`` (sessions the gateway
created, approvals for exact calls, per-session and total budgets), with each
check-and-update done atomically in a Lua script so two gateway nodes cannot
both spend the last request of a budget or both use one approval.
"""

from __future__ import annotations

import json
from typing import Any

from redis.asyncio import Redis

from ..config.models import BudgetConfig
from ..gateway.tools import NOTHING_WAITING, args_digest

_CONSUME = """
local raw = redis.call('HGET', KEYS[1], ARGV[1])
if not raw then return 0 end
local entry = cjson.decode(raw)
if entry['approved'] ~= true or entry['digest'] ~= ARGV[2] then return 0 end
redis.call('HDEL', KEYS[1], ARGV[1])
return 1
"""

_DECIDE = """
local waiting = {}
local fields = redis.call('HGETALL', KEYS[1])
for i = 1, #fields, 2 do
  local e = cjson.decode(fields[i + 1])
  if e['approved'] ~= true then waiting[fields[i]] = e end
end
local decisions = cjson.decode(ARGV[1])
local n = 0
for k, _ in pairs(waiting) do
  if decisions[k] == nil then return 'missing' end
  n = n + 1
end
if n == 0 then return 'none' end
for k, _ in pairs(decisions) do
  if waiting[k] == nil then return 'unknown' end
end
for k, ok in pairs(decisions) do
  if ok then
    local e = waiting[k]
    e['approved'] = true
    redis.call('HSET', KEYS[1], k, cjson.encode(e))
  else
    redis.call('HDEL', KEYS[1], k)
  end
end
return 'ok'
"""

_BUDGET_CHECK = """
local total = tonumber(redis.call('GET', KEYS[2]) or '0')
local tokens = tonumber(redis.call('HGET', KEYS[1], 'tokens') or '0')
local requests = tonumber(redis.call('HGET', KEYS[1], 'requests') or '0')
if ARGV[1] ~= '' and total >= tonumber(ARGV[1]) then return 'total' end
if ARGV[2] ~= '' and tokens >= tonumber(ARGV[2]) then return 'tokens' end
if ARGV[3] ~= '' and requests >= tonumber(ARGV[3]) then return 'requests' end
redis.call('HINCRBY', KEYS[1], 'requests', 1)
redis.call('EXPIRE', KEYS[1], ARGV[4])
return 'ok'
"""


class RedisState:
    """Async counterpart of ``saf.gateway.tools.SessionState``, shared through Redis."""

    enforce = True

    def __init__(
        self,
        redis: Redis,
        prefix: str = "saf",
        approval_timeout: float = 3600.0,
        idle_timeout: float = 3600.0,
    ):
        self.r = redis
        self.p = prefix
        self.approval_timeout = int(approval_timeout)
        self.idle_timeout = int(idle_timeout)
        self._consume = redis.register_script(_CONSUME)
        self._decide = redis.register_script(_DECIDE)

    def _k(self, kind: str, sid: str) -> str:
        return f"{self.p}:{kind}:{sid}"

    async def add(self, session: str) -> None:
        await self.r.set(self._k("sess", session), "1", ex=self.idle_timeout)

    async def known(self, session: str) -> bool:
        # EXPIRE returns 1 only if the key exists, and refreshes it.
        return bool(await self.r.expire(self._k("sess", session), self.idle_timeout))

    async def waiting(self, session: str) -> set[str]:
        raw = await self.r.hgetall(self._k("appr", session))
        return {k.decode() for k, v in raw.items() if not json.loads(v)["approved"]}

    async def expect(self, session: str, calls: list[dict[str, Any]]) -> None:
        key = self._k("appr", session)
        entries = {
            str(c.get("id")): json.dumps(
                {"digest": args_digest(str(c.get("tool")), c.get("args")), "approved": False}
            )
            for c in calls
        }
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.delete(key)
            if entries:
                pipe.hset(key, mapping=entries)
                pipe.expire(key, self.approval_timeout)
            await pipe.execute()

    async def decide(self, session: str, decisions: dict[str, bool]) -> str | None:
        result = await self._decide(keys=[self._k("appr", session)], args=[json.dumps(decisions)])
        result = result.decode() if isinstance(result, bytes) else result
        return {
            "ok": None,
            "missing": "give a decision for every pending call",
            "unknown": "no pending approval for one of those call ids",
            "none": NOTHING_WAITING,
        }[result]

    async def consume(self, session: str, call_id: str, tool: str, args: Any) -> bool:
        ok = await self._consume(
            keys=[self._k("appr", session)], args=[call_id, args_digest(tool, args)]
        )
        return bool(ok)

    async def drop(self, session: str) -> None:
        await self.r.delete(self._k("appr", session))

    async def end(self, session: str) -> None:
        await self.r.delete(
            *(self._k(k, session) for k in ("sess", "appr", "hist", "pend", "start", "budget"))
        )

    # ---- conversation, kept here so agents hold no state -----------------

    async def load(self, session: str) -> tuple[bytes, list[dict[str, Any]], int]:
        """The history, the calls that wait for approval, and where the last turn starts."""
        hist, pend, start = await self.r.mget(
            *(self._k(k, session) for k in ("hist", "pend", "start"))
        )
        return hist or b"[]", json.loads(pend) if pend else [], int(start or 0)

    async def save(
        self, session: str, history: bytes, pending: list[dict[str, Any]], start: int = 0
    ) -> None:
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.set(self._k("hist", session), history, ex=self.idle_timeout)
            pipe.set(self._k("pend", session), json.dumps(pending), ex=self.idle_timeout)
            pipe.set(self._k("start", session), start, ex=self.idle_timeout)
            await pipe.execute()

    def lock(self, session: str, timeout: float):
        """One turn per session at a time, across all gateway nodes."""
        # A second turn on a busy session gets a 409 rather than queueing.
        return self.r.lock(self._k("lock", session), timeout=timeout, blocking_timeout=1.0)


class RedisBudget:
    """Async counterpart of ``saf.gateway.usage.Budget``."""

    def __init__(
        self, redis: Redis, config: BudgetConfig, prefix: str = "saf", ttl: float = 86400.0
    ):
        self.r = redis
        self.config = config
        self.p = prefix
        self.ttl = int(ttl)
        self._check = redis.register_script(_BUDGET_CHECK)

    def _key(self, session: str) -> str:
        return f"{self.p}:budget:{session}"

    async def check(self, session: str) -> str | None:
        c = self.config

        def arg(v: int | None) -> str:
            return "" if v is None else str(v)

        result = await self._check(
            keys=[self._key(session), f"{self.p}:budget-total"],
            args=[arg(c.total_tokens), arg(c.session_tokens), arg(c.session_requests), self.ttl],
        )
        result = result.decode() if isinstance(result, bytes) else result
        return {
            "ok": None,
            "total": f"the gateways' total token budget ({c.total_tokens}) is used up",
            "tokens": f"this session's token budget ({c.session_tokens}) is used up",
            "requests": f"this session's model call budget ({c.session_requests}) is used up",
        }[result]

    async def add(self, session: str, tokens: int) -> None:
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.hincrby(self._key(session), "tokens", tokens)
            pipe.expire(self._key(session), self.ttl)
            pipe.incrby(f"{self.p}:budget-total", tokens)
            await pipe.execute()

    async def snapshot(self, session: str) -> dict[str, int]:
        used, total = (
            await self.r.hgetall(self._key(session)),
            await self.r.get(f"{self.p}:budget-total"),
        )
        return {
            "session_tokens": int(used.get(b"tokens", 0)),
            "session_requests": int(used.get(b"requests", 0)),
            "total_tokens": int(total or 0),
        }
