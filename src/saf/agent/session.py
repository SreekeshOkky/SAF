"""Terminal sessions with the agent: one prompt, or an interactive chat."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

from pydantic_ai.messages import ModelMessage

from ..config.models import SAFConfig
from .builder import CURRENT_SESSION, build_agent


def new_session_id() -> str:
    return uuid.uuid4().hex[:16]


async def one_shot(
    config: SAFConfig, gateway_socket: Path, executor_socket: Path | None, prompt: str
) -> None:
    CURRENT_SESSION.set(new_session_id())
    agent = build_agent(config, gateway_socket, executor_socket)
    result = await agent.run(prompt)
    print(result.output)


async def chat_loop(config: SAFConfig, gateway_socket: Path, executor_socket: Path | None) -> None:
    CURRENT_SESSION.set(new_session_id())
    agent = build_agent(config, gateway_socket, executor_socket)
    history: list[ModelMessage] = []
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
            result = await agent.run(prompt, message_history=history)
        except Exception as e:  # show the error and keep the session
            print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        history = result.all_messages()
        print(f"agent> {result.output}")
