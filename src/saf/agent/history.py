"""Keeps a long chat inside the model's context window.

Every model call carries the whole chat so far, so a long session would end with
the model refusing it. ``TrimHistory`` cuts the older messages down to one short
line each and keeps the recent ones as they are. It asks no model to do it, so it
costs nothing and cannot fail. Pydantic AI decides when to call it: when a request
would pass ``history.max_tokens``, or when the model refuses one as too long.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.capabilities import (
    AbstractCapability,
    CompactionRequest,
    CompactionResult,
    CompactionThreshold,
)
from pydantic_ai.messages import (
    CompactionPart,
    CompactionRecord,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model

from ..config.models import HistoryConfig

WINDOW_SHARE = 0.8
UNKNOWN_WINDOW_TOKENS = 100_000

_HEADER = "Older messages in this chat were shortened. This is the start of each, oldest first:"
_FORGOTTEN = "- (some messages were left out)"
_LINE = 300  # characters kept of a message
_RECORD = 8000  # characters kept of all of them, but not more than an eighth of the chat


def limit_for(config: HistoryConfig, model: Model) -> int:
    """The size, in tokens, past which older messages are shortened."""
    if config.max_tokens is not None:
        return config.max_tokens
    window = model.context_window
    return int(window * WINDOW_SHARE) if window else UNKNOWN_WINDOW_TOKENS


def trimming(config: HistoryConfig, model: Model, own: Sequence[str] = ()) -> list[Any]:
    """The capabilities that shorten long chats. ``own`` names the ones the config's
    ``agent:`` block has: a ``CompactionThreshold`` there decides when, instead of ours."""
    found: list[Any] = [TrimHistory()]
    if "CompactionThreshold" not in own:
        found.insert(0, CompactionThreshold(tokens=limit_for(config, model)))
    return found


@dataclass
class TrimHistory(AbstractCapability[Any]):
    """Shortens the older half of a chat to one line per message."""

    async def compact_history(
        self, ctx: RunContext[Any], request: CompactionRequest
    ) -> CompactionResult | None:
        return shorten(request.messages)


def shorten(messages: list[ModelMessage]) -> CompactionResult | None:
    """``messages`` with the older part shortened, or ``None`` if nothing can go."""
    sizes = [len(ModelMessagesTypeAdapter.dump_json([m])) for m in messages]
    cut = _cut(messages, sizes)
    older, recent = messages[:cut], messages[cut:]
    if any(isinstance(p, CompactionPart) for m in recent for p in m.parts):
        return None  # a summary by a provider or another capability: ours can't go before it

    # The question the agent is still working on stays whole, however long the work.
    question: ModelRequest | None = None
    if not any(_asks(m) for m in recent):
        question = next((m for m in reversed(older) if _asks(m)), None)  # type: ignore[assignment]

    standing: list[SystemPromptPart] = []
    for part in messages[0].parts if messages else []:
        if not isinstance(part, SystemPromptPart):
            break
        standing.append(part)

    lines: list[str] = []
    dropped = False
    for m in older:
        for part in m.parts:
            if isinstance(part, CompactionPart):
                lines += _earlier(part)
            elif m is question and isinstance(part, UserPromptPart):
                continue
            elif any(part is s for s in standing):
                continue
            else:
                dropped = True
                if line := _line(part):
                    lines.append(line)
    if not dropped:
        return None

    lines = _fit(lines, min(_RECORD, sum(sizes) // 8))
    note = CompactionPart(content="\n".join([_HEADER, *lines]), kind="truncation")
    head: list[ModelMessage] = [ModelRequest(parts=[*standing, note])]
    if question is not None:
        asked = [p for p in question.parts if isinstance(p, UserPromptPart)]
        head.append(ModelRequest(parts=asked))
    return CompactionResult(
        messages=[*head, *recent], part=note, handler="saf-trim", kept_from=len(head)
    )


def _cut(messages: list[ModelMessage], sizes: list[int]) -> int:
    """Where the recent messages start: about half of the chat by size, but always the last
    answer and what follows it, and never between a tool call and its result."""
    last = next(
        (i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], ModelResponse)), 0
    )
    called: dict[str, int] = {}
    spans: list[tuple[int, int]] = []
    for i, m in enumerate(messages):
        for part in m.parts:
            if isinstance(part, ToolCallPart):
                called[part.tool_call_id] = i
            elif isinstance(part, ToolReturnPart | RetryPromptPart) and part.tool_call_id in called:
                spans.append((called[part.tool_call_id], i))
    whole = [i for i in range(last + 1) if not any(a < i <= b for a, b in spans)]
    half = sum(sizes) / 2
    return next((i for i in whole if sum(sizes[i:]) <= half), whole[-1])


def _asks(message: ModelMessage) -> bool:
    return isinstance(message, ModelRequest) and any(
        isinstance(p, UserPromptPart) for p in message.parts
    )


def _line(part: Any) -> str | None:
    """One line for a part. What tools returned is left out: it is often long, and may be
    text a stranger wrote."""
    if isinstance(part, UserPromptPart):
        content = part.content
        if not isinstance(content, str):
            content = " ".join(c if isinstance(c, str) else "(attachment)" for c in content)
        return f"- User: {_start(content)}"
    if isinstance(part, TextPart) and part.content.strip():
        return f"- Assistant: {_start(part.content)}"
    if isinstance(part, ToolCallPart):
        return f"- Assistant used the tool {part.tool_name}"
    return None


def _start(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _LINE else text[:_LINE] + "..."


def _earlier(part: CompactionPart) -> list[str]:
    """The lines an earlier shortening left, or another capability's summary as one."""
    content = part.content or ""
    if content.startswith(_HEADER):
        return [x for x in content.splitlines()[1:] if x != _FORGOTTEN]
    return [f"- Summary: {' '.join(content.split())[: _RECORD // 2]}"] if content.strip() else []


def _fit(lines: list[str], room: int) -> list[str]:
    """As many of the lines as fit: the oldest go first, and the person's own go last."""
    over = sum(len(x) + 1 for x in lines) - room
    if over <= 0:
        return lines
    gone: set[int] = set()
    for by_assistant in (True, False):
        for i, line in enumerate(lines):
            if over > 0 and line.startswith("- Assistant") == by_assistant:
                gone.add(i)
                over -= len(line) + 1
    return [_FORGOTTEN, *(x for i, x in enumerate(lines) if i not in gone)]


def moved(start: int, records: Sequence[CompactionRecord]) -> int:
    """Where the message at ``start`` is after these shortenings. If one of them replaced it,
    the place right after what stands in for it."""
    for r in records:
        gone = r.messages_before - r.messages_after
        start = start - gone if start - gone >= r.kept_from else r.part_message_index + 1
    return start
