---
kind: test
summary: "Config defaults, validation errors and the example files."
tags:
  - "saf/test"
source:
  - "tests/test_config.py"
tests:
  - "[[config-models]]"
  - "[[config-package]]"
---

Pins the safe defaults, the rejection of literal secrets and unknown keys, and what each profile requires. It also loads every config in `examples/`, so a schema change that breaks an example fails here.
