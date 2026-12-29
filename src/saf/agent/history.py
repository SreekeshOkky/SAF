"""Keeps a long chat inside the model's context window.

Every model call carries the whole chat so far, so a long session would end with
the model refusing it. ``TrimHistory`` cuts the older messages down to one short
line each and keeps the recent ones as they are. It asks no model to do it, so it
costs nothing and cannot fail. Pydantic AI decides when to call it: when a request
would pass ``history.max_tokens``, or when the model refuses one as too long.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from itertools import takewhile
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
from pydantic_core import to_json

from ..config.models import HistoryConfig

WINDOW_SHARE = 0.8
UNKNOWN_WINDOW_TOKENS = 100_000

_HEADER = "Older messages in this chat were shortened. This is the start of each, oldest first:"
_FORGOTTEN = "- (some messages were left out)"
_CURRENT = "Since the latest question, which is still being worked on:"
_CHARS_PER_TOKEN = 4
_OVERHEAD = 100  # characters around each part, such as its role and its tool's name
_LINE = 300  # characters kept of a message
_RECORD = 8000  # characters kept of all of them, but not more than a sixth of the chat


def limit_for(config: HistoryConfig, model: Model) -> int:
    """The size, in tokens, past which older messages are shortened."""
    if config.max_tokens is not None:
        return config.max_tokens
    window = model.context_window
    return int(window * WINDOW_SHARE) if window else UNKNOWN_WINDOW_TOKENS


def trimming(config: HistoryConfig, model: Model, own: Sequence[str] = ()) -> list[Any]:
    """The capabilities that shorten long chats. ``own`` names the ones the config's
    ``agent:`` block has: a ``CompactionThreshold`` there decides when, instead of ours."""
    if "CompactionThreshold" in own:
        return [TrimHistory()]
    limit = limit_for(config, model)
    return [CompactionThreshold(tokens=limit), TrimHistory(limit)]


@dataclass
class TrimHistory(AbstractCapability[Any]):
    """Shortens the older half of a chat to one line per message."""

    limit: int | None = None
    """The threshold that asks for it, if it is ours."""

    async def compact_history(
        self, ctx: RunContext[Any], request: CompactionRequest
    ) -> CompactionResult | None:
        if request.reason == "threshold" and self.limit is not None:
            tools = _definitions(request.conversation_request.parameters.function_tools)
            if not worth_it(request.messages, tools, self.limit):
                return None
        return shorten(request.messages)


def worth_it(messages: list[ModelMessage], definitions: int, limit: int) -> bool:
    """Whether to shorten a chat that passed ``limit`` tokens, but that the model still takes.

    The limit counts the instructions, the tool definitions and the question as well, and
    those always stay. Where they fill most of it, every step would pass the limit and lose
    the results of the steps before it, and the agent would look things up again for ever. So
    the messages that can go may always take half of the limit."""
    standing, question = _standing(messages), _question(messages)
    fixed = definitions + len(getattr(messages[-1], "instructions", None) or "")
    movable = 0
    for m in messages:
        for part in m.parts:
            kept = isinstance(part, CompactionPart) or any(part is s for s in standing)
            if kept or m is question:
                fixed += _chars(part)
            else:
                movable += _chars(part)
    half = limit * _CHARS_PER_TOKEN / 2
    return fixed <= half or movable > half


def shorten(messages: list[ModelMessage]) -> CompactionResult | None:
    """``messages`` with the older part shortened, or ``None`` if nothing can go."""
    asked = _question(messages)
    standing = _standing(messages)

    def size(m: ModelMessage) -> int:
        return sum(_chars(p) + _OVERHEAD for p in m.parts if not any(p is s for s in standing))

    # The question and the system prompt stay whatever is cut, so they don't count.
    sizes = [0 if m is asked else size(m) for m in messages]
    cut = _cut(messages, sizes)
    older, recent = messages[:cut], messages[cut:]
    if any(isinstance(p, CompactionPart) for m in recent for p in m.parts):
        return None  # a summary by a provider or another capability: ours can't go before it

    # The question the agent is still working on stays whole, however long the work.
    question = None if any(m is asked for m in recent) else asked

    before: list[str] = []
    current: list[str] = []  # what was done for the question so far; see ``without_current``
    lines = before
    dropped = False
    for m in older:
        for part in m.parts:
            if isinstance(part, CompactionPart):
                earlier, work = _earlier(part)
                before += earlier
                # Work on this same question if no other was asked since.
                same = sum(map(_asks, messages[messages.index(m) :])) == 1
                (current if same and question is not None else before).extend(work)
            elif m is question and isinstance(part, UserPromptPart):
                lines = current
                continue
            elif any(part is s for s in standing):
                continue
            else:
                dropped = True
                if line := _line(part):
                    lines.append(line)
    if not dropped:
        return None

    chat = sum(sizes) + (size(asked) if asked else 0)
    lines = _fit(before, current, min(_RECORD, chat // 6))
    note = CompactionPart(content="\n".join([_HEADER, *lines]), kind="truncation")
    head: list[ModelMessage] = [ModelRequest(parts=[*standing, note])]
    if question is not None:
        prompt = [p for p in question.parts if isinstance(p, UserPromptPart)]
        head.append(ModelRequest(parts=prompt))
    return CompactionResult(
        messages=[*head, *recent], part=note, handler="saf-trim", kept_from=len(head)
    )


def _question(messages: list[ModelMessage]) -> ModelRequest | None:
    """The latest question: the one the agent is working on."""
    return next((m for m in reversed(messages) if _asks(m)), None)  # type: ignore[return-value]


def _standing(messages: list[ModelMessage]) -> list[Any]:
    """The system prompt that opens the chat."""
    parts = messages[0].parts if messages else []
    return list(takewhile(lambda p: isinstance(p, SystemPromptPart), parts))


def _chars(part: Any) -> int:
    if isinstance(part, ToolCallPart):
        return len(part.args_as_json_str())
    content = getattr(part, "content", None) or ""
    return len(content if isinstance(content, str) else to_json(content, bytes_mode="base64"))


def _definitions(tools: Sequence[Any]) -> int:
    return sum(
        len(t.name) + len(t.description or "") + len(to_json(t.parameters_json_schema))
        for t in tools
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


def _earlier(part: CompactionPart) -> tuple[list[str], list[str]]:
    """The lines an earlier shortening left, those about the question of that time apart. Or
    another capability's summary, as one line."""
    content = part.content or ""
    if content.startswith(_HEADER):
        lines = [x for x in content.splitlines()[1:] if x != _FORGOTTEN]
        at = lines.index(_CURRENT) if _CURRENT in lines else len(lines)
        return lines[:at], lines[at + 1 :]
    summary = " ".join(content.split())[: _RECORD // 2]
    return ([f"- Summary: {summary}"] if summary else []), []


def without_current(messages: list[ModelMessage]) -> list[ModelMessage]:
    """``messages`` whose note says nothing about the question that was asked last, for when
    that turn is rolled back."""

    def clean(part: Any) -> Any:
        if not isinstance(part, CompactionPart) or not (part.content or "").startswith(_HEADER):
            return part
        return replace(part, content=part.content.partition(f"\n{_CURRENT}\n")[0])

    return [replace(m, parts=[clean(p) for p in m.parts]) for m in messages]


def _fit(before: list[str], current: list[str], room: int) -> list[str]:
    """As many of the lines as fit: the oldest go first, and the person's own go last."""
    lines = before + current
    over = sum(len(x) + 1 for x in lines) - room
    if over <= 0:
        return [*before, _CURRENT, *current] if current else before
    gone: set[int] = set()
    for by_assistant in (True, False):
        for i, line in enumerate(lines):
            if over > 0 and line.startswith("- Assistant") == by_assistant:
                gone.add(i)
                over -= len(line) + 1
    before = [x for i, x in enumerate(before) if i not in gone]
    current = [x for i, x in enumerate(current, len(lines) - len(current)) if i not in gone]
    return [_FORGOTTEN, *before, *([_CURRENT, *current] if current else [])]


def moved(start: int, records: Sequence[CompactionRecord]) -> int:
    """Where the message at ``start`` is after these shortenings. If one of them replaced it,
    the place right after what stands in for it."""
    for r in records:
        gone = r.messages_before - r.messages_after
        start = start - gone if start - gone >= r.kept_from else r.part_message_index + 1
    return start
