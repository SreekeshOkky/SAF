"""Shows a reply in the terminal while it is written."""

from __future__ import annotations

import sys
from typing import Any

from .approve import visible

# What an answer may hold as it is: tabs, and the joiners that some scripts and emoji need.
_KEEP = "\n\t\u200c\u200d"


def live(stream: bool) -> bool:
    """Show replies as they come? Only to a person: a script reading ``saf run`` wants the
    answer alone, without what the model said on the way to it."""
    return stream and sys.stdout.isatty()


class Printer:
    """Prints events (see ``saf.streaming``) as they come, and then what is left of the reply.

    The model's text comes before the question "Allow this call?", so it is escaped like the
    call itself: a terminal code could hide or rewrite what the person approves."""

    def __init__(self, prefix: str = "") -> None:
        self.prefix = prefix
        self.block = ""  # the text printed since the last ``start``
        self.open = False  # the cursor is in the middle of a line

    def event(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "start":
            self.end_line()
            self.block = ""
        elif kind == "text" and data.get("text"):
            if not self.block:
                self._write(self.prefix)
            self.block += str(data["text"])
            self._write(visible(str(data["text"]), _KEEP))
        elif kind == "tool":
            self.note(f"tool: {visible(str(data.get('tool')), '')}")
        elif kind == "retry":
            self.note("that answer was rejected; trying again")
            self.block = ""

    def note(self, text: str) -> None:
        self.end_line()
        print(f"[{text}]", file=sys.stderr, flush=True)

    def finish(self, reply: dict[str, Any]) -> None:
        """Print the answer, unless it is the block already on the screen."""
        output = reply["output"]
        self.end_line()
        if not self.block or str(output).strip() != self.block.strip():
            # A script gets the answer as it is.
            text = visible(str(output), _KEEP) if sys.stdout.isatty() else output
            print(f"{self.prefix}{text}", flush=True)
        self.block = ""
        if reply.get("shortened"):
            self.note("this chat is long, so its older messages were shortened for the model")

    def _write(self, text: str) -> None:
        if text:
            sys.stdout.write(text)
            sys.stdout.flush()
            self.open = not text.endswith("\n")

    def end_line(self) -> None:
        if self.open:
            self._write("\n")
