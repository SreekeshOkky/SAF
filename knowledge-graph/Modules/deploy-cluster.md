---
kind: module
summary: "Writes the compose file for a cluster on one host."
tags:
  - "saf/deploy"
source:
  - "src/saf/deploy/cluster.py"
depends_on:
  - "[[config-models]]"
  - "[[deploy-compose]]"
  - "[[deploy-data]]"
tested_by: []
---

Generates Redis with its access rules, the networks, and the replicated nodes. Agents share a network only with the gateways and executors only with Redis. `EXECUTOR_COMMANDS` is the full list of Redis commands an executor may send, and it has to match what [[cluster-bus]] uses.

Generated passwords and tokens are written once and reused, because running containers keep the values they started with. All nodes share one host and one Docker proxy, so this survives a node crash but not the loss of the host.
