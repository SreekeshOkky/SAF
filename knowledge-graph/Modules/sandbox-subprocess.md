---
kind: module
summary: "Bubblewrap backend for quick runs on Linux without Docker."
tags:
  - "saf/sandbox"
source:
  - "src/saf/sandbox/subprocess.py"
depends_on:
  - "[[config-models]]"
  - "[[sandbox-base]]"
  - "[[sandbox-docker]]"
  - "[[sandbox-files]]"
tested_by:
  - "[[test_sandbox]]"
---

Isolates with Linux namespaces and rlimits. It is weaker than Docker: it shares the host kernel, has no PID limit, and its `/tmp` allows execution. Bubblewrap 0.9 or newer is required so that `/tmp` can be capped. The stack profiles do not accept this backend.

`allow_unsandboxed` runs the code with no isolation when bubblewrap is missing. It exists only for tests.
