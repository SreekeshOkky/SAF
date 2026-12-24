---
kind: concept
summary: "The three ways to run SAF, and what each one enforces."
tags:
  - "saf/concept"
source:
  - "src/saf/runtime.py"
  - "src/saf/deploy"
---

The same config can run in three ways.

- **`local`**: three processes on your machine, started by [[runtime]]. Model-written code is sandboxed, but all three processes run as your user and the agent has your network, so this is not a boundary against a compromised agent process.
- **`compose`**: a hardened container per zone, written by [[deploy-compose]]. Only the gateway has a network; the others talk over Unix sockets ([[Unix Sockets Between Containers]]).
- **`cluster`**: several gateways, agents and executors around one Redis, on one host with [[deploy-cluster]] or on Kubernetes with [[deploy-kubernetes]]. The nodes are in [[cluster-serve]].

Some checks exist only in some profiles. Egress rules, the client token and gateway-side approvals do not apply in `local`, and `run_python` approval is enforced outside the agent only in `cluster`.
