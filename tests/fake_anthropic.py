"""A tiny stand-in for the Anthropic Messages API, for end-to-end tests.

First call: asks to run ``run_python`` with ``code`` (or, when the prompt
starts with ``RUN:``, with the rest of the prompt). Second call: echoes the
tool result back as text. Records the headers of every request it receives.
Supports both plain JSON and server-sent-event streaming replies.
"""

from __future__ import annotations

import json

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

CODE = "import os\nprint(6 * 7)\nprint('key-in-sandbox:', os.environ.get('ANTHROPIC_API_KEY'))"


def create_fake_anthropic(code: str = CODE) -> FastAPI:
    app = FastAPI()
    app.state.requests = []

    @app.post("/v1/messages")
    async def messages(request: Request):
        body = await request.json()
        app.state.requests.append({"headers": dict(request.headers), "body": body})
        reply = _reply(body, code, len(app.state.requests))
        if body.get("stream"):
            return StreamingResponse(_sse(reply), media_type="text/event-stream")
        return reply

    return app


def _reply(body: dict, code: str, n: int) -> dict:
    last = body["messages"][-1]
    blocks = last["content"] if isinstance(last["content"], list) else []
    tool_results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
    base = {
        "id": f"msg_{n}",
        "type": "message",
        "role": "assistant",
        "model": body["model"],
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    tool_names = [t["name"] for t in body.get("tools", [])]
    prompt = _first_text(body["messages"][-1])
    if prompt.startswith("RUN:"):
        code = prompt[4:].lstrip("\n")
    if not tool_results and "run_python" in tool_names:
        return {
            **base,
            "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "run_python", "input": {"code": code}}
            ],
            "stop_reason": "tool_use",
        }
    if tool_results:
        content = tool_results[0]["content"]
        if isinstance(content, list):
            content = "".join(c.get("text", "") for c in content)
        text = f"TOOL SAID: {content}"
    else:
        text = "hello from the fake model"
    return {**base, "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


def _first_text(message: dict) -> str:
    content = message["content"]
    if isinstance(content, str):
        return content
    texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return texts[0] if texts else ""


def _sse(message: dict):
    def event(name: str, data: dict) -> str:
        return f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n"

    yield event("message_start", {"message": {**message, "content": [], "stop_reason": None}})
    for i, block in enumerate(message["content"]):
        if block["type"] == "text":
            start = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        else:
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        yield event("content_block_start", {"index": i, "content_block": start})
        yield event("content_block_delta", {"index": i, "delta": delta})
        yield event("content_block_stop", {"index": i})
    yield event(
        "message_delta",
        {
            "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
            "usage": {"output_tokens": 5},
        },
    )
    yield event("message_stop", {})
