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
  - "[[test_audit]]"
  - "[[test_cluster]]"
  - "[[test_compose]]"
  - "[[test_files]]"
  - "[[test_harness]]"
  - "[[test_streaming]]"
---

Each component writes its own `<component>.jsonl`, or to stderr with `sink: stdout`, which the Kubernetes manifests use. The class does not redact anything: keeping keys and other secrets out is the job of each caller, so check that when adding an event. See [[Audit Log]].

A full file is renamed to `<component>.jsonl.1` and the oldest is deleted (`gateway.audit.max_bytes`, `keep`). The gateways of a cluster write to one file, so each write locks the file itself and checks that the name still points to it.

`on_write` also sees every record; [[tracing]] uses it.
