---
kind: module
summary: "The runner inside the sandbox that sends files out."
tags:
  - "saf/sandbox"
source:
  - "src/saf/sandbox/in_sandbox.py"
depends_on: []
tested_by: []
---

Copied into each sandbox as `saf_run.py` when `sandbox.files` is on; SAF never imports it, so it must use only the standard library and run on whatever Python the image has. It starts `main.py`, holds it to `limits.timeout`, then prints the files in `/tmp/output`.

It runs as the same user as the code, which can kill or fake it. [[sandbox-files]] therefore repeats every check outside.
