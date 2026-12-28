---
kind: module
summary: "The filtering proxy in front of the Docker socket."
tags:
  - "saf/dockerproxy"
source:
  - "src/saf/dockerproxy/app.py"
depends_on:
  - "[[audit]]"
  - "[[config-models]]"
  - "[[dockerproxy-policy]]"
  - "[[dockerproxy-stage]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_files]]"
  - "[[test_packages]]"
---

The only SAF process with the real Docker socket. It asks [[dockerproxy-policy]] about each request, replaces the job's folders with copies made by [[dockerproxy-stage]], and forwards the rest. Only a create's body is forwarded, because old Docker versions accept container settings with `start`. Repeated query parameters are refused because Docker and the policy could read different values.

It is the most trusted part of a stack, since a bug here could expose the Docker daemon ([[Docker Proxy Allows One Container Shape]]). Keep it small.
