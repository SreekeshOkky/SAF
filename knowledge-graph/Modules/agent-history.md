---
kind: module
summary: "Shortens the older half of a long chat, without a model call."
tags:
  - "saf/agent"
source:
  - "src/saf/agent/history.py"
depends_on:
  - "[[config-models]]"
tested_by:
  - "[[test_history]]"
---

Uses Pydantic AI's compaction hook. Its `CompactionThreshold` asks when a request would pass `history.max_tokens`, and Pydantic AI itself asks when the provider refuses a request as too long. `TrimHistory` answers after any capability from the config's `agent:` block, so it is also the fallback for those.

Tool results are left out of the lines on purpose: they may be a stranger's text, and a line in the summary would outlive the result. The cut never separates a tool call from its result, because providers refuse such a chat.

The stored history is the shortened one, in the agent's memory for compose and in Redis for the cluster, so the older text is gone.
