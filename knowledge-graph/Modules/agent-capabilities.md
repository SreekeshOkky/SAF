---
kind: module
summary: "Resolves the names in `agent.capabilities`, including the harness package's."
tags:
  - "saf/agent"
source:
  - "src/saf/agent/capabilities.py"
depends_on: []
tested_by:
  - "[[test_capabilities]]"
---

Pydantic AI knows only its own capabilities by name. This module offers it the ones in `pydantic-ai-harness` and any that installed packages publish as entry points. Harness names point at their targets as text, because importing every one would fail on extras that are not installed.

`check` tells an unknown name from a missing package, which [[config-loader]] reports differently. A name Pydantic AI already uses keeps its meaning.

Capabilities run in the agent process, not in the sandbox, and `approvals.ask` does not cover them.
