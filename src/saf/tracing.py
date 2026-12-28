"""Traces: what one turn did, across the agent and the gateway, as OpenTelemetry spans.

Only the gateway sends spans out, to ``tracing.endpoint``, because only it has a network
and may read the collector's credentials:

- The agent records its run: each model call and tool call. It sends them to the gateway
  over the link it already has, which passes them on under the name ``saf-agent``.
- The gateway records what it did itself, one span for each audit record. These hold
  whatever the agent claims, and are sent even when the agent sends nothing.

A ``traceparent`` header on every hop puts both in one trace. It never goes on to a
model provider. Without ``tracing`` in the config nothing here runs, and the
OpenTelemetry SDK is not imported.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx
from opentelemetry import context, trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from .agent.link import Link
from .config.models import SAFConfig

TRACES_PATH = "/otel/v1/traces"
PROTOBUF = "application/x-protobuf"
MAX_BYTES = 8 * 1024 * 1024  # one request from the agent
MAX_BYTES_A_MINUTE = 64 * 1024 * 1024
_ATTRIBUTE = 32_000  # characters kept of one value

# Outside a turn these are still worth a span: the agent may have left out the header.
_ALWAYS = ("llm.", "tool.", "job.")
# The turn's own span says the same.
_SKIP = ("client.request", "trace.")
_FAILED = ("denied", "error", "timeout")

_carrier = TraceContextTextMapPropagator()


def trace_headers() -> dict[str, str]:
    """The header that makes the next service's spans children of the current one."""
    headers: dict[str, str] = {}
    _carrier.inject(headers)
    return headers


class TraceContext:
    """ASGI middleware: spans made during a request belong to the caller's trace."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        token = context.attach(_carrier.extract(headers, context.Context()))
        try:
            await self.app(scope, receive, send)
        finally:
            context.detach(token)


def _provider(config: SAFConfig, service: str, send: Callable[[bytes], bool], batch: int) -> Any:
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import SpanLimits, TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON

    class Exporter(SpanExporter):
        def export(self, spans: Any) -> SpanExportResult:
            good = send(encode_spans(spans).SerializeToString())
            return SpanExportResult.SUCCESS if good else SpanExportResult.FAILURE

    provider = TracerProvider(
        # Not the parent's choice: an agent must not be able to switch the gateway's spans off.
        sampler=ALWAYS_ON,
        resource=Resource(_names(config, service)),
        span_limits=SpanLimits(max_attribute_length=_ATTRIBUTE),
        shutdown_on_exit=True,
    )
    provider.add_span_processor(
        BatchSpanProcessor(Exporter(), max_export_batch_size=batch, schedule_delay_millis=2000)
    )
    return provider


def _names(config: SAFConfig, service: str) -> dict[str, str]:
    return {"service.name": service, "service.namespace": config.name}


class GatewayTracing:
    """The gateway's own spans, and the way out for the agent's."""

    def __init__(self, config: SAFConfig, transport: httpx.BaseTransport | None = None) -> None:
        assert config.tracing is not None
        self.config = config
        url = config.tracing.endpoint
        self.url = url if urlsplit(url).path.strip("/") else url.rstrip("/") + "/v1/traces"
        headers = {k: ref.resolve() for k, ref in config.tracing.headers.items()}
        self.client = httpx.Client(
            transport=transport,
            headers={**headers, "content-type": PROTOBUF},
            timeout=4.0,
            follow_redirects=False,
        )
        self.on_error: Callable[..., None] | None = None
        self._told = float("-inf")
        self._minute = 0.0
        self._bytes = 0
        self.provider = _provider(config, "saf-gateway", self._send, batch=512)
        self.tracer = self.provider.get_tracer("saf")

    def _send(self, body: bytes) -> bool:
        try:
            r = self.client.post(self.url, content=body)
            error = None if r.is_success else f"HTTP {r.status_code}"
        except httpx.HTTPError as e:
            error = type(e).__name__
        if error and self.on_error is not None and time.monotonic() - self._told > 60:
            self._told = time.monotonic()  # a collector that is down must not fill the log
            self.on_error("trace.error", error=error)
        return error is None

    def event(self, event: str, fields: dict[str, Any]) -> None:
        """An audit record as a span that ends now."""
        if event.startswith(_SKIP):
            return
        if (
            not event.startswith(_ALWAYS)
            and not trace.get_current_span().get_span_context().is_valid
        ):
            return
        end = time.time_ns()
        out = event in ("llm.request", "llm.error", "tool.call", "tool.error")
        span = self.tracer.start_span(
            f"gateway {event}",
            kind=SpanKind.CLIENT if out else SpanKind.INTERNAL,
            start_time=end - int(fields.get("ms") or 0) * 1_000_000,
            attributes={
                f"saf.{k}": v if isinstance(v, str | bool | int | float) else str(v)
                for k, v in fields.items()
                if v is not None
            },
        )
        status = fields.get("status")
        if event.endswith(_FAILED) or (isinstance(status, int) and status >= 400):
            why = fields.get("reason") or fields.get("error") or status or event
            span.set_status(Status(StatusCode.ERROR, str(why)))
        span.end(end)

    def relay(self, body: bytes) -> tuple[int, str | None]:
        """Send on spans from the agent. They can claim anything about the agent, but not
        to come from the gateway: the service name is set here."""
        from google.protobuf.message import DecodeError
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )
        from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

        now = time.monotonic()
        if now - self._minute > 60:
            self._minute, self._bytes = now, 0
        self._bytes += len(body)
        if len(body) > MAX_BYTES or self._bytes > MAX_BYTES_A_MINUTE:
            return 429, "too many spans"
        try:
            sent = ExportTraceServiceRequest.FromString(body)
        except DecodeError:
            return 400, "not an OTLP trace request"
        for part in sent.resource_spans:
            del part.resource.attributes[:]
            part.resource.attributes.extend(
                KeyValue(key=k, value=AnyValue(string_value=v))
                for k, v in _names(self.config, "saf-agent").items()
            )
        good = self._send(sent.SerializeToString())
        return (200, None) if good else (502, "the collector did not take the spans")

    def close(self) -> None:
        self.provider.shutdown()  # sends what is left
        self.client.close()


async def traced_turn(
    tracing: GatewayTracing | None, session: str, step: str, run: Callable[[], Awaitable[Any]]
) -> Any:
    """Run one step of a session for the client API, in a span that the rest hangs under."""
    if tracing is None:
        return await run()
    with tracing.tracer.start_as_current_span(
        "saf turn",
        kind=SpanKind.SERVER,
        attributes={"saf.session": session, "saf.step": step},
    ) as span:
        result = await run()
        status = getattr(result, "status_code", 200)
        span.set_attribute("saf.status", status)
        if status >= 400:
            span.set_status(Status(StatusCode.ERROR, f"HTTP {status}"))
        return result


_agent_providers: list[Any] = []


def agent_instrumentation(config: SAFConfig, link: Link, session: Callable[[], str]) -> Any:
    """The capability that records the agent's runs and sends them through the gateway."""
    from opentelemetry.metrics import NoOpMeterProvider
    from opentelemetry.sdk.trace import SpanProcessor
    from pydantic_ai.capabilities import Instrumentation
    from pydantic_ai.models.instrumented import InstrumentationSettings

    assert config.tracing is not None
    client = httpx.Client(transport=link.sync_transport(), base_url=link.url, headers=link.headers)

    def send(body: bytes) -> bool:
        try:
            r = client.post(TRACES_PATH, content=body, headers={"content-type": PROTOBUF})
        except httpx.HTTPError:
            return False
        return r.is_success

    class Session(SpanProcessor):
        def on_start(self, span: Any, parent_context: Any = None) -> None:
            span.set_attribute("saf.session", session())

    provider = _provider(config, "saf-agent", send, batch=64)
    provider.add_span_processor(Session())
    _agent_providers.append(provider)
    return Instrumentation(
        settings=InstrumentationSettings(
            tracer_provider=provider,
            meter_provider=NoOpMeterProvider(),
            include_content=config.tracing.content,
            include_binary_content=False,
            include_message_history=False,  # each call would repeat the whole chat
            include_model_request_parameters=False,
        )
    )


def close_agent() -> None:
    """Send what the agent still holds."""
    while _agent_providers:
        _agent_providers.pop().shutdown()
