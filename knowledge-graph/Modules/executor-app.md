---
kind: module
summary: "Stages a job, runs one sandbox, and deletes everything afterwards."
tags:
  - "saf/executor"
source:
  - "src/saf/executor/app.py"
depends_on:
  - "[[audit]]"
  - "[[config-models]]"
  - "[[outputs]]"
  - "[[sandbox-files]]"
  - "[[sandbox-package]]"
tested_by:
  - "[[test_files]]"
  - "[[test_packages]]"
---

The only process that asks for sandboxes. For each job it writes the code and copies of the configured mounts into a fresh folder, makes them readable for the sandbox's unprivileged user, runs the backend and removes the folder. The audit record holds the code's hash and the output sizes, not the code or the output. A sandbox that cannot start is recorded as `job.failed` with the reason; the agent is told only that it failed.

`jobs_dir` matters in stacks: the folder has to exist at the same path on the host and in the container, or Docker cannot mount it. In a cluster, [[cluster-serve]] uses the `Executor` class without the HTTP app.

With `sandbox.files` it also puts the runner from [[sandbox-in-sandbox]] beside the code, and saves what [[sandbox-files]] reads back through [[outputs]].
