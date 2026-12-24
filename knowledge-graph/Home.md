---
kind: home
summary: "Start here: what SAF is and how this vault is organised."
tags:
  - "saf/home"
---

SAF (Sandboxed Agent Framework) runs a Pydantic AI agent behind real trust boundaries, set up from one `config.yaml`. Its one rule: the agent never holds an API key, an internet route or the Docker socket.

## Start with the ideas
- [[Trust Zones]]: which process holds what
- [[Deployment Profiles]]: `local`, `compose` and `cluster`, and what each one enforces
- [[Key Injection]], [[Approvals]], [[Brokered Tools]], [[Sessions and Budgets]], [[Egress Allowlist]]
- [[Sandbox Hardening]], [[Job Bus]], [[Lethal Trifecta]], [[Audit Log]]

## Follow a request
1. [[cli]] starts everything and sends the prompt. In `local` it goes through [[runtime]]; in a stack through [[remote]] and [[gateway-client]] or [[cluster-client]].
2. [[agent-turns]] runs the turn with the agent from [[agent-builder]].
3. [[gateway-app]] adds the key to model calls and runs brokered tools.
4. [[executor-app]] runs `run_python` jobs in a sandbox from [[sandbox-base]]; in a cluster they arrive over [[cluster-bus]].

## Modules by area
- Config: [[config-models]], [[config-loader]], [[config-trifecta]]
- Gateway: [[gateway-app]], [[gateway-tools]], [[gateway-egress]], [[gateway-usage]]
- Sandboxes: [[sandbox-spec]], [[dockerproxy-app]], [[dockerproxy-policy]]
- Deployment: [[deploy-compose]], [[deploy-cluster]], [[deploy-kubernetes]]

## Decisions
[[Gateway Holds All Keys]], [[Approvals Cover One Exact Call]], [[Docker Proxy Allows One Container Shape]], [[gVisor Outside Local]], [[Unix Sockets Between Containers]], [[Redis For Jobs And State]], [[Cluster Client Token Is Required]], [[Registry Saves Need Approval]], [[Graph Is Read-Only]]

## Tests
Fast, no Docker needed: [[test_compose]], [[test_config]], [[test_gateway]], [[test_harness]]. Real stacks and escape attempts: [[test_stack]], [[test_cluster_stack]], [[test_data_stack]].

`depends_on`, `tests` and `tested_by` in the notes are generated from the imports by `scripts/graph_sync.py`. The text is written by hand, so if a note and the code disagree, trust the code.
