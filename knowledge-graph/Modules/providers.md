---
kind: module
summary: "Known model providers, how each authenticates, and which paths may use a key."
tags:
  - "saf/core"
source:
  - "src/saf/providers.py"
depends_on: []
tested_by:
  - "[[test_agent]]"
  - "[[test_gateway]]"
  - "[[test_tracing]]"
---

The table of upstreams behind [[Key Injection]]. `INFERENCE_PATHS` limits the key to inference and token counting; widening it lets a compromised agent use account endpoints with your key. `allows` also refuses `%`, backslashes and dot segments, so an encoded path cannot slip past the patterns.

An override in the config replaces only the fields it names. The exception is `requires_key: false`, which also drops the built-in key variable, so a self-hosted server is never sent the real provider's key. The header names shared by the agent and the gateway are defined here too.
