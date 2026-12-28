---
kind: module
summary: "Writes the Kubernetes manifests and secrets for the cluster profile."
tags:
  - "saf/deploy"
source:
  - "src/saf/deploy/kubernetes.py"
depends_on:
  - "[[config-models]]"
  - "[[deploy-cluster]]"
  - "[[sandbox-kubernetes]]"
  - "[[sandbox-spec]]"
tested_by:
  - "[[test_files]]"
  - "[[test_kubernetes]]"
  - "[[test_packages]]"
  - "[[test_registry_graph]]"
---

`saf k8s` writes `saf.yaml`, without secret values, and `secrets.yaml` with mode 0600. Running it again reuses the generated passwords found in the old secrets file.

There is no Docker proxy on Kubernetes. Its place is taken by an admission policy that refuses any pod in the sandbox namespace weaker than the one from [[sandbox-kubernetes]], whoever creates it, along with deny-by-default network policies and a service account that can do little else. The network policies work only if the cluster's network plugin enforces them. Without `api_server_cidr`, executors may reach any address on ports 443 and 6443.
