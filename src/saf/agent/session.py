"""Terminal sessions with the agent: one prompt, or an interactive chat."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

from ..approve import ask, visible
from ..config.models import SAFConfig
from ..display import Printer, live
from ..outputs import OutputStore
from . import turns
from .builder import CURRENT_SESSION, build_agent


def new_session_id() -> str:
    return uuid.uuid4().hex[:16]


async def one_shot(
    config: SAFConfig,
    gateway_socket: Path,
    executor_socket: Path | None,
    prompt: str,
    stream: bool = True,
) -> None:
    CURRENT_SESSION.set(new_session_id())
    agent = build_agent(config, gateway_socket, executor_socket)
    await _turn(agent, turns.Turn(), prompt, OutputStore.of(config), Printer(), stream)


async def chat_loop(
    config: SAFConfig, gateway_socket: Path, executor_socket: Path | None, stream: bool = True
) -> None:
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
            await _turn(agent, turn, prompt, store, Printer("agent> "), stream)
        except Exception as e:  # show the error and keep the session
            print(f"error: {visible(turns.explain(e))}", file=sys.stderr)
            turn.pending = []


async def _turn(
    agent,
    turn: turns.Turn,
    prompt: str,
    store: OutputStore | None,
    printer: Printer,
    stream: bool,
) -> None:
    """Run a turn and print it, asking at the terminal about calls that need approval.

    In the local profile this prompt is the only check: the agent process runs
    as you. The compose profile also enforces approvals in the gateway.
    """
    session = CURRENT_SESSION.get()
    emit = printer.event if live(stream) else None
    before = store.list(session) if store else []
    try:
        reply = await turns.send(agent, turn, prompt, emit=emit)
        shortened = reply.get("shortened", False)
        while reply["status"] == "needs_approval":
            printer.end_line()
            reply = await turns.answer(agent, turn, ask(reply["approvals"]), emit)
            shortened = shortened or reply.get("shortened", False)
        reply["shortened"] = shortened  # in any step of the turn
        printer.finish(reply)
    finally:
        printer.end_line()  # an error can stop it in the middle of a line
        for f in store.new_since(session, before) if store else []:
            print(f"file: {store.root / session / f['path']}", file=sys.stderr)
