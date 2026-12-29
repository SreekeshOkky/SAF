---
kind: module
summary: "The allowlisting CONNECT proxy for agent-side tools."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/egress.py"
depends_on:
  - "[[audit]]"
  - "[[config-models]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_tracing]]"
---

Implements the [[Egress Allowlist]]. It resolves the name itself, refuses it if any address is private, and connects to the address it checked, so DNS cannot change in between. It does not look inside TLS. In a cluster it listens on TCP and wants the node token as proxy credentials.

`relay_tcp_to_unix` is the other half and runs in the agent container ([[agent-server]]).
