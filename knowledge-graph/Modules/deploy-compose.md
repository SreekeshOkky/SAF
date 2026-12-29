---
kind: module
summary: "Writes the compose stack, and shared helpers for the cluster one."
tags:
  - "saf/deploy"
source:
  - "src/saf/deploy/compose.py"
depends_on:
  - "[[config-models]]"
  - "[[deploy-cluster]]"
  - "[[deploy-data]]"
  - "[[outputs]]"
  - "[[saf-package]]"
  - "[[sandbox-image]]"
  - "[[sandbox-spec]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_files]]"
  - "[[test_image_lock]]"
  - "[[test_kubernetes]]"
  - "[[test_registry_graph]]"
  - "[[test_stack]]"
---

Turns the config into `.saf/compose.yaml`, a resolved config holding only file paths for secrets, and the seccomp profile. The isolation in [[Trust Zones]] is decided here: which service gets a network, which gets secrets, and which two services mount each socket volume.

The Docker proxy runs as root without capabilities and shares folders through group 0. A one-shot `init` service sets the ownership. Each service sees only its own audit folder, so a compromised one cannot rewrite another's record.

Compose does not notice a changed file behind a mount, so `_label_inputs` labels each service with a keyed digest of the config and secrets it reads. `saf up` then replaces exactly those services.

`render` hands over to [[deploy-cluster]] for the cluster profile, and that module reuses the private helpers here. The image installs `deploy/image/requirements.txt`, which `scripts/image_lock.py` writes from `uv.lock`; run it after every change to the lock, or `test_image_lock` fails. The Dockerfile text must match the root `Dockerfile`, which [[test_kubernetes]] checks.
