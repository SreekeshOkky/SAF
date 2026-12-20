"""Ask the person at the terminal to approve tool calls."""

from __future__ import annotations

import json
import sys
from typing import Any

MAX_SHOWN = 4000


def ask(pending: list[dict[str, Any]]) -> dict[str, bool]:
    """Show each waiting call in full and read y/N. Without a terminal, deny everything."""
    interactive = sys.stdin.isatty()
    decisions: dict[str, bool] = {}
    for call in pending:
        args = json.dumps(call.get("args"), indent=2, ensure_ascii=False)
        if len(args) > MAX_SHOWN:
            args = args[:MAX_SHOWN] + f"\n... ({len(args) - MAX_SHOWN} more characters)"
        print(f"\nThe agent wants to call {call['tool']} with:\n{args}", file=sys.stderr)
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
