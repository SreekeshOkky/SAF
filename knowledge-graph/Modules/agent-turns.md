---
kind: module
summary: "One conversational turn, which can pause for approvals and roll back."
tags:
  - "saf/agent"
source:
  - "src/saf/agent/turns.py"
depends_on:
  - "[[agent-history]]"
  - "[[streaming]]"
tested_by:
  - "[[test_harness]]"
  - "[[test_history]]"
  - "[[test_streaming]]"
---

The state machine shared by [[agent-session]], [[agent-server]] and [[cluster-agent]]. A turn ends with an answer or with calls waiting for a person, and `answer` resumes it only when there is a decision for exactly the pending calls.

If a resumed run fails, the whole turn is removed from the history, so the session can take a new prompt instead of being stuck. The catch is that an approved tool may already have run although the history no longer shows it. `send` does the same to a turn whose approvals have expired: the gateway has forgotten them, so nothing else could end it.

With `emit`, the model is asked for a streamed reply and text and tool names are passed on ([[streaming]]). The result of the turn is the same.

`start` marks where the current turn begins. [[agent-history]] may replace messages before or after it, so `_finish` moves it.
