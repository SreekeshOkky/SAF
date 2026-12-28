"""Token accounting and budgets, enforced in the gateway.

The gateway reads token counts from the provider's own response (plain JSON or
server-sent events). It does not trust the agent to report them.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any

from ..config.models import BudgetConfig

INPUT_KEYS = (
    "input_tokens",
    "prompt_tokens",
    "promptTokenCount",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
OUTPUT_KEYS = ("output_tokens", "completion_tokens", "candidatesTokenCount", "thoughtsTokenCount")
_MAX_BUFFER = 8 * 1024 * 1024
BYTES_PER_TOKEN = 4  # a common rule of thumb, for replies without a count


def _usage_objects(event: Any) -> list[dict[str, Any]]:
    """Where providers put usage: at the top, or in the message, response or Groq block."""
    if not isinstance(event, dict):
        return []
    holders = [event, *(event.get(k) for k in ("message", "response", "x_groq"))]
    found = [h.get(k) for h in holders if isinstance(h, dict) for k in ("usage", "usageMetadata")]
    return [u for u in found if isinstance(u, dict)]


def _text_length(value: Any) -> int:
    """Characters in every string of a reply; counts what the model wrote, and a little more."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_text_length(v) for k, v in value.items() if k not in _NOT_TEXT)
    if isinstance(value, list):
        return sum(_text_length(v) for v in value)
    return 0


_NOT_TEXT = ("id", "object", "model", "type", "role", "usage", "system_fingerprint", "obfuscation")


class UsageMeter:
    """Feed it response chunks; it keeps the largest count seen for each usage key.

    Providers repeat or grow their counts as a stream goes on (Anthropic sends
    input tokens at the start and the running output count at the end; Gemini
    sends running totals), so the maximum per key is the final count.

    Only the provider's own usage objects are read, never the model's output, which
    could hold the same names. When a reply has no usage (OpenAI's Chat Completions
    streams send it only if the client asks) or was cut off before its end, ``finish``
    estimates the count, so leaving it out does not make a call free.
    """

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self._pending = b""
        self._body = bytearray()
        self._saw_events = False
        self._events = 0
        self._text = 0

    def feed(self, chunk: bytes) -> None:
        if len(self._body) < _MAX_BUFFER:
            self._body.extend(chunk[: _MAX_BUFFER - len(self._body)])
        self._pending += chunk
        *lines, self._pending = self._pending.split(b"\n")
        for line in lines:
            self._line(line)

    def _line(self, line: bytes) -> None:
        line = line.strip()
        if line.startswith(b"data:"):
            self._saw_events = True
            self._json(line[5:].strip())

    def _json(self, raw: bytes) -> None:
        try:
            data = json.loads(raw)
            for item in data if isinstance(data, list) else [data]:  # Gemini can send a list
                for usage in _usage_objects(item):
                    self._walk(usage)
                self._events += 1
                self._text += _text_length(item)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            pass

    def _walk(self, value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if (
                    isinstance(item, int)
                    and not isinstance(item, bool)
                    and key in (*INPUT_KEYS, *OUTPUT_KEYS)
                ):
                    self.counts[key] = max(self.counts.get(key, 0), item)
                else:
                    self._walk(item)
        elif isinstance(value, list):
            for item in value:
                self._walk(item)

    def finish(
        self, request_bytes: int = 0, complete: bool = True, writes: bool = True
    ) -> tuple[int, int]:
        """Input and output tokens. ``request_bytes`` is the size of the request, used to
        estimate its tokens; ``complete`` is false if the reply was not read to its end;
        ``writes`` is false for a model that writes nothing, such as an embedding model."""
        if self._pending:
            self._line(self._pending)
            self._pending = b""
        if not self._saw_events and self._body:
            self._json(bytes(self._body))
        tokens_in = sum(self.counts.get(k, 0) for k in INPUT_KEYS)
        tokens_out = sum(self.counts.get(k, 0) for k in OUTPUT_KEYS)
        if not tokens_in:
            tokens_in = request_bytes // BYTES_PER_TOKEN
        if writes and (not tokens_out or not complete):
            # A stream sends about a token per event, or several at a time.
            events = self._events if self._saw_events else 0
            tokens_out = max(tokens_out, events, self._text // BYTES_PER_TOKEN)
        return tokens_in, tokens_out


@dataclass
class SessionUsage:
    requests: int = 0
    tokens: int = 0


@dataclass
class Budget:
    config: BudgetConfig
    sessions: dict[str, SessionUsage] = field(default_factory=dict)
    total_tokens: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def check(self, session: str) -> str | None:
        """Return why a new model call is refused, or ``None`` if it may go ahead."""
        c = self.config
        with self._lock:
            used = self.sessions.get(session, SessionUsage())
            if c.total_tokens is not None and self.total_tokens >= c.total_tokens:
                return f"the gateway's total token budget ({c.total_tokens}) is used up"
            if c.session_tokens is not None and used.tokens >= c.session_tokens:
                return f"this session's token budget ({c.session_tokens}) is used up"
            if c.session_requests is not None and used.requests >= c.session_requests:
                return f"this session's model call budget ({c.session_requests}) is used up"
            used.requests += 1
            self.sessions[session] = used
        return None

    def add(self, session: str, tokens: int) -> None:
        with self._lock:
            self.sessions.setdefault(session, SessionUsage()).tokens += tokens
            self.total_tokens += tokens

    def snapshot(self, session: str) -> dict[str, int]:
        with self._lock:
            used = self.sessions.get(session, SessionUsage())
            return {
                "session_tokens": used.tokens,
                "session_requests": used.requests,
                "total_tokens": self.total_tokens,
            }
