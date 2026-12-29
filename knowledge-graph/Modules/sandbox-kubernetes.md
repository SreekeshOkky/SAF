---
kind: module
summary: "Runs each sandbox as a pod under gVisor."
tags:
  - "saf/sandbox"
source:
  - "src/saf/sandbox/kubernetes.py"
depends_on:
  - "[[config-models]]"
  - "[[sandbox-base]]"
  - "[[sandbox-docker]]"
  - "[[sandbox-files]]"
  - "[[sandbox-spec]]"
tested_by:
  - "[[test_kubernetes]]"
---

Creates a pod and a ConfigMap with the code, owned by the pod so that both disappear together. The pod's shape must satisfy the admission policy in [[deploy-kubernetes]]; change them together.

A deadline stops a pod whose executor died, and a periodic sweep removes old ones. Differences from Docker: no mounts, no `sandbox.packages`, a `/tmp` that is not `noexec`, no PID limit of its own, and stdout and stderr arrive as one stream.
