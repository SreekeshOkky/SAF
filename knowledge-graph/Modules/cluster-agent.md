---
kind: module
summary: "A stateless agent node."
tags:
  - "saf/cluster"
source:
  - "src/saf/cluster/agent.py"
depends_on:
  - "[[agent-builder]]"
  - "[[agent-link]]"
  - "[[agent-turns]]"
  - "[[config-models]]"
  - "[[streaming]]"
  - "[[tracing]]"
tested_by:
  - "[[test_cluster]]"
---

Each `POST /turn` brings the session's history and pending calls and returns the new ones, so any node can serve any turn and losing one loses no session. The node token is checked on every route but `/health`. Nodes hold no keys and no Redis credentials. Turn logic comes from [[agent-turns]], the agent itself from [[agent-builder]].
