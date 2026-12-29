---
kind: module
summary: "Runs sandboxes with the docker CLI, for the local profile."
tags:
  - "saf/sandbox"
source:
  - "src/saf/sandbox/docker.py"
depends_on:
  - "[[config-models]]"
  - "[[sandbox-base]]"
  - "[[sandbox-files]]"
  - "[[sandbox-spec]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_kubernetes]]"
  - "[[test_packages]]"
  - "[[test_sandbox]]"
---

Builds the `docker run` command with the settings described in [[Sandbox Hardening]]. The flags are written out here and do not come from `create_body` in [[sandbox-spec]], so a change to the hardening has to be made in both places.

`choose_runtime` decides between gVisor and runc and refuses runc outside `local` unless the config allows it ([[gVisor Outside Local]]). The code's own limit is enforced by `timeout` inside the container (exit code 124); the longer outer limit also covers start-up.
