---
kind: module
summary: "Runs the compose gateway's three listeners in one process."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/serve.py"
depends_on:
  - "[[config-models]]"
  - "[[gateway-app]]"
  - "[[gateway-client]]"
  - "[[gateway-egress]]"
  - "[[gateway-tools]]"
  - "[[outputs]]"
tested_by:
  - "[[test_harness]]"
---

Starts the internal API and the egress proxy on Unix sockets, and the client API on TCP. All of them share one `SessionState` with `enforce=True`, which turns on the session and approval checks. The `local` profile starts [[gateway-app]] without it, so those checks do not apply there.
