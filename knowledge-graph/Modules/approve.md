---
kind: module
summary: "Shows a tool call at the terminal and asks y/N."
tags:
  - "saf/core"
source:
  - "src/saf/approve.py"
depends_on: []
tested_by:
  - "[[test_harness]]"
---

The approval prompt used by `saf run` and `saf chat`. The call is printed in full, because a person approves only what they were shown. Control characters and invisible Unicode such as bidirectional overrides are escaped so that text from the model cannot hide or rewrite part of the call. Without a terminal, everything is declined.
