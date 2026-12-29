---
kind: module
summary: "Reads files back from a sandbox's stdout."
tags:
  - "saf/sandbox"
source:
  - "src/saf/sandbox/files.py"
depends_on:
  - "[[config-models]]"
tested_by:
  - "[[test_files]]"
---

`FileChannel` writes the runner and its settings beside the code, tells the backend where stdout ends and files begin, and turns the rest into names and contents. `Capture` does the splitting on the fly, so output past `limits.output` is dropped without losing the files after it.

The marker is not a secret: the code can read it. Forging it gains nothing, because everything after it is checked like any other untrusted input. Reading stops after a bounded number of lines, and `cap_notes` limits what is said about refused files, because those notes reach the model past `limits.output`. [[executor-app]] reads one run at a time to stay within its container's memory.
