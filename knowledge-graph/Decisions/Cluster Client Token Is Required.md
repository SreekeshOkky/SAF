---
kind: decision
summary: "The cluster client API always needs its own token."
tags:
  - "saf/decision"
source:
  - "docs/index.html"
  - "src/saf/cluster/serve.py"
---

**Choice:** cluster gateways refuse to start without a client token that differs from the node token, instead of trusting the internal network.

**Why:** the client API records approvals, and agents share a network with it. Without a token they never get, an agent could approve its own calls.

**Cost:** every client needs the token. `saf up` and `saf k8s` generate one if the config has none.

See [[cluster-serve]] and [[Approvals]].
