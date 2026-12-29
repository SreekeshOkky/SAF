---
kind: test
summary: "Streamed replies over real sockets."
tags:
  - "saf/test"
source:
  - "tests/test_streaming.py"
tests:
  - "[[agent-builder]]"
  - "[[agent-server]]"
  - "[[agent-turns]]"
  - "[[audit]]"
  - "[[config-models]]"
  - "[[config-package]]"
  - "[[conftest]]"
  - "[[display]]"
  - "[[fake_anthropic]]"
  - "[[gateway-client]]"
  - "[[gateway-tools]]"
  - "[[gateway-usage]]"
  - "[[remote]]"
  - "[[streaming]]"
---

Checks that text arrives while the model is still writing, and that approvals, errors and a client that leaves are handled as without streaming. It uses real servers because httpx's in-process transport collects the whole reply first.
