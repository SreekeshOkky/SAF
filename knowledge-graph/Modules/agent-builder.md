---
kind: module
summary: "Builds the Pydantic AI agent, wired to the gateway with a placeholder key."
tags:
  - "saf/agent"
source:
  - "src/saf/agent/builder.py"
depends_on:
  - "[[agent-capabilities]]"
  - "[[agent-gateway-tools]]"
  - "[[agent-history]]"
  - "[[agent-link]]"
  - "[[config-models]]"
  - "[[providers]]"
  - "[[sandbox-files]]"
  - "[[tracing]]"
tested_by:
  - "[[test_agent]]"
  - "[[test_capabilities]]"
  - "[[test_cluster]]"
  - "[[test_files]]"
  - "[[test_harness]]"
  - "[[test_history]]"
  - "[[test_packages]]"
  - "[[test_streaming]]"
---

Turns the config's `agent:` block into a Pydantic AI agent. Every model provider gets the gateway as its base URL and `PLACEHOLDER_KEY` as its key, so the agent process never needs a real one ([[Key Injection]]). Providers that Pydantic AI does not know, and xAI, are reached through the OpenAI-compatible client. Groq's SDK accepts only `httpx` clients, so it gets one; every other provider uses `httpx2`.

`CURRENT_SESSION` is a context variable set by whoever runs a turn. An HTTP hook copies it into a header on every model call, and the gateway uses it for [[Sessions and Budgets]]. A caller that forgets to set it sends `default`, which the stack profiles refuse as an unknown session.

`run_python` never runs code here. It posts to the executor's socket or, in the cluster profile, to the gateway, which queues the job. When some tool may need approval, `DeferredToolRequests` is added to the output type so that a run can end paused; see [[Approvals]]. Harness capabilities get their names from [[agent-capabilities]].
