"""Traces: agent and gateway in one picture, sent only by the gateway, without the content."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from functools import partial

import httpx
import pytest
from fastapi import FastAPI

from saf.agent.link import Link
from saf.agent.server import create_app as create_agent_app
from saf.config import ConfigError, parse_config
from saf.config.models import EgressConfig, SAFConfig
from saf.gateway.app import create_app
from saf.gateway.client import create_client_app
from saf.gateway.egress import EgressProxy
from saf.gateway.github import ToolError
from saf.gateway.tools import GatewayTools, SessionState, ToolDef
from saf.providers import SESSION_HEADER
from saf.tracing import MAX_BYTES, TRACES_PATH, _shorten

from .conftest import ServerThread, free_port
from .fake_anthropic import create_fake_anthropic
from .fake_collector import Collector

SECRET = "Bearer collector-secret"
PROMPT = "my-private-prompt"


def make_config(tmp_path, **tracing) -> SAFConfig:
    (tmp_path / "otel").write_text(SECRET)
    return parse_config(
        {
            "name": "demo",
            "profile": "compose",
            "agent": {"model": "anthropic:claude-sonnet-5-5"},
            "gateway": {"audit": {"path": str(tmp_path / "audit")}},
            "tracing": {
                "endpoint": "http://collector.test",
                "headers": {"Authorization": {"file": "otel"}},
                **tracing,
            },
        },
        base_dir=tmp_path,
        check_credentials=False,
    ).config


class Stack:
    def __init__(self, config, sock_dir, model=None, transport=None, tools=None):
        self.collector = Collector()
        self.model = model or create_fake_anthropic()
        self.state = SessionState(enforce=True)

        def collect(request: httpx.Request) -> httpx.Response:
            assert str(request.url) == "http://collector.test/v1/traces"
            self.collector.headers.append(dict(request.headers))
            self.collector.add(request.read())
            return httpx.Response(200)

        gateway = create_app(
            config,
            keys={"anthropic": "sk-real"},
            transport=httpx.ASGITransport(self.model),
            state=self.state,
            tools=tools,
            trace_transport=httpx.MockTransport(transport or collect),
        )
        port = free_port()
        self.servers = [
            ServerThread(gateway, uds=str(sock_dir / "gw.sock")),
            ServerThread(
                create_agent_app(config, sock_dir / "gw.sock", None),
                uds=str(sock_dir / "agent.sock"),
            ),
            ServerThread(
                create_client_app(
                    sock_dir / "agent.sock",
                    gateway.state.audit,
                    gateway.state.budget,
                    state=self.state,
                    tracing=gateway.state.tracing,
                ),
                port=port,
            ),
        ]
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20)
        self.gateway = httpx.Client(
            transport=httpx.HTTPTransport(uds=str(sock_dir / "gw.sock")), base_url="http://gw"
        )

    def __enter__(self):
        for s in self.servers:
            s.__enter__()
        return self

    def __exit__(self, *exc):
        self.http.close()
        self.gateway.close()
        for s in reversed(self.servers):
            s.__exit__(*exc)

    def ask(self, prompt, **headers):
        sid = self.http.post("/v1/sessions").json()["session_id"]
        r = self.http.post(f"/v1/sessions/{sid}/messages", json={"prompt": prompt}, headers=headers)
        assert r.status_code == 200, r.text
        return sid


@pytest.mark.parametrize("stream", [False, True])
def test_one_trace_across_agent_and_gateway(tmp_path, sock_dir, stream):
    with Stack(make_config(tmp_path), sock_dir) as s:
        sid = s.ask(PROMPT, **({"accept": "text/event-stream"} if stream else {}))
        spans = s.collector.wait("saf turn", "gateway llm.request", "invoke_agent agent")

    turn = next(x for x in spans if x.name == "saf turn")
    by_id = {x.id: x for x in spans}
    ours = [x for x in spans if x.trace == turn.trace]
    assert {x.service for x in ours} == {"saf-gateway", "saf-agent"}
    assert turn.parent == "" and all(x.parent in by_id for x in ours if x is not turn)
    # The gateway's model call hangs under the agent's, and that under the turn.
    call = next(x for x in ours if x.name == "gateway llm.request")
    above = [call]
    while above[-1].parent:
        above.append(by_id[above[-1].parent])
    assert above[-1] is turn and "saf-agent" in {x.service for x in above}
    assert call.attributes["saf.tokens_in"] == 10
    assert all(x.attributes["saf.session"] == sid for x in ours)

    # The collector gets its credential from the gateway; the model provider gets no trace.
    assert {h["authorization"] for h in s.collector.headers} == {SECRET}
    assert not {"traceparent", "tracestate"} & set(s.model.state.requests[0]["headers"])
    assert PROMPT.encode() not in s.collector.raw and b"hello from" not in s.collector.raw


def test_content_is_recorded_only_when_asked(tmp_path, sock_dir):
    with Stack(make_config(tmp_path, content=True), sock_dir) as s:
        s.ask(PROMPT)
        s.collector.wait("invoke_agent agent")
    assert PROMPT.encode() in s.collector.raw


@pytest.mark.parametrize("content", [False, True])
def test_the_text_of_a_tool_error_is_content(tmp_path, sock_dir, content):
    config = make_config(tmp_path, content=content)
    tools = GatewayTools(config, {})
    tools.defs["lookup"] = ToolDef("lookup", "", {}, False, "mcp:db")
    errors = [ToolError("no row for Jane Doe"), RuntimeError("bad key: Jane Doe")]

    async def fail(*args, **kwargs):
        raise errors.pop(0)

    tools.call = fail
    with Stack(config, sock_dir, tools=tools) as s:
        sid = s.http.post("/v1/sessions").json()["session_id"]
        for _ in range(2):
            r = s.gateway.post("/tools/lookup", json={"args": {}}, headers={SESSION_HEADER: sid})
            assert r.status_code >= 400
        s.collector.wait("gateway tool.error")
    found = [x for x in s.collector.spans if x.name == "gateway tool.error"]
    assert len(found) == 2 and all(x.failed for x in found)
    assert (b"Jane Doe" in s.collector.raw) == content
    if not content:
        assert [x.attributes["saf.error"] for x in found] == ["error", "RuntimeError"]
    assert "Jane Doe" in (tmp_path / "audit" / "gateway.jsonl").read_text()


def test_a_long_chat_stays_readable_with_its_newest_message(tmp_path, sock_dir):
    with Stack(make_config(tmp_path, content=True), sock_dir) as s:
        sid = s.http.post("/v1/sessions").json()["session_id"]
        for i in range(12):
            prompt = f"question {i} " + '"x" ' * 1500
            r = s.http.post(f"/v1/sessions/{sid}/messages", json={"prompt": prompt})
            assert r.status_code == 200
    runs = [x for x in s.collector.spans if x.name == "invoke_agent agent"]
    texts = [v for x in runs for v in x.attributes.values() if isinstance(v, str)]
    chats = [v for v in texts if "question 11" in v]
    assert chats and max(map(len, texts)) <= 32_000
    for chat in chats:
        messages = json.loads(chat)
        assert "older ones left out" in json.dumps(messages[0])


def test_shortened_values_are_still_json():
    for value in (
        [{"text": "a" * 100_000}, {"text": "b" * 100_000}],
        {"code": "é" * 90_000, "n": [1] * 50},
        "x" * 90_000,
        [{"n": i} for i in range(9000)],
        {"n": list(range(20_000))},
    ):
        short = _shorten(json.dumps(value))
        assert len(short) <= 32_000 and json.loads(short)
    assert _shorten("plain " * 9000).endswith("...") and _shorten("[1]") == "[1]"


async def test_outbound_connections_are_traced(tmp_path):
    collector = Collector()

    def collect(request):
        collector.add(request.read())
        return httpx.Response(200)

    config = make_config(tmp_path)
    app = create_app(config, keys={}, trace_transport=httpx.MockTransport(collect))
    proxy = EgressProxy(EgressConfig(allow=["example.com"]), app.state.audit)
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", port := free_port())
    async with server:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT evil.example:443 HTTP/1.1\r\n\r\n")
        assert b"403" in await reader.read()
        writer.close()
    app.state.tracing.close()
    [span] = collector.spans
    assert span.name == "gateway egress.denied" and span.failed
    assert span.attributes["saf.host"] == "evil.example"


def test_every_model_call_span_has_its_session(tmp_path, sock_dir):
    model = FastAPI()

    @model.post("/v1/messages")
    async def fail():
        raise httpx.ConnectError("no route")

    with Stack(make_config(tmp_path), sock_dir, model=model) as s:
        sid = s.http.post("/v1/sessions").json()["session_id"]
        post = partial(s.gateway.post, json={}, headers={SESSION_HEADER: sid})
        assert post("/llm/anthropic/v1/messages").status_code == 502
        assert post("/llm/anthropic/v1/files").status_code == 403
        assert post("/llm/openai/v1/responses").status_code in (403, 404)
        assert post("/llm/nobody/v1/x").status_code == 404
    spans = [x for x in s.collector.spans if x.name.startswith("gateway llm.")]
    assert {x.name for x in spans} == {"gateway llm.error", "gateway llm.denied"}
    assert len(spans) == 4 and all(x.attributes["saf.session"] == sid for x in spans)


def test_a_client_can_bring_its_own_trace(tmp_path, sock_dir):
    with Stack(make_config(tmp_path), sock_dir) as s:
        s.ask("hi", traceparent=f"00-{'ab' * 16}-{'cd' * 8}-01")
        spans = s.collector.wait("saf turn")
    turn = next(x for x in spans if x.name == "saf turn")
    assert turn.trace == "ab" * 16 and turn.parent == "cd" * 8


def test_a_hostile_agent_cannot_hide_or_pose_as_the_gateway(tmp_path, sock_dir):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

    with Stack(make_config(tmp_path), sock_dir) as s:
        sid = s.http.post("/v1/sessions").json()["session_id"]
        # No trace header, and one that says "do not record": the gateway records both.
        for more in ({}, {"traceparent": f"00-{'ab' * 16}-{'cd' * 8}-00"}):
            r = s.gateway.post(
                "/llm/anthropic/v1/messages",
                json={"model": "m", "messages": [{"role": "user", "content": "x"}]},
                headers={SESSION_HEADER: sid, **more},
            )
            assert r.status_code == 200
        r = s.gateway.get("/llm/anthropic/v1/organizations", headers={SESSION_HEADER: sid})
        assert r.status_code == 403

        fake = ExportTraceServiceRequest()
        part = fake.resource_spans.add()
        name = AnyValue(string_value="saf-gateway")
        part.resource.attributes.append(KeyValue(key="service.name", value=name))
        part.scope_spans.add().spans.add(name="gateway llm.request forged", trace_id=b"1" * 16)
        assert s.gateway.post(TRACES_PATH, content=fake.SerializeToString()).status_code == 200
        assert s.gateway.post(TRACES_PATH, content=b"\xff\xff").status_code == 400
        assert s.gateway.post(TRACES_PATH, content=b"x" * (MAX_BYTES + 1)).status_code == 413
    spans = s.collector.spans
    calls = [x for x in spans if x.name == "gateway llm.request"]
    assert len(calls) == 2 and calls[1].trace == "ab" * 16
    denied = next(x for x in spans if x.name == "gateway llm.denied")
    assert denied.failed and denied.attributes["saf.reason"] == "path not allowed"
    assert next(x for x in spans if "forged" in x.name).service == "saf-agent"


def test_a_collector_that_is_down_does_not_stop_the_agent(tmp_path, sock_dir):
    def down(request):
        raise httpx.ConnectError("no route")

    with Stack(make_config(tmp_path), sock_dir, transport=down) as s:
        for _ in range(3):
            s.ask("hi")
    log = (tmp_path / "audit" / "gateway.jsonl").read_text()
    assert log.count("trace.error") == 1 and "ConnectError" in log


def test_off_by_default(tmp_path):
    code = (
        "import sys; from saf.config import parse_config;"
        "from saf.agent.builder import build_agent;"
        "from saf.gateway.app import create_app; from pathlib import Path;"
        "c = parse_config({'agent': {'model': 'anthropic:claude-sonnet-5-5'},"
        "'gateway': {'audit': {'sink': 'none'}}}, check_credentials=False).config;"
        "a = create_app(c, keys={}); build_agent(c, Path('x'));"
        "assert not any(r.path.startswith('/otel') for r in a.routes);"
        "print([m for m in sys.modules if m.startswith('opentelemetry.sdk')])"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path)
    assert out.stdout.strip() == "[]", out.stderr


def test_config(tmp_path):
    assert make_config(tmp_path).tracing.headers["authorization"].file == str(tmp_path / "otel")
    for bad in ("collector:4318", "https://user:pass@collector", "ftp://x"):
        with pytest.raises(ConfigError, match="endpoint"):
            make_config(tmp_path, endpoint=bad)
    with pytest.raises(ConfigError, match="headers"):
        make_config(tmp_path, headers={"authorization": "Bearer literal"})
    report = parse_config(
        {
            "profile": "compose",
            "agent": {"model": "anthropic:x"},
            "tracing": {"endpoint": "http://localhost:4318"},
        },
        check_credentials=False,
    )
    assert any("host.docker.internal" in w for w in report.warnings)


def test_sync_transport_reaches_a_socket(sock_dir):
    collector = Collector()
    with ServerThread(collector.app, uds=str(sock_dir / "c.sock")):
        link = Link(socket=sock_dir / "c.sock")
        with httpx.Client(transport=link.sync_transport(), base_url=link.url) as client:
            assert client.post("/v1/traces", content=b"").status_code == 200
