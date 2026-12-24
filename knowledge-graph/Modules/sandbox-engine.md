---
kind: module
summary: "Runs sandboxes through the Docker Engine API and SAF's Docker proxy."
tags:
  - "saf/sandbox"
source:
  - "src/saf/sandbox/engine.py"
depends_on:
  - "[[config-models]]"
  - "[[sandbox-base]]"
  - "[[sandbox-docker]]"
  - "[[sandbox-spec]]"
tested_by: []
---

Used in the `compose` profile and in clusters started with `saf up`, where the executor has neither the docker CLI nor the real socket. It sends the container description from [[sandbox-spec]] to the proxy, waits, reads the logs and deletes the container. Every call made here must be allowed by [[dockerproxy-policy]]; a new one is refused until the policy knows it.
