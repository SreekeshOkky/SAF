---
kind: test
summary: "A stand-in for an OpenTelemetry collector."
tags:
  - "saf/test"
source:
  - "tests/fake_collector.py"
tests: []
---

Keeps the spans it gets in a simple form. `wait` is needed because spans are sent in batches, a few seconds after the reply.
