---
kind: module
summary: "Public names of the sandbox package."
tags:
  - "saf/sandbox"
source:
  - "src/saf/sandbox/__init__.py"
depends_on:
  - "[[sandbox-base]]"
  - "[[sandbox-docker]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_packages]]"
  - "[[test_sandbox]]"
---

Re-exports the backend interface, the staging helper and `SandboxUnavailable`, which lives in [[sandbox-docker]] but is raised by every backend.
