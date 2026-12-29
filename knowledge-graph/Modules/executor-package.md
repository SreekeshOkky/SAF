---
kind: module
summary: "Public names of the executor package."
tags:
  - "saf/executor"
source:
  - "src/saf/executor/__init__.py"
depends_on:
  - "[[executor-app]]"
tested_by:
  - "[[test_agent]]"
  - "[[test_compose]]"
  - "[[test_files]]"
  - "[[test_packages]]"
---

Re-exports `Executor`, `Job` and `create_app` from [[executor-app]].
