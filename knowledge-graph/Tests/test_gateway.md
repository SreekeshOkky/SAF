---
kind: test
summary: "Key injection and the limits on it."
tags:
  - "saf/test"
source:
  - "tests/test_gateway.py"
tests:
  - "[[config-package]]"
  - "[[gateway-package]]"
  - "[[providers]]"
---

Uses a mock provider to check that the agent's auth headers are removed, the real key is added only on inference paths, keys in the query string are dropped, and the audit log has no keys. It also covers how config overrides combine with the built-in providers.
