---
kind: module
summary: "How the agent reaches the gateway: a Unix socket, or a URL with the node token."
tags:
  - "saf/agent"
source:
  - "src/saf/agent/link.py"
depends_on: []
tested_by:
  - "[[test_cluster]]"
  - "[[test_harness]]"
  - "[[test_tracing]]"
---

`Link` hides the difference between the profiles: `local` and `compose` use Unix sockets, `cluster` uses an internal network where each request carries the node token. The token is left out of the object's `repr` so it does not end up in logs.

There are two transports because Pydantic AI's model clients use `httpx2` while SAF's own calls use `httpx`. `NODE_TOKEN_HEADER` is defined here and checked by the gateway and the agent nodes.
