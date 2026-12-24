---
kind: module
summary: "Re-exports the agent builders."
tags:
  - "saf/agent"
source:
  - "src/saf/agent/__init__.py"
depends_on:
  - "[[agent-builder]]"
tested_by: []
---

Re-exports `build_agent` and `build_model` from [[agent-builder]]. Importing anything under `saf.agent`, even the small [[agent-link]], therefore loads Pydantic AI. The gateway pays that cost too, because it takes the node-token header name from there.
