---
kind: decision
summary: "An approval is for one call with exact arguments, once."
tags:
  - "saf/decision"
source:
  - "docs/index.html"
  - "src/saf/gateway/tools.py"
---

**Choice:** an approval covers one call with the exact arguments shown, once, instead of a tool for a whole session.

**Why:** session, call id and a SHA-256 of the arguments must match, so a steered agent cannot swap the text after a person says yes.

**Cost:** more prompts. In `compose`, a resumed turn that fails is rolled back and has to be approved again, although an approved tool may already have run.

See [[Approvals]] and [[gateway-tools]].
