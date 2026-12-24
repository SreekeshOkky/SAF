---
kind: test
summary: "The registry and graph databases inside a real stack."
tags:
  - "saf/test"
source:
  - "tests/test_data_stack.py"
tests:
  - "[[conftest]]"
  - "[[fake_anthropic]]"
  - "[[test_stack]]"
---

Needs Docker with gVisor and both database images. Calls the tools from inside the agent container, checks that only the gateway can reach the databases, that passwords stay out of the config, that a huge graph query leaves the gateway running, and that data survives `saf down`.
