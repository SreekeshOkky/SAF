"""Ask the person at the terminal to approve tool calls."""

from __future__ import annotations

import json
import sys
import unicodedata
from typing import Any


def visible(text: str, keep: str = "\n") -> str:
    """Escape characters that could hide or rewrite what the person reads: control
    characters (terminal escapes, carriage returns) and invisible format characters
    (bidi overrides, zero-width spaces). The characters in ``keep`` stay."""
    out = []
    for ch in text:
        if ch not in keep and unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cs", "Zl", "Zp"):
            out.append(f"\\u{ord(ch):04x}" if ord(ch) <= 0xFFFF else f"\\U{ord(ch):08x}")
        else:
            out.append(ch)
    return "".join(out)


def show(call: dict[str, Any]) -> str:
    """The whole call, as the person must see it. Nothing is cut: a person approves
    only what they were shown."""
    args = json.dumps(call.get("args"), indent=2, ensure_ascii=False)
    return f"\nThe agent wants to call {visible(str(call.get('tool')))} with:\n{visible(args)}"


def ask(pending: list[dict[str, Any]]) -> dict[str, bool]:
    """Show each waiting call in full and read y/N. Without a terminal, deny everything."""
    interactive = sys.stdin.isatty()
    decisions: dict[str, bool] = {}
    for call in pending:
        print(show(call), file=sys.stderr)
        if not interactive:
            print("No terminal to ask on, so it was declined.", file=sys.stderr)
            decisions[call["id"]] = False
            continue
        try:
            answer = input("Allow this call? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        decisions[call["id"]] = answer in ("y", "yes")
    return decisions
