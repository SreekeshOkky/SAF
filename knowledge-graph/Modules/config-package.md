---
kind: module
summary: "Public names of the config package."
tags:
  - "saf/config"
source:
  - "src/saf/config/__init__.py"
depends_on:
  - "[[config-loader]]"
  - "[[config-models]]"
  - "[[config-secrets]]"
tested_by:
  - "[[test_agent]]"
  - "[[test_capabilities]]"
  - "[[test_cluster]]"
  - "[[test_compose]]"
  - "[[test_config]]"
  - "[[test_files]]"
  - "[[test_gateway]]"
  - "[[test_harness]]"
  - "[[test_history]]"
  - "[[test_image_lock]]"
  - "[[test_packages]]"
  - "[[test_registry_graph]]"
  - "[[test_streaming]]"
  - "[[test_tracing]]"
---

Re-exports the loader, the main models and the secret types, so other code can import from `saf.config`. Importing it also loads [[config-loader]].
