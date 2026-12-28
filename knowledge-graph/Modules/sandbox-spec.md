---
kind: module
summary: "The hardened container definition that the executor sends and the proxy checks."
tags:
  - "saf/sandbox"
source:
  - "src/saf/sandbox/spec.py"
depends_on:
  - "[[config-models]]"
  - "[[sandbox-base]]"
  - "[[sandbox-files]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_files]]"
  - "[[test_packages]]"
---

One definition used on both sides: [[sandbox-engine]] sends `create_body` and [[dockerproxy-policy]] compares requests with the same constants. That is what stops the two from drifting apart.

The seccomp profile is Docker's default, bundled as `src/saf/deploy/moby-seccomp-default.json`, minus calls for tracing, namespaces, `bpf`, `io_uring` and keyrings. See [[Sandbox Hardening]].

With `sandbox.files` the command starts `saf_run.py` instead of `main.py` and allows 10 seconds more. Nothing else in the container changes.
