---
kind: module
summary: "Replies as server-sent events, on every hop."
tags:
  - "saf/core"
source:
  - "src/saf/streaming.py"
depends_on:
  - "[[tracing]]"
tested_by:
  - "[[test_streaming]]"
---

`respond` wraps a handler: without `Accept: text/event-stream` it returns the result as before, with it the turn runs in its own task and its events are sent as they come. The task goes on when the client leaves, because the gateway must still note approvals and save the history.

The reply begins after one second even without an event, so proxies see headers and keep-alive lines while the model thinks. Errors after that are `error` events.

`ask_agent` is the gateway's side. It rebuilds each event from known fields, so a compromised agent can put text in front of the client and nothing else. It also limits the whole step (`TURN_TIMEOUT`), since keep-alive lines reset any read timeout and a cluster turn must not outlive its session lock. The state checks work on the last event, which has the same body as a plain reply.
