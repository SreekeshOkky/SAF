---
kind: module
summary: "The client API of the compose profile, and the stack's only front door."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/client.py"
depends_on:
  - "[[audit]]"
  - "[[gateway-tools]]"
  - "[[gateway-usage]]"
  - "[[outputs]]"
  - "[[streaming]]"
  - "[[tracing]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_files]]"
  - "[[test_harness]]"
  - "[[test_streaming]]"
  - "[[test_tracing]]"
---

Creates sessions, forwards turns to the agent's socket, and records which calls the agent showed the client, so that only those can be approved ([[Approvals]]). A decision is recorded before the agent sees it. If the resumed turn fails, the approvals are dropped, because the agent has rolled the turn back. A session the gateway has forgotten gets a 404 before the agent is asked, because its model calls would be refused.

The optional bearer token covers everything except `/health`. Without a token, `browser_refusal` keeps web pages out: only `localhost` (not `*.localhost`) and IP addresses are served as the host (DNS rebinding), and an `Origin` from another site is refused. The cluster always has a token, so it has no such check. [[cluster-client]] serves the same routes for the cluster profile, so a change to the API belongs in both.

Replies carry a `files` list that is read from the output folder, never taken from the agent, which could claim any path.
