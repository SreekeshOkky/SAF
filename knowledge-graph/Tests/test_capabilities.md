---
kind: test
summary: "Capabilities named in the config load, and validate reports the ones that can't."
tags:
  - "saf/test"
source:
  - "tests/test_capabilities.py"
tests:
  - "[[agent-builder]]"
  - "[[agent-capabilities]]"
  - "[[config-loader]]"
  - "[[config-package]]"
---

Builds agents with built-in and harness capabilities, and checks what `saf validate` says about unknown names, missing packages, each way to reach the host in the `local` profile and capabilities that complete the lethal trifecta. Needs `pydantic-ai-harness`, which is in the dev group.
