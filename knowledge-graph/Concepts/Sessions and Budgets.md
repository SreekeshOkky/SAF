---
kind: concept
summary: "Why only client-created sessions count, and how spending is capped."
tags:
  - "saf/concept"
source:
  - "src/saf/gateway/usage.py"
  - "src/saf/cluster/store.py"
---

Clients create sessions through the gateway, and in the stack profiles the gateway refuses model and tool calls for any other session id. That is what makes budgets hold: a compromised agent cannot invent a new session to get a fresh one.

`gateway.budgets` caps model calls and tokens per session and tokens in total. [[gateway-usage]] counts from the provider's responses and estimates when they hold no count. In a cluster the numbers are in Redis ([[cluster-store]]) and shared by all gateways. The check runs before a call and the tokens are added after it, so the last call can go over the limit. Embedding calls made by [[gateway-registry]] are not counted.
