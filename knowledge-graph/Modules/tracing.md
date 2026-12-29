---
kind: module
summary: "OpenTelemetry traces of each turn, sent only by the gateway."
tags:
  - "saf/core"
source:
  - "src/saf/tracing.py"
depends_on:
  - "[[agent-link]]"
  - "[[config-models]]"
tested_by:
  - "[[test_tracing]]"
---

Two sources, one trace. `GatewayTracing.event` turns each audit record into a span, so the gateway's spans need no code of their own: a new audit event is traced as well, and like the record it must hold no secrets. The agent records its run with Pydantic AI's `Instrumentation` and posts it to the gateway, because it has no network.

What keeps a hostile agent from faking the picture: `relay` sets the service name on whatever the agent sends, the gateway samples every span whatever the `traceparent` says, and model, tool and job records are traced even without a parent.

The SDK is an optional extra, imported only when `tracing` is set. Everything else in the module needs only the OpenTelemetry API, which Pydantic AI already depends on.

The text of an error can quote what a tool returned, so without `content` only its type is sent (`_error_type`); the audit log keeps it. `_shorten` keeps long values valid JSON and drops the oldest messages first. `egress.*` spans have no session, because the CONNECT proxy in [[gateway-egress]] can't tell whose connection it is.
