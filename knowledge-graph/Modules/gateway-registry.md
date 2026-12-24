---
kind: module
summary: "The script registry: scripts found again by intent, in Postgres with pgvector."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/registry.py"
depends_on:
  - "[[config-models]]"
  - "[[gateway-github]]"
  - "[[providers]]"
tested_by:
  - "[[test_registry_graph]]"
---

Stores scripts with an embedding of what they were for, separated by namespace, with the saving session and the code's hash. Saving needs approval by default ([[Registry Saves Need Approval]]).

Searches compare only entries embedded with the current model, so after changing `embedding` the older scripts are invisible until `saf registry reindex`. The table fixes the number of dimensions, and start-up fails if the config disagrees. Above 2000 dimensions there is no index and the search is exact. Results are whole scripts or nothing. Embedding calls go straight to the provider and are not counted against budgets.
