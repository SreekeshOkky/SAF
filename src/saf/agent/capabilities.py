"""Where the names under ``agent.capabilities`` come from.

Pydantic AI resolves its own capabilities by name. The ones in the
``pydantic-ai-harness`` package, and any that other installed packages publish
as entry points, have to be offered to it when the agent is built.
"""

from __future__ import annotations

import importlib.util
import pkgutil
from importlib.metadata import entry_points
from typing import Any

from pydantic_ai.agent.spec import CapabilityNamespace
from pydantic_ai.capabilities import CAPABILITY_TYPES

HARNESS = "pydantic_ai_harness"
ENTRY_POINTS = "pydantic_ai.capabilities"


class MissingPackage(Exception):
    """The capability may exist, but a package it needs is not installed here."""


def names_in(agent: dict[str, Any]) -> list[str]:
    """The capability names an ``agent:`` block uses."""
    names = []
    for cap in agent.get("capabilities") or []:
        if isinstance(cap, str):
            names.append(cap)
        elif isinstance(cap, dict) and cap:
            names.append(str(next(iter(cap))))
    return names


def _harness_targets() -> dict[str, str]:
    """Harness names mapped to where they live. Nothing is imported until a name is used."""
    if importlib.util.find_spec(HARNESS) is None:
        return {}
    exported = importlib.import_module(HARNESS).__all__
    # A name of Pydantic AI's own keeps its meaning.
    return {n: f"{HARNESS}:{n}" for n in exported if n not in CAPABILITY_TYPES}


def namespace() -> CapabilityNamespace:
    return CapabilityNamespace(names=_harness_targets(), entry_points=ENTRY_POINTS)


def check(name: str) -> None:
    """Raise ``ValueError`` for an unknown name, ``MissingPackage`` if one is not installed."""
    if name in CAPABILITY_TYPES or name in {e.name for e in entry_points(group=ENTRY_POINTS)}:
        return
    targets = _harness_targets()
    if name in targets:
        try:
            found = pkgutil.resolve_name(targets[name])
        except ImportError as e:
            raise MissingPackage(f"capability {name!r}: {e}") from e
        # The harness also exports constants and helper classes.
        if getattr(found, "get_serialization_name", lambda: None)() == name:
            return
    elif not targets:
        raise MissingPackage(
            f"capability {name!r} is not one of Pydantic AI's own, and pydantic-ai-harness is not "
            "installed (`uv sync --extra harness`)"
        )
    raise ValueError(f"unknown capability {name!r} in agent.capabilities")
