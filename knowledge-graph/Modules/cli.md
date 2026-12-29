---
kind: module
summary: "The `saf` command: user commands, and the hidden ones that start each process."
tags:
  - "saf/core"
source:
  - "src/saf/cli.py"
depends_on:
  - "[[agent-server]]"
  - "[[agent-session]]"
  - "[[agent-turns]]"
  - "[[cluster-serve]]"
  - "[[config-package]]"
  - "[[deploy-compose]]"
  - "[[deploy-kubernetes]]"
  - "[[deploy-runner]]"
  - "[[dockerproxy-app]]"
  - "[[executor-package]]"
  - "[[gateway-app]]"
  - "[[gateway-graph]]"
  - "[[gateway-package]]"
  - "[[gateway-serve]]"
  - "[[gateway-tools]]"
  - "[[remote]]"
  - "[[runtime]]"
  - "[[sandbox-docker]]"
  - "[[sandbox-image]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_e2e]]"
---

Public commands (`init`, `validate`, `doctor`, `run`, `chat`, `up`, `k8s`, `down`, `logs`, `status`, `registry`, `graph`) plus hidden ones that are the entry points of the containers and local processes. [[runtime]], [[deploy-compose]], [[deploy-cluster]] and [[deploy-kubernetes]] call the hidden commands by name as strings, so renaming one or an option breaks them without an import error.

Imports sit inside the functions, which keeps each process from loading what it does not need. How each command loads the config also matters: processes that must not hold keys skip the credential check, and those without the sandbox's folders skip the mount check. Commands that need a secret check it first and print one line naming every one that is missing, instead of a traceback from the process that reads it. `up` also checks that Docker has a runtime the sandboxes may use before it builds the image.

In a stack, `saf registry` and `saf graph` run again inside a gateway container with `--here`, because only the gateways can reach the databases.
