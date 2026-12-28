---
kind: test
summary: "The compose profile's parts, without Docker."
tags:
  - "saf/test"
source:
  - "tests/test_compose.py"
tests:
  - "[[agent-server]]"
  - "[[audit]]"
  - "[[cli]]"
  - "[[config-models]]"
  - "[[config-package]]"
  - "[[conftest]]"
  - "[[deploy-compose]]"
  - "[[dockerproxy-app]]"
  - "[[dockerproxy-policy]]"
  - "[[dockerproxy-stage]]"
  - "[[executor-package]]"
  - "[[gateway-client]]"
  - "[[gateway-egress]]"
  - "[[gateway-package]]"
  - "[[gateway-usage]]"
  - "[[sandbox-docker]]"
  - "[[sandbox-engine]]"
  - "[[sandbox-package]]"
  - "[[sandbox-spec]]"
---

Covers the Docker proxy's policy and staging, token counting, budgets, egress rules, the client API and the rendered compose file, including which services get networks and secrets. When you change the sandbox's settings or the proxy, start here: it runs in seconds, while [[test_stack]] needs a real stack.
