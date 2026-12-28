"""Streamed replies: events in order and on time, and the same checks as without streaming."""

from __future__ import annotations

import asyncio
import json
import os
import pty
import subprocess
import sys
import threading
import time

import httpx
import pytest
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from saf.agent.builder import build_agent
from saf.agent.server import create_app as create_agent_app
from saf.audit import AuditLog
from saf.config import parse_config
from saf.config.models import AuditConfig, BudgetConfig
from saf.display import Printer
from saf.gateway.client import create_client_app
from saf.gateway.tools import SessionState
from saf.gateway.usage import Budget
from saf.remote import StackClient
from saf.streaming import EventParser

from .conftest import ServerThread, free_port

MODEL = {"model": "anthropic:claude-sonnet-5-5"}
SSE = {"accept": "text/event-stream"}


def parse(lines) -> list[tuple[str, object]]:
    parser = EventParser()
    return [e for line in lines if (e := parser.feed(line))]


class Stack:
    """The compose profile's client API and agent server, over real sockets."""

    def __init__(self, tmp_path, sock_dir, stream_function):
        self.port = free_port()
        self.config = parse_config(
            {
                "profile": "compose",
                "agent": MODEL,
                "sandbox": True,
                "approvals": {"ask": ["run_python"]},
                "gateway": {"port": self.port, "audit": {"sink": "none"}},
            },
            base_dir=tmp_path,
            check_credentials=False,
        ).config
        agent = build_agent(
            self.config,
            sock_dir / "gw.sock",
            sock_dir / "exec.sock",
            model=FunctionModel(stream_function=stream_function),
        )
        self.state = SessionState(enforce=True)
        sock = sock_dir / "agent.sock"
        self.servers = [
            ServerThread(
                create_agent_app(self.config, sock_dir / "gw.sock", None, agent=agent),
                uds=str(sock),
            ),
            ServerThread(
                create_client_app(
                    sock,
                    AuditLog(AuditConfig(sink="none"), "gateway"),
                    Budget(BudgetConfig()),
                    state=self.state,
                ),
                port=self.port,
            ),
        ]
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", timeout=20)

    def __enter__(self):
        for s in self.servers:
            s.__enter__()
        self.sid = self.http.post("/v1/sessions").json()["session_id"]
        return self

    def __exit__(self, *exc):
        self.http.close()
        for s in reversed(self.servers):
            s.__exit__(*exc)

    def stream(self, path: str, body: dict):
        return self.http.stream("POST", f"/v1/sessions/{self.sid}/{path}", json=body, headers=SSE)


def test_text_arrives_while_the_model_is_still_writing(tmp_path, sock_dir):
    more = threading.Event()

    async def model(messages, info):
        yield "Hello"
        while not more.is_set():
            await asyncio.sleep(0.01)
        yield " world\u2028\n"

    with Stack(tmp_path, sock_dir, model) as s:
        with s.stream("messages", {"prompt": "hi"}) as r:
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/event-stream")
            lines = r.iter_lines()
            early = []
            while ("text", {"text": "Hello"}) not in early:
                early = parse([*map(str, early), *(next(lines) for _ in range(3))]) or early
            more.set()  # only now may the model go on
            events = early + parse(lines)
        assert events[-2] == ("text", {"text": " world\u2028\n"})
        kind, reply = events[-1]
        assert kind == "done" and reply["status"] == "done"
        assert reply["output"] == "Hello world\u2028\n"
        with s.stream("messages", {"prompt": "again"}) as r:  # the session still works
            assert parse(r.iter_lines())[-1][1]["output"] == reply["output"]


def approval_model():
    async def model(messages, info):
        last = messages[-1].parts[-1]
        if last.part_kind == "tool-return":
            yield f"result: {last.content}"
        else:
            yield "Let me check."
            yield {1: DeltaToolCall("run_python", '{"code": "1"}', tool_call_id="c1")}

    return model


def test_approvals_pause_and_resume_a_streamed_turn(tmp_path, sock_dir):
    with Stack(tmp_path, sock_dir, approval_model()) as s:
        with s.stream("messages", {"prompt": "hi"}) as r:
            events = parse(r.iter_lines())
        assert [k for k, _ in events] == ["start", "text", "tool", "done"]
        assert events[-1][1]["approvals"] == [
            {"id": "c1", "tool": "run_python", "args": {"code": "1"}}
        ]
        assert s.state.waiting(s.sid) == {"c1"}  # noted by the gateway
        with s.stream("messages", {"prompt": "hi"}) as r:  # an error before any event
            assert r.status_code == 409 and "approvals" in json.loads(r.read())["error"]
        with s.stream("approvals", {"decisions": {"c1": False}}) as r:
            events = parse(r.iter_lines())
        assert events[-1][1]["output"].startswith("result: ")
        assert s.state.waiting(s.sid) == set()


def test_a_client_that_leaves_does_not_break_the_session(tmp_path, sock_dir):
    more = threading.Event()

    async def model(messages, info):
        yield "Let me check."
        while not more.is_set():
            await asyncio.sleep(0.01)
        yield {1: DeltaToolCall("run_python", '{"code": "1"}', tool_call_id="c1")}

    with Stack(tmp_path, sock_dir, model) as s:
        with s.stream("messages", {"prompt": "hi"}) as r:
            next(r.iter_lines())
        more.set()
        deadline = time.monotonic() + 10
        while s.state.waiting(s.sid) != {"c1"}:  # the turn went on to its end
            assert time.monotonic() < deadline
            time.sleep(0.05)


def test_a_failure_in_the_middle_is_an_error_event(tmp_path, sock_dir):
    async def model(messages, info):
        yield "Hel"
        raise RuntimeError("model is down")

    with Stack(tmp_path, sock_dir, model) as s:
        with s.stream("messages", {"prompt": "hi"}) as r:
            events = parse(r.iter_lines())
        assert events[-1] == ("error", {"error": "RuntimeError: model is down", "status": 502})


async def test_the_gateway_passes_on_only_known_events(tmp_path):
    def agent(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "s1"})
        lines = [
            'event: text\ndata: {"text": "a", "extra": 1}',
            'event: files\ndata: {"path": "/etc/passwd"}',
            "event: text\ndata: [1]",
            "event: text\ndata: {broken",
            'event: error\ndata: {"error": "x", "status": 200}',
            'event: text\ndata: {"text": "after the end"}',
        ]
        body = "\n\n".join(lines) + "\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    app = create_client_app(
        tmp_path / "a.sock",
        AuditLog(AuditConfig(sink="none"), "gateway"),
        Budget(BudgetConfig()),
        transport=httpx.MockTransport(agent),
        state=SessionState(enforce=True),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as c:
        await c.post("/v1/sessions")
        r = await c.post("/v1/sessions/s1/messages", json={"prompt": "x"}, headers=SSE)
    assert parse(r.text.split("\n")) == [
        ("text", {"text": "a"}),
        ("error", {"error": "x", "status": 502}),
    ]


def test_the_terminal_client_shows_each_part_once(tmp_path, sock_dir, monkeypatch, capsys):
    monkeypatch.setattr("saf.remote.ask", lambda calls: {c["id"]: False for c in calls})
    with Stack(tmp_path, sock_dir, approval_model()) as s:
        client = StackClient(s.config)
        printer = Printer("agent> ")
        reply = client.turn(s.sid, "hi", printer)
        printer.finish(reply)
    assert capsys.readouterr().out == f"agent> Let me check.\nagent> {reply['output']}\n"


def test_printer_adds_what_was_not_streamed(capsys):
    p = Printer("agent> ")
    p.event("tool", {"tool": "run_python"})
    p.finish({"output": {"answer": 1}})  # structured output has no text to stream
    p.event("start", {})
    p.event("text", {"text": "bad"})
    p.event("retry", {})
    p.event("start", {})
    p.event("text", {"text": "good"})
    p.finish({"output": "good"})
    out, err = capsys.readouterr()
    assert out == "agent> {'answer': 1}\nagent> bad\nagent> good\n"
    assert err == "[tool: run_python]\n[that answer was rejected; trying again]\n"


@pytest.mark.parametrize("terminal", [True, False])
def test_saf_run_streams_only_to_a_terminal(tmp_path, terminal):
    """The local profile end to end."""
    from .fake_anthropic import create_fake_anthropic

    fake, port = create_fake_anthropic(), free_port()
    (tmp_path / "config.yaml").write_text(
        "agent: {model: 'anthropic:claude-sonnet-5-5'}\n"
        f"gateway: {{upstreams: {{anthropic: {{url: 'http://127.0.0.1:{port}'}}}}}}\n"
    )
    main, side = pty.openpty() if terminal else (None, subprocess.PIPE)
    with ServerThread(fake, port=port):
        proc = subprocess.run(
            [sys.executable, "-m", "saf.cli", "run", "hi", "-c", "config.yaml"],
            cwd=tmp_path,
            env={**os.environ, "ANTHROPIC_API_KEY": "k"},
            stdout=side,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    assert proc.returncode == 0, proc.stderr
    out = os.read(main, 1000) if terminal else proc.stdout
    if terminal:
        os.close(main)
        os.close(side)
    assert out.split() == b"hello from the fake model".split()
