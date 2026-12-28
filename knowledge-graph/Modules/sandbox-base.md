---
kind: module
summary: "Shared by all backends: results, mount scrubbing, output caps, backend choice."
tags:
  - "saf/sandbox"
source:
  - "src/saf/sandbox/base.py"
depends_on:
  - "[[config-models]]"
  - "[[sandbox-docker]]"
  - "[[sandbox-engine]]"
  - "[[sandbox-files]]"
  - "[[sandbox-subprocess]]"
tested_by: []
---

`stage_mount` makes the scrubbed copy of a mount: credential files and folders are left out, and so is every symlink, since it could point outside the mount. A mount that is itself inside a credential folder is refused. The lists go by file name, so a secret in an ordinary file is still copied. With `scrub: false` the original folder is mounted.

`run_process` captures capped output and enforces the outer time limit. `make_backend` picks the Docker CLI, the Docker Engine API or bubblewrap; the Kubernetes backend is created by [[cluster-serve]] instead.

With `sandbox.files`, stdout is split at a marker by `Capture` from [[sandbox-files]].
