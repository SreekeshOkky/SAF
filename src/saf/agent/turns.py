"""One conversational turn, which may pause for approvals.

A turn ends with the agent's answer, or with tool calls waiting for a person.
The caller shows those calls, collects yes or no for each, and resumes.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterable
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults, RunContext, ToolDenied
from pydantic_ai.agent import EventStreamHandler
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    AgentStreamEvent,
    FunctionToolCallEvent,
    ModelMessage,
    ModelResponseRejectedEvent,
    NativeToolCallPart,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
)
from pydantic_core import to_jsonable_python

from ..streaming import Emit
from .history import moved, without_current


class TurnStateError(ValueError):
    """The request doesn't fit the turn's state (approvals pending, or wrong answers)."""


@dataclass
class Turn:
    history: list[ModelMessage] = field(default_factory=list)
    pending: list[dict[str, Any]] = field(default_factory=list)
    start: int = 0  # length of ``history`` before the current turn's prompt
    asked: float = 0.0  # when the pending calls were shown (``time.monotonic``)

    def roll_back(self) -> None:
        """Forget the current turn, so the session can take a new prompt."""
        self.history = without_current(self.history[: self.start])
        self.pending = []


def explain(e: BaseException) -> str:
    """A failure in one line, for the person."""
    if isinstance(e, ModelHTTPError):
        inner = e.body.get("error", e.body) if isinstance(e.body, dict) else e.body
        why = inner.get("message") if isinstance(inner, dict) else inner
        why = str(why)[:500] if why else ""
        text = f"the model provider answered {e.status_code} for {e.model_name}"
        text += f": {why}" if why else ""
        if e.status_code in (401, 403):
            text += ". Check the API key the gateway uses (`saf validate` shows where it is read)"
    else:
        text = f"{type(e).__name__}: {e}"
    return " ".join(text.split())


def _usage(result: Any) -> dict[str, int]:
    u = result.usage
    return {
        "input_tokens": u.input_tokens,
        "output_tokens": u.output_tokens,
        "requests": u.requests,
    }


def _finish(turn: Turn, result: Any) -> dict[str, Any]:
    output = result.output
    if isinstance(output, DeferredToolRequests) and not output.approvals:
        turn.roll_back()
        raise TurnStateError("a tool waits for an outside answer, which SAF does not support")
    turn.history = result.all_messages()
    turn.start = moved(turn.start, result.compactions)
    more: dict[str, Any] = {"usage": _usage(result)}
    if result.compactions:
        # So a person knows why the agent no longer has the details of older messages.
        more["shortened"] = True
    if isinstance(output, DeferredToolRequests):
        turn.asked = time.monotonic()
        turn.pending = [
            {"id": call.tool_call_id, "tool": call.tool_name, "args": call.args_as_dict()}
            for call in output.approvals
        ]
        return {"status": "needs_approval", "approvals": turn.pending, **more}
    turn.pending = []
    return {"status": "done", "output": to_jsonable_python(output), **more}


def _stream_to(emit: Emit | None) -> EventStreamHandler[Any] | None:
    """A Pydantic AI handler that passes on text and tool names. Giving one to a run makes
    it ask the model for a streamed reply."""
    if emit is None:
        return None

    async def handler(_: RunContext[Any], events: AsyncIterable[AgentStreamEvent]) -> None:
        # One model response. Its text parts are one answer, unless the provider ran a tool
        # of its own between them, so they are one block here as well.
        started = False
        async for e in events:
            if isinstance(e, PartStartEvent) and isinstance(e.part, NativeToolCallPart):
                started = False
            elif isinstance(e, PartStartEvent) and isinstance(e.part, TextPart):
                if not started:
                    emit("start", {})
                started = True
                if e.part.content:
                    emit("text", {"text": e.part.content})
            elif isinstance(e, PartDeltaEvent) and isinstance(e.delta, TextPartDelta):
                emit("text", {"text": e.delta.content_delta})
            elif isinstance(e, FunctionToolCallEvent) and e.args_valid:
                emit("tool", {"tool": e.part.tool_name})
            elif isinstance(e, ModelResponseRejectedEvent):
                emit("retry", {})

    return handler


async def send(
    agent: Agent[Any, Any],
    turn: Turn,
    prompt: str,
    approval_timeout: float | None = None,
    emit: Emit | None = None,
) -> dict[str, Any]:
    """Start a turn. One left waiting for longer than ``approval_timeout`` is dropped first:
    its approvals have expired, so nothing else could end it."""
    if (
        turn.pending
        and approval_timeout is not None
        and time.monotonic() - turn.asked >= approval_timeout
    ):
        turn.roll_back()
    if turn.pending:
        raise TurnStateError("answer the pending approvals first")
    turn.start = len(turn.history)
    result = await agent.run(
        prompt, message_history=turn.history, event_stream_handler=_stream_to(emit)
    )
    return _finish(turn, result)


async def answer(
    agent: Agent[Any, Any], turn: Turn, decisions: dict[str, bool], emit: Emit | None = None
) -> dict[str, Any]:
    """Resume a paused turn. Every pending call needs a decision."""
    ids = {p["id"] for p in turn.pending}
    if not ids:
        raise TurnStateError("nothing is waiting for approval")
    if set(decisions) != ids:
        raise TurnStateError(f"give a decision for each pending call: {sorted(ids)}")
    results = DeferredToolResults(
        approvals={
            cid: True if ok else ToolDenied("A person declined this call.")
            for cid, ok in decisions.items()
        }
    )
    try:
        result = await agent.run(
            message_history=turn.history,
            deferred_tool_results=results,
            event_stream_handler=_stream_to(emit),
        )
    except BaseException:
        # Roll the whole turn back, so the session can take a new prompt. Tools that
        # were approved may already have run; the history no longer shows them.
        turn.roll_back()
        raise
    return _finish(turn, result)
