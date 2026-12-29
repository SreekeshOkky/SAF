"""An OpenTelemetry collector that keeps the spans it is sent, for tests."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request, Response


@dataclass
class Span:
    service: str
    name: str
    trace: str
    id: str
    parent: str
    attributes: dict[str, Any]
    failed: bool


class Collector:
    def __init__(self) -> None:
        self.spans: list[Span] = []
        self.headers: list[dict[str, str]] = []
        self.raw = b""
        self.app = FastAPI()
        self.app.post("/v1/traces")(self._take)

    async def _take(self, request: Request) -> Response:
        self.headers.append(dict(request.headers))
        self.add(await request.body())
        return Response(b"", media_type="application/x-protobuf")

    def add(self, body: bytes) -> None:
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )

        self.raw += body
        for part in ExportTraceServiceRequest.FromString(body).resource_spans:
            names = _values(part.resource.attributes)
            for scope in part.scope_spans:
                for s in scope.spans:
                    self.spans.append(
                        Span(
                            names["service.name"],
                            s.name,
                            s.trace_id.hex(),
                            s.span_id.hex(),
                            s.parent_span_id.hex(),
                            _values(s.attributes),
                            s.status.code == 2,
                        )
                    )

    def wait(self, *names: str, timeout: float = 15) -> list[Span]:
        """The spans, once there is one of each name."""
        deadline = time.monotonic() + timeout
        while missing := set(names) - {s.name for s in self.spans}:
            if time.monotonic() > deadline:
                raise AssertionError(f"no {missing} in {[s.name for s in self.spans]}")
            time.sleep(0.05)
        return self.spans


def _values(attributes) -> dict[str, Any]:
    return {a.key: getattr(a.value, a.value.WhichOneof("value")) for a in attributes}
