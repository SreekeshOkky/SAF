---
kind: test
summary: "Escape and failover tests against a real cluster from `saf up`."
tags:
  - "saf/test"
source:
  - "tests/test_cluster_stack.py"
tests:
  - "[[conftest]]"
  - "[[fake_anthropic]]"
  - "[[fake_collector]]"
  - "[[test_stack]]"
---

Needs Docker with gVisor. Attacks from inside an agent and an executor container, then stops a gateway and kills both executors during a job. It borrows its token, helpers and skip rule from [[test_stack]].
