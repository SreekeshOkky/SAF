---
kind: module
summary: "The agent's view of tools that run in the gateway."
tags:
  - "saf/agent"
source:
  - "src/saf/agent/gateway_tools.py"
depends_on:
  - "[[agent-link]]"
  - "[[providers]]"
tested_by: []
---

A Pydantic AI toolset for [[Brokered Tools]]. It lists tools from the gateway on first use and caches the list for the life of the process, so a tool that appears in the gateway later is not seen until the agent restarts.

Tools the gateway marks for approval are declared `unapproved`, which makes the run pause. That is a convenience for the honest agent; the enforcement is in [[gateway-app]]. A 422 from the gateway becomes a `ModelRetry`, so the model can correct its arguments. Any other failure is returned to the model as text.
