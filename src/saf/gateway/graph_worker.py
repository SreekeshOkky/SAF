"""Runs one ``graph_query`` in its own process, started by ``InfraGraph.query``.

The model writes the statement, so one value in its answer can be of any size, and
the Neo4j driver reads a whole value into memory before ``max_rows`` or anything else
can look at it. Here that memory belongs to a process with a limit, and running out
fails one query rather than the gateway.

It reads one JSON request on stdin (the graph's settings, credentials and the
statement) and writes one JSON answer on stdout.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from ..config.models import GraphTool
from .github import ToolError
from .graph import InfraGraph


def _limit_memory(size: int) -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_DATA, (size, size))
    except (ImportError, ValueError, OSError):
        pass  # not enforced on this system (macOS); the time limit still applies


async def _run(request: dict[str, Any]) -> dict[str, Any]:
    spec = GraphTool.model_validate(request["spec"])
    graph = InfraGraph(spec, request["url"], request["auth"])
    try:
        await graph.start()
        return await graph.query_here(request["cypher"], request["params"])
    finally:
        await graph.aclose()


def main() -> None:
    request = json.load(sys.stdin)
    _limit_memory(request["memory"])
    try:
        answer = {"result": asyncio.run(_run(request))}
    except ToolError as e:
        answer = {"refused": str(e)}
    except MemoryError:
        answer = {"too_large": True}
    except Exception as e:  # noqa: BLE001 - the gateway audits it
        answer = {"failed": f"{type(e).__name__}: {e}"[:300]}
    json.dump(answer, sys.stdout)


if __name__ == "__main__":
    main()
