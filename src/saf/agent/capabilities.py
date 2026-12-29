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

from pydantic_ai.agent.spec import CapabilityNamespace, CapabilitySpec
from pydantic_ai.capabilities import CAPABILITY_TYPES

HARNESS = "pydantic_ai_harness"
ENTRY_POINTS = "pydantic_ai.capabilities"


class MissingPackage(Exception):
    """The capability may exist, but a package it needs is not installed here."""


# Capabilities that wrap another one, and the argument that holds it.
_WRAPPERS = {"PrefixTools": "capability"}

# Workspaces that are this machine itself, and the capabilities that make one of their own
# when they are given a ``working_dir``. Sandbox and SSH workspaces take one too, elsewhere.
_HOST_WORKSPACES = ("LocalWorkspace", "WindowsWorkspace")
_TAKE_WORKING_DIR = ("Coder", "FileSystem", "Freehand", "Shell")


def specs_in(agent: dict[str, Any]) -> list[CapabilitySpec]:
    """The capabilities an ``agent:`` block uses, in any form Pydantic AI accepts, with
    those inside a wrapper after it."""
    found = []
    waiting = list(agent.get("capabilities") or [])
    while waiting:
        spec = CapabilitySpec.model_validate(waiting.pop(0))
        found.append(spec)
        inner = spec.kwargs.get(_WRAPPERS.get(spec.name, ""))
        if inner is not None:
            waiting.insert(0, inner)
    return found


def names_in(agent: dict[str, Any]) -> list[str]:
    """The capability names an ``agent:`` block uses."""
    return [spec.name for spec in specs_in(agent)]


def on_host(agent: dict[str, Any]) -> list[str]:
    """The capabilities that give the model the machine the agent runs on."""
    return [
        spec.name
        for spec in specs_in(agent)
        if spec.name in _HOST_WORKSPACES
        or (spec.name in _TAKE_WORKING_DIR and spec.kwargs.get("working_dir") is not None)
    ]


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
