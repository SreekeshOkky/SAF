"""Terminal sessions with the agent: one prompt, or an interactive chat."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

from ..approve import ask
from ..config.models import SAFConfig
from ..outputs import OutputStore
from . import turns
from .builder import CURRENT_SESSION, build_agent


def new_session_id() -> str:
    return uuid.uuid4().hex[:16]


async def one_shot(
    config: SAFConfig, gateway_socket: Path, executor_socket: Path | None, prompt: str
) -> None:
    CURRENT_SESSION.set(new_session_id())
    agent = build_agent(config, gateway_socket, executor_socket)
    print(await _turn(agent, turns.Turn(), prompt, OutputStore.of(config)))


async def chat_loop(config: SAFConfig, gateway_socket: Path, executor_socket: Path | None) -> None:
    CURRENT_SESSION.set(new_session_id())
    agent = build_agent(config, gateway_socket, executor_socket)
    turn = turns.Turn()
    store = OutputStore.of(config)
    print(f"SAF chat with {config.model_name}. Type /exit to leave.", file=sys.stderr)
    while True:
        try:
            prompt = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            return
        if not prompt:
            continue
        if prompt in ("/exit", "/quit"):
            return
        try:
            output = await _turn(agent, turn, prompt, store)
        except Exception as e:  # show the error and keep the session
            print(f"error: {turns.explain(e)}", file=sys.stderr)
            turn.pending = []
            continue
        print(f"agent> {output}")


async def _turn(agent, turn: turns.Turn, prompt: str, store: OutputStore | None):
    """Run a turn, asking at the terminal about calls that need approval.

    In the local profile this prompt is the only check: the agent process runs
    as you. The compose profile also enforces approvals in the gateway.
    """
    session = CURRENT_SESSION.get()
    before = store.list(session) if store else []
    try:
        reply = await turns.send(agent, turn, prompt)
        while reply["status"] == "needs_approval":
            reply = await turns.answer(agent, turn, ask(reply["approvals"]))
        return reply["output"]
    finally:
        for f in store.new_since(session, before) if store else []:
            print(f"file: {store.root / session / f['path']}", file=sys.stderr)
