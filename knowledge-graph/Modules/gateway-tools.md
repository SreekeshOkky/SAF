---
kind: module
summary: "Tool registry of the gateway, plus in-memory sessions and approvals."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/tools.py"
depends_on:
  - "[[config-models]]"
  - "[[gateway-github]]"
  - "[[gateway-graph]]"
  - "[[gateway-registry]]"
tested_by:
  - "[[test_files]]"
  - "[[test_harness]]"
  - "[[test_registry_graph]]"
  - "[[test_streaming]]"
  - "[[test_tracing]]"
---

`GatewayTools` collects the GitHub, registry, graph and MCP tools under one list ([[Brokered Tools]]). A service that is down does not stop the gateway: databases are tried again when a tool is called, while an MCP server, whose tools are unknown until it answers, is tried again on a timer. MCP tool names are made safe for model providers, and names that are too long or taken are skipped and reported.

`SessionState` records the sessions clients created and the [[Approvals]] they gave, matched by a digest of the tool and its arguments and used once. [[cluster-store]] implements the same behaviour in Redis and shares `args_digest`; keep the two in step.
