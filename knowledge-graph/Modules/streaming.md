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

`ask_agent` is the gateway's side. It rebuilds each event from known fields, so a compromised agent can put text in front of the client and nothing else. The state checks work on the last event, which has the same body as a plain reply.
