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
  - "[[tracing]]"
tested_by:
  - "[[test_harness]]"
---

A Pydantic AI toolset for [[Brokered Tools]]. It lists tools from the gateway and asks again every few seconds, so tools of an MCP server that comes up late appear without a restart. If the gateway does not answer, the old list stays.

Tools the gateway marks for approval are declared `unapproved`, which makes the run pause. That is a convenience for the honest agent; the enforcement is in [[gateway-app]]. A 422 from the gateway becomes a `ModelRetry`, so the model can correct its arguments. Any other failure is returned to the model as text.
