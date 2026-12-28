---
kind: module
summary: "Starts the local profile's three processes with filtered environments."
tags:
  - "saf/core"
source:
  - "src/saf/runtime.py"
depends_on:
  - "[[config-models]]"
  - "[[providers]]"
  - "[[sandbox-image]]"
tested_by:
  - "[[test_agent]]"
---

Starts the gateway, executor and agent as subprocesses for the `local` profile. They are launched as `python -m saf.cli ...`, so the dependency on the hidden commands in [[cli]] does not show up in the generated links.

Only the gateway gets the full environment. The others get an allowlist from which every variable that may hold a key is also removed. The runtime folder is locked so two sessions cannot take over each other's sockets, and a folder whose path is too long for a Unix socket is replaced with a temporary one. All three processes run as your user; see [[Deployment Profiles]] for what that does not protect.
