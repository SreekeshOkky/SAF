---
kind: module
summary: "Sessions, approvals, history and budgets in Redis."
tags:
  - "saf/cluster"
source:
  - "src/saf/cluster/store.py"
depends_on:
  - "[[config-models]]"
  - "[[gateway-tools]]"
tested_by:
  - "[[test_cluster]]"
---

The shared version of `SessionState` and `Budget` from [[gateway-tools]] and [[gateway-usage]]. Checks that also change something run as Lua scripts, so two gateways cannot both use one approval or both spend the last request of a budget. Conversations are stored here too, which lets agent nodes stay stateless.

Pending approvals expire after `approvals.timeout`, and session keys after an hour more than that without use.
