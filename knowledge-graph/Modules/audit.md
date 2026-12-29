---
kind: module
summary: "Append-only JSONL audit log."
tags:
  - "saf/core"
source:
  - "src/saf/audit.py"
depends_on:
  - "[[config-models]]"
tested_by:
  - "[[test_cluster]]"
  - "[[test_compose]]"
  - "[[test_files]]"
  - "[[test_harness]]"
  - "[[test_streaming]]"
---

Each component writes its own `<component>.jsonl`, or to stderr with `sink: stdout`, which the Kubernetes manifests use. The class does not redact anything: keeping keys and other secrets out is the job of each caller, so check that when adding an event. See [[Audit Log]].
