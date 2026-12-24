---
kind: module
summary: "Copies job files where the executor cannot change them."
tags:
  - "saf/dockerproxy"
source:
  - "src/saf/dockerproxy/stage.py"
depends_on:
  - "[[dockerproxy-policy]]"
tested_by:
  - "[[test_compose]]"
---

Docker follows symlinks in a mount source on the host. A compromised executor could therefore place a link to `/` in the jobs folder, or swap a folder after it was checked. The proxy walks the path with `O_NOFOLLOW` descriptors, copies regular files only into a folder no other service can write, and mounts the copy. Copies are limited to 1 GiB per mount and removed with the container.
