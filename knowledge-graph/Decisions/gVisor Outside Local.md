---
kind: decision
summary: "Stacks refuse to run sandboxes without gVisor unless told otherwise."
tags:
  - "saf/decision"
source:
  - "docs/index.html"
  - "src/saf/sandbox/docker.py"
---

**Choice:** without gVisor, the `local` profile falls back to hardened runc, while `compose` and `cluster` refuse to run sandboxes.

**Why:** a first try on a laptop stays easy, and a deployment cannot quietly become weaker.

**Cost:** you have to install gVisor or set `sandbox.allow_runc: true` and accept that a kernel exploit could escape.

The rule is `choose_runtime` in [[sandbox-docker]], and [[dockerproxy-app]] applies it again when it builds its policy.
