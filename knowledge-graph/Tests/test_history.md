---
kind: test
summary: "Shortening long chats: what stays, and rolling back a paused turn afterwards."
tags:
  - "saf/test"
source:
  - "tests/test_history.py"
tests:
  - "[[agent-builder]]"
  - "[[agent-history]]"
  - "[[agent-session]]"
  - "[[agent-turns]]"
  - "[[config-models]]"
  - "[[config-package]]"
  - "[[conftest]]"
  - "[[display]]"
  - "[[fake_anthropic]]"
  - "[[remote]]"
---

The overflow test uses a fake provider that refuses long requests, streamed and not, because that path is Pydantic AI's and only starts when the provider's error is recognised.
