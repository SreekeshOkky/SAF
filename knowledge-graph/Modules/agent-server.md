---
kind: module
summary: "The agent as a service in the compose profile."
tags:
  - "saf/agent"
source:
  - "src/saf/agent/server.py"
depends_on:
  - "[[agent-builder]]"
  - "[[agent-turns]]"
  - "[[config-models]]"
  - "[[gateway-egress]]"
  - "[[streaming]]"
  - "[[tracing]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_harness]]"
  - "[[test_streaming]]"
  - "[[test_tracing]]"
---

Listens on a Unix socket that only the gateway mounts. Sessions and their history live in this process's memory, so restarting the agent loses them; the cluster profile uses the stateless [[cluster-agent]] instead.

Sessions idle for an hour more than `approvals.timeout` are dropped, and when the table is full the least recently used idle one goes, so a client that never ends its sessions cannot lock others out. A lock per session keeps turns in order. A new prompt drops a paused turn whose approvals have expired. If egress is on, the app also starts a local TCP relay on port 3128, because HTTP clients can only use a proxy over TCP while the container's sole way out is a socket ([[Egress Allowlist]]).
