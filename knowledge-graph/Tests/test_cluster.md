---
kind: test
summary: "Shared state, the job bus and cluster nodes against a real Redis."
tags:
  - "saf/test"
source:
  - "tests/test_cluster.py"
tests:
  - "[[agent-builder]]"
  - "[[agent-link]]"
  - "[[audit]]"
  - "[[cluster-agent]]"
  - "[[cluster-bus]]"
  - "[[cluster-client]]"
  - "[[cluster-serve]]"
  - "[[cluster-store]]"
  - "[[config-models]]"
  - "[[config-package]]"
  - "[[conftest]]"
  - "[[gateway-app]]"
  - "[[gateway-package]]"
  - "[[outputs]]"
---

Needs `redis-server`; the whole file is skipped without it. Covers the races that matter: one approval used on two gateways, an atomic budget, a job taken over from a dead executor, and a long job that must not be taken from a live one. Also covers retrying after a failed approval turn and the required client token.
