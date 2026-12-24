---
kind: decision
summary: "A small proxy stands between the executor and Docker."
tags:
  - "saf/decision"
source:
  - "docs/index.html"
  - "src/saf/dockerproxy"
---

**Choice:** a small proxy holds the Docker socket and lets through one kind of container, instead of mounting the socket in the executor.

**Why:** the raw socket amounts to root on the host. With the proxy, a compromised executor gains little.

**Cost:** the proxy is now the most trusted part of SAF, so it has to stay small and well tested.

See [[dockerproxy-policy]] and [[dockerproxy-stage]]. On Kubernetes an admission policy takes this role ([[deploy-kubernetes]]).
