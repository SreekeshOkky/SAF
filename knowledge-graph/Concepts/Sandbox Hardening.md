---
kind: concept
summary: "What a sandbox is allowed, and who enforces it."
tags:
  - "saf/concept"
source:
  - "src/saf/sandbox"
---

Every run gets a new sandbox that is deleted afterwards. With Docker it has no network, no capabilities, a read-only root, a small `noexec` `/tmp`, limits on memory, CPU, processes, time and output, an unprivileged user, and a seccomp profile stricter than Docker's default.

[[sandbox-spec]] holds the definition used by the stacks, [[sandbox-docker]] writes the same settings as command-line flags, and [[sandbox-kubernetes]] expresses them as a pod. [[sandbox-subprocess]] is weaker and meant for local development. Something other than the executor enforces the shape: [[dockerproxy-policy]] with Docker, an admission policy from [[deploy-kubernetes]] on Kubernetes.

With no network, nothing can be installed at run time. `sandbox.packages` are installed beforehand by the person's own command ([[sandbox-image]]).

Mounted folders are read-only and, by default, copied without credential files or links ([[sandbox-base]]).

Files come out as text on stdout ([[sandbox-files]]). A writable host folder was avoided because it has no size limit of its own, and the code could leave links in it for the executor to follow.
