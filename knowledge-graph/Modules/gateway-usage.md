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
  - "[[test_files]]"
  - "[[test_harness]]"
  - "[[test_streaming]]"
---

Reads usage from the provider's own response, plain JSON or server-sent events, so the agent cannot under-report. Providers repeat growing totals during a stream, so the largest value per field is kept. Only the provider's usage objects are read, not the model's output, which could hold the same names. A reply without a count is estimated from its size, and so is one the agent stopped reading early; otherwise leaving the count out would make a call free. Embedding calls get no output estimate, because their long encoded vectors are not text. A provider that uses other field names is estimated too, until they are added to `INPUT_KEYS` and `OUTPUT_KEYS`.

`Budget` is held in memory, so totals reset when the gateway restarts. [[cluster-store]] has the shared version; see [[Sessions and Budgets]].
