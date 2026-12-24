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
---

Re-exports `Executor`, `Job` and `create_app` from [[executor-app]].
