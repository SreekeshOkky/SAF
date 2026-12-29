---
kind: module
summary: "The client API on a cluster gateway node."
tags:
  - "saf/cluster"
source:
  - "src/saf/cluster/client.py"
depends_on:
  - "[[agent-link]]"
  - "[[audit]]"
  - "[[cluster-store]]"
  - "[[gateway-client]]"
  - "[[outputs]]"
  - "[[streaming]]"
  - "[[tracing]]"
tested_by:
  - "[[test_cluster]]"
---

Same routes as [[gateway-client]], but sessions live in Redis and each turn is sent to any agent node with the history attached. A lock allows one turn per session across all gateways; a second one gets a 409. The lock outlives the agent request, and if it still expires the result is saved anyway.

When the agent call fails after approvals were given, the calls go back to waiting, so the person can decide again. This differs from the compose profile, where the turn is rolled back. When the approvals expired instead, the next prompt tells the agent node to drop the paused turn.

Files are read from the folder that `saf up` mounts into every gateway. On Kubernetes there is no such folder, so `sandbox.files` is refused there.
