---
kind: module
summary: "Reads config.yaml and applies the checks that span several blocks."
tags:
  - "saf/config"
source:
  - "src/saf/config/loader.py"
depends_on:
  - "[[agent-capabilities]]"
  - "[[config-models]]"
  - "[[config-secrets]]"
  - "[[config-trifecta]]"
  - "[[providers]]"
  - "[[sandbox-base]]"
tested_by:
  - "[[test_capabilities]]"
  - "[[test_kubernetes]]"
---

Loads the file, refuses literal secrets, validates it against [[config-models]], and then checks what a single field cannot: the provider has an upstream, the profile allows the backend, tools name credentials that exist, and stdio MCP servers stay in `local`, where they would not sit beside a stack's keys. Capability names are checked with [[agent-capabilities]]; a missing package is only a warning for a stack, whose agent runs in the SAF image.

Problems that make the config unusable raise `ConfigError`; risks and missing keys become warnings, including the [[Lethal Trifecta]] check. `check_credentials` and `check_mounts` exist because most processes must not see secrets, and most containers lack the mounted folders. Relative secret files are anchored to the config's folder.
