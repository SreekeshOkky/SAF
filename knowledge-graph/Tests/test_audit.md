---
kind: test
summary: "The audit log stays under its limit, also with several writers."
tags:
  - "saf/test"
source:
  - "tests/test_audit.py"
tests:
  - "[[audit]]"
  - "[[config-models]]"
---

Four processes write to one small log at once, because the gateways of a cluster share a folder.
