---
kind: module
summary: "The brokered GitHub tool, with scope and repository checks."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/github.py"
depends_on:
  - "[[config-models]]"
tested_by:
  - "[[test_harness]]"
  - "[[test_registry_graph]]"
  - "[[test_tracing]]"
---

Runs GitHub calls with a token the agent never sees. Each call is checked against the allowed scopes and repositories before anything is sent. Dot segments are refused in repository names and file paths because the HTTP client would collapse them into another repository, and search queries may not name repositories or owners.

Arguments are validated again here, since the agent is not trusted to have done it. `ToolError` and `MAX_RESULT` are defined in this module and used by the registry and the graph as well. Adding a write operation means reviewing `DEFAULT_ASK` in [[config-models]] and [[config-trifecta]].
