---
kind: test
summary: "Escape tests against a real compose stack."
tags:
  - "saf/test"
source:
  - "tests/test_stack.py"
tests:
  - "[[conftest]]"
  - "[[deploy-compose]]"
  - "[[fake_anthropic]]"
  - "[[fake_collector]]"
---

Each test plays an attacker who controls the sandbox, the agent container or the executor container and checks that the next boundary holds. Needs Docker with gVisor, and is slow the first time because it builds the image. It drives everything through `saf` commands and `docker exec`, so its generated links show only test helpers although it covers the whole stack.
