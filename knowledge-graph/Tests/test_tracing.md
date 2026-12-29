---
kind: test
summary: "One trace over real sockets, and what a hostile agent cannot do to it."
tags:
  - "saf/test"
source:
  - "tests/test_tracing.py"
tests:
  - "[[agent-link]]"
  - "[[agent-server]]"
  - "[[config-models]]"
  - "[[config-package]]"
  - "[[conftest]]"
  - "[[fake_anthropic]]"
  - "[[fake_collector]]"
  - "[[gateway-app]]"
  - "[[gateway-client]]"
  - "[[gateway-egress]]"
  - "[[gateway-github]]"
  - "[[gateway-tools]]"
  - "[[providers]]"
  - "[[tracing]]"
---

Runs the client API, agent and gateway on real sockets with a fake model and a fake collector. Checks the parents of the spans, that content stays out by default, and that no trace header reaches the model provider.
