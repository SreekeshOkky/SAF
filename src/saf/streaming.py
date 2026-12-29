"""Replies as server-sent events, from the agent through the gateway to the client.

A request with ``Accept: text/event-stream`` gets the turn as it happens:

- ``start``: a new block of text begins (``{}``)
- ``text``: more of that block (``{"text": "..."}``)
- ``tool``: the agent calls a tool (``{"tool": "run_python"}``). One that needs approval
  has not run yet: ``done`` then says ``needs_approval``.
- ``retry``: the last block was rejected and the model answers again (``{}``)
- ``done``: the last event, with the same body as a reply without streaming
- ``error``: the last event instead of ``done`` (``{"error": "...", "status": 502}``)

An error in the first second is a plain JSON reply with its own status code. After that the
stream has begun, so that nothing in between gives up on a model that thinks for long.

A turn does not stop when its reader leaves. It would otherwise end between two steps, for
example after the agent asked for an approval and before the gateway noted it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from typing import Any

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .tracing import trace_headers

log = logging.getLogger("saf.streaming")

Emit = Callable[[str, dict[str, Any]], None]
EVENT_STREAM = "text/event-stream"
PING_EVERY = 15.0  # seconds of silence, so proxies in between keep the connection
FIRST_WAIT = 1.0  # seconds before the stream begins without an event
TURN_TIMEOUT = 900.0  # seconds for one step of a turn, however much of it is streamed

# What each event may carry. The gateway passes on nothing else from the agent.
_FIELDS: dict[str, tuple[str, ...]] = {
    "start": (),
    "text": ("text",),
    "tool": ("tool",),
    "retry": (),
}
_turns: set[asyncio.Task] = set()  # asyncio itself keeps only weak references


def wants_events(request: Request) -> bool:
    return EVENT_STREAM in request.headers.get("accept", "")


def _event(kind: str, data: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode()


def body_of(result: Response | dict[str, Any]) -> tuple[int, Any]:
    """The status and JSON body of what a handler returned."""
    if not isinstance(result, Response):
        return 200, result
    try:
        return result.status_code, json.loads(bytes(result.body))
    except ValueError:
        return 502, {"error": "the reply was not JSON"}


async def respond(
    request: Request, step: Callable[[Emit | None], Awaitable[Response | dict[str, Any]]]
) -> Response | dict[str, Any]:
    """Run ``step`` and answer with its result, or with events when the client wants them."""
    if not wants_events(request):
        return await step(None)
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    left = False

    def emit(kind: str, data: dict[str, Any]) -> None:
        if not left:
            queue.put_nowait((kind, data))

    async def run() -> None:
        try:
            result = await step(emit)
        except Exception:  # noqa: BLE001 - the client still needs an end
            log.exception("a streamed turn failed")
            result = JSONResponse({"error": "internal error"}, 500)
        queue.put_nowait(("", result))

    task = asyncio.create_task(run())
    _turns.add(task)
    task.add_done_callback(_turns.discard)

    first: tuple[str, Any] | None = None
    with suppress(TimeoutError):
        first = await asyncio.wait_for(queue.get(), FIRST_WAIT)
    if first is not None and first[0] == "" and body_of(first[1])[0] != 200:
        return first[1]

    async def events() -> AsyncIterator[bytes]:
        nonlocal left
        item = first
        try:
            while True:
                if item is None:
                    yield b": still working\n\n"
                elif item[0]:
                    yield _event(*item)
                else:
                    status, body = body_of(item[1])
                    if status == 200:
                        yield _event("done", body)
                    else:
                        fields = body if isinstance(body, dict) else {"error": body}
                        data = {"error": fields.get("error", fields), "status": status}
                        if fields.get("files"):
                            data["files"] = fields["files"]
                        yield _event("error", data)
                    return
                try:
                    item = await asyncio.wait_for(queue.get(), PING_EVERY)
                except TimeoutError:
                    item = None
        finally:
            left = True

    headers = {"cache-control": "no-store", "x-accel-buffering": "no"}
    return StreamingResponse(events(), media_type=EVENT_STREAM, headers=headers)


class EventParser:
    """Turns the lines of an event stream back into ``(kind, data)``."""

    def __init__(self) -> None:
        self.kind = ""

    def feed(self, line: str) -> tuple[str, Any] | None:
        if line.startswith("event: "):
            self.kind = line[7:]
        elif line.startswith("data: "):
            try:
                return self.kind, json.loads(line[6:])
            except ValueError:
                return None
        return None


def no_reply(e: httpx.HTTPError, unreachable: str) -> str:
    """Why ``ask_agent`` has no reply, for the client."""
    if isinstance(e, httpx.ReadTimeout):
        return f"the turn took longer than {TURN_TIMEOUT / 60:g} minutes"
    return unreachable


async def ask_agent(
    client: httpx.AsyncClient, path: str, body: bytes, emit: Emit | None
) -> tuple[int, Any]:
    """Send a turn to the agent; return its status and JSON body. With ``emit``, pass its
    events on as they come. Raises ``httpx.HTTPError`` like any other request, and
    ``httpx.ReadTimeout`` after ``TURN_TIMEOUT``. The client's own read timeout is not
    enough: every event and keep-alive line starts it again, and in a cluster the turn would
    outlive the session's lock."""
    try:
        async with asyncio.timeout(TURN_TIMEOUT):
            return await _ask_agent(client, path, body, emit)
    except TimeoutError as e:
        raise httpx.ReadTimeout("the turn took too long") from e


async def _ask_agent(
    client: httpx.AsyncClient, path: str, body: bytes, emit: Emit | None
) -> tuple[int, Any]:
    headers = {"content-type": "application/json", **trace_headers()}
    if emit is not None:
        headers["accept"] = EVENT_STREAM
    async with client.stream("POST", path, content=body, headers=headers) as r:
        if not r.headers.get("content-type", "").startswith(EVENT_STREAM):
            raw = await r.aread()
            try:
                return r.status_code, json.loads(raw)
            except ValueError:
                error = raw.decode("utf-8", "replace")[:500]
                return (r.status_code if r.status_code >= 400 else 502), {"error": error}
        parser = EventParser()
        async for line in r.aiter_lines():
            event = parser.feed(line)
            if event is None:
                continue
            kind, data = event
            if not isinstance(data, dict):
                continue
            if kind == "done":
                return 200, data
            if kind == "error":
                status = data.get("status")
                ok = isinstance(status, int) and 400 <= status < 600
                return (status if ok else 502), {"error": data.get("error")}
            if emit is not None and kind in _FIELDS:
                emit(kind, {k: str(data.get(k, "")) for k in _FIELDS[kind]})
    return 502, {"error": "the agent stopped in the middle of its reply"}
