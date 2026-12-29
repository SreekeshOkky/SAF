---
kind: module
summary: "Public names of the gateway package."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/__init__.py"
depends_on:
  - "[[gateway-app]]"
tested_by:
  - "[[test_agent]]"
  - "[[test_cluster]]"
  - "[[test_compose]]"
  - "[[test_gateway]]"
  - "[[test_harness]]"
---

Re-exports `create_app` and `resolve_keys` from [[gateway-app]]. Any import from the package loads that app, which includes the agent's [[agent-link]].
