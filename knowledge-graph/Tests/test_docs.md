---
kind: test
summary: "Keeps the config reference in docs/index.html complete."
tags:
  - "saf/test"
source:
  - "tests/test_docs.py"
tests:
  - "[[config-models]]"
  - "[[config-secrets]]"
---

Compares the keys listed in the interactive docs page with the fields of `SAFConfig`. A new, renamed or removed config key fails this test until the page is updated. It checks key names only, not the defaults or descriptions shown beside them.
