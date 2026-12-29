---
kind: module
summary: "The folder that keeps files from sandboxes."
tags:
  - "saf/core"
source:
  - "src/saf/outputs.py"
depends_on:
  - "[[config-models]]"
  - "[[sandbox-files]]"
tested_by:
  - "[[test_cluster]]"
  - "[[test_files]]"
---

Saves files as `<dir>/<session>/<run>/<name>` for [[executor-app]], and lists and opens them for [[gateway-client]], [[cluster-client]] and the terminal sessions.

Reading opens each folder with `O_NOFOLLOW`. The gateway holds the keys, and a compromised executor could otherwise link `/run/secrets` into the folder and have the gateway serve it. Every file and folder counts as at least 4 KiB, so empty ones are not free. `max_total` covers the whole folder, because the compose executor takes the session id from the agent.
