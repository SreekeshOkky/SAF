---
kind: test
summary: "The agent's wiring to the gateway and the filtered environment."
tags:
  - "saf/test"
source:
  - "tests/test_agent.py"
tests:
  - "[[agent-builder]]"
  - "[[config-package]]"
  - "[[conftest]]"
  - "[[executor-package]]"
  - "[[gateway-package]]"
  - "[[providers]]"
  - "[[runtime]]"
---

Checks that every provider points at the gateway with the placeholder key, that key variables are dropped from the agent's environment, and that `run_python` reaches the executor over its socket (that one needs bubblewrap). Also covers the lock that stops two local sessions from sharing a runtime folder.
