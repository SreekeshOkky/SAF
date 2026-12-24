---
kind: decision
summary: "Compose services talk over sockets, not a network."
tags:
  - "saf/decision"
source:
  - "docs/index.html"
  - "src/saf/deploy/compose.py"
---

**Choice:** in `compose`, services talk over Unix sockets on private volumes instead of a shared network.

**Why:** the agent and the executor then need no network at all, and each link is mounted only by its two ends.

**Cost:** gVisor does not connect Unix sockets across containers by default, so SAF's own services run under runc. They run no model-written code.

See [[deploy-compose]]. The cluster profile uses private networks and a node token instead.
