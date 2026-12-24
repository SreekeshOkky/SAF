---
kind: module
summary: "Counts tokens from provider responses and enforces budgets."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/usage.py"
depends_on:
  - "[[config-models]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_harness]]"
---

Reads usage from the provider's own response, plain JSON or server-sent events, so the agent cannot under-report. Providers repeat growing totals during a stream, so the largest value per field is kept. A provider that uses other field names counts as zero until they are added to `INPUT_KEYS` and `OUTPUT_KEYS`.

`Budget` is held in memory, so totals reset when the gateway restarts. [[cluster-store]] has the shared version; see [[Sessions and Budgets]].
