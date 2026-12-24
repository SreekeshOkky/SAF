---
kind: test
summary: "Rendered manifests, and the admission policy on a real API server."
tags:
  - "saf/test"
source:
  - "tests/test_kubernetes.py"
tests:
  - "[[config-loader]]"
  - "[[config-models]]"
  - "[[conftest]]"
  - "[[deploy-compose]]"
  - "[[deploy-kubernetes]]"
  - "[[sandbox-docker]]"
  - "[[sandbox-kubernetes]]"
---

The rendering tests always run. The rest need `SAF_K8S_ASSETS` to point at the envtest binaries; they apply the manifests and try many ways to weaken a sandbox pod. No kubelet runs, so the tests set the pod status themselves and nothing here proves that a pod runs under gVisor on a real node. Also checks that the root `Dockerfile` matches the one in [[deploy-compose]].
