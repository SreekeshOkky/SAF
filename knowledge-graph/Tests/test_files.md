---
kind: test
summary: "sandbox.files, from hostile names to real sandboxes."
tags:
  - "saf/test"
source:
  - "tests/test_files.py"
tests:
  - "[[agent-builder]]"
  - "[[audit]]"
  - "[[config-models]]"
  - "[[config-package]]"
  - "[[conftest]]"
  - "[[deploy-compose]]"
  - "[[deploy-kubernetes]]"
  - "[[dockerproxy-app]]"
  - "[[executor-app]]"
  - "[[executor-package]]"
  - "[[gateway-client]]"
  - "[[gateway-tools]]"
  - "[[gateway-usage]]"
  - "[[outputs]]"
  - "[[sandbox-engine]]"
  - "[[sandbox-files]]"
  - "[[sandbox-spec]]"
---

Checks the splitting of stdout, unsafe names, forged lines, planted links, the size limits, and that the container's shape stays the same. With Docker or bubblewrap it also runs real sandboxes, including one that times out and one that kills the runner.
