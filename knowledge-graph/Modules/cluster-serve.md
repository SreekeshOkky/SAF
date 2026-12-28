---
kind: module
summary: "Entry points of the gateway, agent and executor nodes."
tags:
  - "saf/cluster"
source:
  - "src/saf/cluster/serve.py"
depends_on:
  - "[[agent-link]]"
  - "[[cluster-agent]]"
  - "[[cluster-bus]]"
  - "[[cluster-client]]"
  - "[[cluster-store]]"
  - "[[config-models]]"
  - "[[executor-app]]"
  - "[[executor-package]]"
  - "[[gateway-app]]"
  - "[[gateway-egress]]"
  - "[[outputs]]"
  - "[[sandbox-kubernetes]]"
tested_by:
  - "[[test_cluster]]"
---

Builds each node from the config and starts its servers. A gateway refuses to start without a client token, or if that token equals the node token, because agents share a network with the client API ([[Cluster Client Token Is Required]]).

An agent node puts the node token into its proxy variables, so web tools go through the [[Egress Allowlist]]. An executor touches a file every few seconds while Redis answers, and the container's health check looks at the file's age. The port numbers and file path here are repeated in the manifests and compose files written by the deploy modules.
