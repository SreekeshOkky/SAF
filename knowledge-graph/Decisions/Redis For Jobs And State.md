---
kind: decision
summary: "One Redis serves as both queue and shared state."
tags:
  - "saf/decision"
source:
  - "docs/index.html"
  - "src/saf/cluster/store.py"
  - "src/saf/cluster/bus.py"
---

**Choice:** one Redis carries both the jobs and the shared state, instead of RabbitMQ plus Redis as in the blog post SAF is based on.

**Why:** there is one service to run and secure, and Lua scripts make approvals and budgets atomic across gateways.

**Cost:** the whole cluster depends on that Redis.

See [[cluster-store]] and [[Job Bus]].
