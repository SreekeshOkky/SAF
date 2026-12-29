---
kind: module
summary: "Terminal sessions for the local profile."
tags:
  - "saf/agent"
source:
  - "src/saf/agent/session.py"
depends_on:
  - "[[agent-builder]]"
  - "[[agent-turns]]"
  - "[[approve]]"
  - "[[config-models]]"
  - "[[display]]"
  - "[[outputs]]"
tested_by:
  - "[[test_history]]"
---

One-shot prompts and the interactive chat for the `local` profile; [[remote]] does the same job for a running stack. It asks for approvals at the terminal, in the agent's own process. In `local` that prompt is the only check, so it protects against the model and not against a compromised agent process; see [[Approvals]]. Failures are shown in one line; set `SAF_DEBUG` for the traceback.
