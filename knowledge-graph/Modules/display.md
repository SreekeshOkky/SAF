---
kind: module
summary: "Prints a streamed reply in the terminal."
tags:
  - "saf/core"
source:
  - "src/saf/display.py"
depends_on: []
tested_by:
  - "[[test_streaming]]"
---

Used by [[agent-session]] and [[remote]]. The final answer is printed only if it is not already on the screen. Nothing is streamed when stdout is not a terminal, so scripts that read `saf run` get the answer alone.
