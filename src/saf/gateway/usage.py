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


class UsageMeter:
    """Feed it response chunks; it keeps the largest count seen for each usage key.

    Providers repeat or grow their counts as a stream goes on (Anthropic sends
    input tokens at the start and the running output count at the end; Gemini
    sends running totals), so the maximum per key is the final count.
    """

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self._pending = b""
        self._body = bytearray()
        self._saw_events = False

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
            self._walk(json.loads(raw))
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

    def finish(self) -> tuple[int, int]:
        if self._pending:
            self._line(self._pending)
            self._pending = b""
        if not self._saw_events and self._body:
            self._json(bytes(self._body))
        tokens_in = sum(self.counts.get(k, 0) for k in INPUT_KEYS)
        tokens_out = sum(self.counts.get(k, 0) for k in OUTPUT_KEYS)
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
