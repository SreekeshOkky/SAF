---
kind: module
summary: "Warns when one agent has all three parts of the lethal trifecta."
tags:
  - "saf/config"
source:
  - "src/saf/config/trifecta.py"
depends_on:
  - "[[agent-capabilities]]"
  - "[[config-models]]"
tested_by:
  - "[[test_harness]]"
  - "[[test_registry_graph]]"
---

Lists what the config gives the agent under private data, content others wrote, and ways to send data out; see [[Lethal Trifecta]]. Tools that need approval do not count as a way out. An MCP server's tool names are unknown until it runs, so its tools count as approved only if a pattern covers all of `<server>_*` or each allowed tool is named.

A new tool or capability that reads private data, reads outside content or sends data must be added here (`WEB_CAPABILITIES`, `SERVICE_CAPABILITIES`), or the check stays silent about it.
