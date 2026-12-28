---
kind: test
summary: "Approvals, GitHub, MCP and the trifecta check."
tags:
  - "saf/test"
source:
  - "tests/test_harness.py"
tests:
  - "[[agent-builder]]"
  - "[[agent-gateway-tools]]"
  - "[[agent-link]]"
  - "[[agent-server]]"
  - "[[agent-turns]]"
  - "[[approve]]"
  - "[[audit]]"
  - "[[config-models]]"
  - "[[config-package]]"
  - "[[config-trifecta]]"
  - "[[conftest]]"
  - "[[gateway-client]]"
  - "[[gateway-github]]"
  - "[[gateway-package]]"
  - "[[gateway-serve]]"
  - "[[gateway-tools]]"
  - "[[gateway-usage]]"
---

Runs the agent and the gateway together over a socket with scripted models. The key cases are a compromised agent that skips the approval, changed arguments after approval, a resumed turn that fails, and repository names that try to climb out of the allowed list.
