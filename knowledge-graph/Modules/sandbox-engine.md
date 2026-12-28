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
  - "[[sandbox-files]]"
  - "[[sandbox-spec]]"
tested_by:
  - "[[test_compose]]"
  - "[[test_files]]"
---

Used in the `compose` profile and in clusters started with `saf up`, where the executor has neither the docker CLI nor the real socket. It sends the container description from [[sandbox-spec]] to the proxy, attaches to the output, starts the container, waits and deletes it. It attaches before the start and keeps the first `limits.output` bytes as they arrive. The container's log is no substitute: it is capped, and Docker drops its oldest lines when it is full. Every call made here must be allowed by [[dockerproxy-policy]]; a new one is refused until the policy knows it.
