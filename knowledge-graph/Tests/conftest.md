---
kind: test
summary: "Shared fixtures: Docker and bubblewrap probes, a server thread, short socket folders."
tags:
  - "saf/test"
source:
  - "tests/conftest.py"
tests: []
---

`requires_docker` and `requires_bwrap` skip tests when the tool is missing, so a green run on a laptop may have skipped the isolation tests; `pytest -rs` lists what was skipped. `sock_dir` exists because a Unix socket path has to fit in about 104 bytes, and pytest's own temporary folder on macOS is often longer.
