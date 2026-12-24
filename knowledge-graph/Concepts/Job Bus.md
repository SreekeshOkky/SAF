---
kind: concept
summary: "How sandbox jobs reach executors in a cluster."
tags:
  - "saf/concept"
source:
  - "src/saf/cluster/bus.py"
---

In the cluster profile a `run_python` call goes from the agent to a gateway, which checks the session and any approval and puts the job on a Redis stream ([[cluster-bus]]). One executor takes it, renews its claim while it runs, and pushes the result to a key the gateway waits on.

If the executor dies, another claims the job after `cluster.job_grace` seconds without a renewal. A job can therefore run twice, when an executor dies after running it and before replying. Sandboxed code has no outside effects, so this is usually harmless. Gateways wait long enough for the second run (`job_wait` in [[config-models]]).
