---
kind: test
summary: "sandbox.packages: accepted entries, the proxy's rules and a real build."
tags:
  - "saf/test"
source:
  - "tests/test_packages.py"
tests:
  - "[[agent-builder]]"
  - "[[config-models]]"
  - "[[config-package]]"
  - "[[conftest]]"
  - "[[deploy-kubernetes]]"
  - "[[dockerproxy-app]]"
  - "[[dockerproxy-policy]]"
  - "[[executor-app]]"
  - "[[executor-package]]"
  - "[[sandbox-docker]]"
  - "[[sandbox-image]]"
  - "[[sandbox-package]]"
  - "[[sandbox-spec]]"
---

Refuses pip options, URLs and paths as packages, checks that the Docker proxy allows only the built image and never pulls it, and, with Docker, builds an image from PyPI and imports the package in a sandbox.
