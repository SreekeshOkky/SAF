---
kind: module
summary: "The Redis job stream between gateways and executors."
tags:
  - "saf/cluster"
source:
  - "src/saf/cluster/bus.py"
depends_on:
  - "[[gateway-app]]"
tested_by:
  - "[[test_cluster]]"
---

Implements the [[Job Bus]]. The gateway adds a job and waits on a result key; executors read the stream as a consumer group and renew their claim while a job runs. A job whose executor stops renewing is claimed by another, so delivery is at least once.

The worker sends only a small set of Redis commands, and the executors' Redis user is limited to exactly those in `EXECUTOR_COMMANDS` of [[deploy-cluster]]. A new command used here fails with a permission error in a real cluster until it is added there and in the ACL example in `docs/cluster.md`.
