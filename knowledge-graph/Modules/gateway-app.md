---
kind: module
summary: "The gateway's internal API: model proxy, tool calls and, in a cluster, job intake."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/app.py"
depends_on:
  - "[[agent-link]]"
  - "[[audit]]"
  - "[[config-models]]"
  - "[[config-secrets]]"
  - "[[gateway-github]]"
  - "[[gateway-tools]]"
  - "[[gateway-usage]]"
  - "[[providers]]"
  - "[[tracing]]"
tested_by:
  - "[[test_cluster]]"
  - "[[test_registry_graph]]"
  - "[[test_tracing]]"
---

The process that holds the keys. The model proxy checks the provider, the path, the session and the budget, in that order, then removes the agent's auth headers and adds the real key ([[Key Injection]]). Responses are streamed through while [[gateway-usage]] counts tokens; the count is added when the stream ends, so a call already in flight can overshoot a budget.

`/tools/<name>` runs [[Brokered Tools]] and uses up a matching approval first. Failures that may contain host names go to the audit log, and the agent is told only the error type. `/jobs` exists only when a job bus is passed in, as in the cluster profile, where `run_python` approval is enforced here too.

State and budget can be the in-memory classes or the Redis ones from [[cluster-store]]. The `_a` helper awaits a value only if needed, which is how one app serves both.
