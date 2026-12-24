---
kind: test
summary: "Mount scrubbing and isolation of the local backends."
tags:
  - "saf/test"
source:
  - "tests/test_sandbox.py"
tests:
  - "[[config-models]]"
  - "[[conftest]]"
  - "[[sandbox-docker]]"
  - "[[sandbox-package]]"
  - "[[sandbox-subprocess]]"
---

Checks which files are left out of mounts, the hardened docker command, and then the real isolation (network, read-only root, environment, `/tmp` size, time, output and memory limits) on whichever of Docker and bubblewrap is present. With neither, the isolation tests do not run.
