---
kind: test
summary: "A full `saf run` with real processes and a real sandbox."
tags:
  - "saf/test"
source:
  - "tests/test_e2e.py"
tests:
  - "[[cli]]"
  - "[[conftest]]"
  - "[[fake_anthropic]]"
---

Runs the command in a subprocess against [[fake_anthropic]], so the code it covers ([[cli]], [[runtime]] and what they start) is not visible in its imports. It checks that the real key reached the provider on every call and never appeared in the sandbox or the audit log. It also checks that a missing key, database secret or token gives one error line and starts nothing. Skipped without Docker or bubblewrap.
